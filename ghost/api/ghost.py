import frappe
from frappe import _
from frappe.utils import random_string, get_url
from frappe.utils.password import rename_password
import uuid
import time

import frappe.rate_limiter

# Tables that a ghost user (fresh login, no history) will actually have rows in.
# rename_doc scans all 42+ User link tables; this targeted list skips the empty ones
# on large production tables and avoids the timeout.
_GHOST_LINK_TABLES = [
	("OAuth Bearer Token", "user"),
	("OAuth Authorization Code", "user"),
	("Token Cache", "user"),
	("Route History", "user"),
	("Activity Log", "user"),
	("Notification Settings", "user"),
	("Notification Log", "for_user"),
	("Notification Log", "from_user"),
]

_GHOST_CHILD_TABLES = [
	"Has Role",
	"User Role Profile",
	"User Email",
	"Block Module",
	"DefaultValue",
	"User Social Login",
]

# How many fresh ghost addresses to try before giving up when one is already taken.
_GHOST_EMAIL_ATTEMPTS = 5

_NEVER_A_TARGET = ("administrator", "guest")
_PHONE_ACCOUNT_DOMAIN = "@mobile.login"


def ghost_domain():
	return frappe.db.get_single_value("Ghost Settings", "ghost_email_domain") or "guest.local"


def is_ghost_user(name):
	"""True for an account this app made for a visitor who has not signed in."""
	name = str(name or "")
	return name.startswith("ghost_") and name.endswith("@" + ghost_domain())


@frappe.whitelist(allow_guest=True)
@frappe.rate_limiter.rate_limit(limit=100, seconds=3600)
def create_ghost_session(email=None):
	"""
	Creates a new Ghost User and returns OAuth tokens for it.

	`email` is accepted only so callers that still send it don't break, and is ignored.
	The ghost's address is always generated here, and an existing user is never loaded,
	given a role, or issued tokens by this endpoint.
	"""
	settings = frappe.get_single('Ghost Settings')
	if not settings.enable_ghost_feature:
		frappe.throw("Ghost feature is disabled.")

	ghost_role = settings.ghost_role or "Guest"
	domain = settings.ghost_email_domain or "guest.local"

	if email:
		frappe.logger("ghost").warning("create_ghost_session: caller-supplied email ignored")

	user = None
	for _attempt in range(_GHOST_EMAIL_ATTEMPTS):
		candidate = f"ghost_{str(uuid.uuid4())[:8]}@{domain}"
		if frappe.db.exists("User", candidate):
			continue

		new_user = frappe.new_doc("User")
		new_user.email = candidate
		new_user.first_name = "Ghost"
		new_user.last_name = "User"
		new_user.send_welcome_email = 0
		new_user.roles = []
		new_user.append("roles", {"role": ghost_role})
		try:
			new_user.insert(ignore_permissions=True)
		except frappe.DuplicateEntryError:
			# Taken between the check and the insert: never fall back to the existing user.
			continue
		user = new_user
		break

	if not user:
		frappe.throw(_("Could not create a guest session. Please try again."))

	email = user.name

	# Generate OAuth Bearer Tokens instead of API keys
	from ghost.api.auth import generate_oauth_tokens
	
	try:
		tokens = generate_oauth_tokens(user.name)
	except Exception as e:
		frappe.log_error(f"Failed to generate tokens for ghost user {user.name}: {str(e)}")
		frappe.throw(_("Failed to generate authentication tokens. Please check Ghost Settings."))
	
	return {
		"user": email,
		"access_token": tokens["access_token"],
		"refresh_token": tokens["refresh_token"],
		"expires_in": tokens["expires_in"],
		"token_type": tokens["token_type"],
		"message": "Ghost session created"
	}


def _already_converted(real_email):
	from ghost.api.auth import generate_oauth_tokens

	try:
		retry_tokens = generate_oauth_tokens(real_email)
	except Exception as e:
		frappe.log_error(f"Failed to generate tokens on idempotent retry for {real_email}: {str(e)}")
		retry_tokens = None
	retry_response = {
		"message": _("User converted successfully"),
		"user": real_email,
		"merged": False,
		"conversion_mode": "already_converted",
	}
	if retry_tokens:
		retry_response.update({
			"access_token": retry_tokens["access_token"],
			"refresh_token": retry_tokens["refresh_token"],
			"expires_in": retry_tokens["expires_in"],
			"token_type": retry_tokens["token_type"],
		})
	return retry_response


@frappe.whitelist()
@frappe.rate_limiter.rate_limit(limit=10, seconds=600)
def convert_to_real_user(ghost_email, real_email, first_name=None, last_name=None, otp_code=None):
	"""
	Converts a Ghost User to a Real User using one of two conversion modes:
	- rename: lightweight rename when target user does not exist
	- manual_migration: app-level migration when target user already exists
	"""
	from ghost.ghost.doctype.otp.otp import verify as verify_otp

	logger = frappe.logger("ghost_conversion")
	settings = frappe.get_single("Ghost Settings")

	# Only the caller's own ghost session is ever converted. `ghost_email` from the request is
	# ignored: trusting it let any signed-in user rename another user's account to an address
	# of their own.
	current_user = frappe.session.user
	real_email = str(real_email or "").strip()
	if is_ghost_user(current_user):
		ghost_email = current_user
	elif current_user == real_email and frappe.db.exists("User", real_email):
		# The ghost was renamed by an earlier request whose answer never reached the browser.
		# After the rename the caller's token belongs to real_email, so the retry arrives as it.
		return _already_converted(real_email)
	else:
		frappe.throw(_("Sign-in must start from a guest session."), frappe.PermissionError)

	if not frappe.db.exists("User", ghost_email):
		frappe.throw(_("Ghost user {} does not exist").format(ghost_email))

	lowered = real_email.lower()
	if (
		lowered in _NEVER_A_TARGET
		or lowered.endswith(_PHONE_ACCOUNT_DOMAIN)
		or lowered.endswith("@" + ghost_domain())
		or not frappe.utils.validate_email_address(real_email)
	):
		frappe.throw(_("Please enter a valid email address."), frappe.ValidationError)

	otp_start = time.monotonic()
	if settings.verify_otp_on_conversion:
		if not otp_code:
			frappe.throw(_("OTP Code is required for conversion."))
		verify_otp(otp_code, email=real_email, purpose="Conversion")
	logger.info(
		f"Ghost conversion OTP verification duration_ms={(time.monotonic() - otp_start) * 1000:.2f} "
		f"ghost={ghost_email} real={real_email}"
	)

	if frappe.db.exists("User", real_email) and not frappe.db.get_value("User", real_email, "enabled"):
		frappe.throw(_("This account is disabled. Please contact support."), frappe.ValidationError)
	return complete_conversion(ghost_email, real_email, first_name=first_name, last_name=last_name)


def complete_conversion(ghost_email, real_email, first_name=None, last_name=None):
	"""Turn the ghost into `real_email`: rename it when no such account exists, else move its
	data into that account. The caller has already proven that the guest owns `real_email` and
	that an existing account is enabled. Used by email and phone sign-in."""
	from ghost.api.auth import generate_oauth_tokens

	total_start = time.monotonic()
	logger = frappe.logger("ghost_conversion")
	settings = frappe.get_single("Ghost Settings")

	existence_start = time.monotonic()
	target_exists = frappe.db.exists("User", real_email)
	logger.info(
		f"Ghost conversion target existence check duration_ms={(time.monotonic() - existence_start) * 1000:.2f} "
		f"ghost={ghost_email} real={real_email} target_exists={bool(target_exists)}"
	)

	original_user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		branch_start = time.monotonic()
		if target_exists:
			migration_stats = migrate_ghost_data_to_existing_user(ghost_email, real_email)
			conversion_mode = "manual_migration"
			merged = False
		else:
			convert_by_rename(ghost_email, real_email)
			migration_stats = {}
			conversion_mode = "rename"
			merged = False
		logger.info(
			f"Ghost conversion branch duration_ms={(time.monotonic() - branch_start) * 1000:.2f} "
			f"ghost={ghost_email} real={real_email} mode={conversion_mode}"
		)
		moved_by_apps = run_conversion_hooks(ghost_email, real_email)
	finally:
		frappe.set_user(original_user)

	role_profile_start = time.monotonic()
	user = frappe.get_doc("User", real_email)
	apply_user_profile_and_roles(
		user=user,
		settings=settings,
		first_name=first_name,
		last_name=last_name,
		conservative_name_update=target_exists,
	)
	user.save(ignore_permissions=True)
	logger.info(
		f"Ghost conversion role/profile update duration_ms={(time.monotonic() - role_profile_start) * 1000:.2f} "
		f"ghost={ghost_email} real={real_email} mode={conversion_mode}"
	)

	token_invalidation_start = time.monotonic()
	if settings.invalidate_ghost_tokens_on_conversion:
		frappe.db.sql(
			"""
			UPDATE `tabOAuth Bearer Token`
			SET status = 'Revoked'
			WHERE user = %s AND status = 'Active'
		""",
			(ghost_email,),
		)
		logger.info(f"Invalidated ghost tokens for {ghost_email}")
	logger.info(
		f"Ghost conversion token invalidation duration_ms={(time.monotonic() - token_invalidation_start) * 1000:.2f} "
		f"ghost={ghost_email} real={real_email}"
	)

	token_generation_start = time.monotonic()
	try:
		new_tokens = generate_oauth_tokens(real_email)
	except Exception as e:
		frappe.log_error(f"Failed to generate tokens for converted user {real_email}: {str(e)}")
		new_tokens = None
	logger.info(
		f"Ghost conversion token generation duration_ms={(time.monotonic() - token_generation_start) * 1000:.2f} "
		f"ghost={ghost_email} real={real_email}"
	)

	response = {
		"message": _("User converted successfully"),
		"user": real_email,
		"merged": merged,
		"conversion_mode": conversion_mode,
	}

	if migration_stats:
		response["migration"] = migration_stats

	if moved_by_apps:
		response["moved_by_apps"] = moved_by_apps

	if new_tokens:
		response.update({
			"access_token": new_tokens["access_token"],
			"refresh_token": new_tokens["refresh_token"],
			"expires_in": new_tokens["expires_in"],
			"token_type": new_tokens["token_type"]
		})

	frappe.db.commit()
	logger.info(
		f"Ghost conversion total duration_ms={(time.monotonic() - total_start) * 1000:.2f} "
		f"ghost={ghost_email} real={real_email} mode={conversion_mode}"
	)
	return response


def run_conversion_hooks(ghost_email, real_email):
	"""Let other apps move what a guest made before signing in to the account they signed in as.

	An app lists `ghost_user_converted = ["dotted.path.to.function"]` in its hooks.py. Each
	function is called as function(ghost_email, real_email) and may return a small dict of
	what it moved. A hook that fails is logged and skipped: it must never block the sign-in.
	"""
	moved = {}
	for path in frappe.get_hooks("ghost_user_converted") or []:
		try:
			result = frappe.get_attr(path)(ghost_email, real_email)
			if result:
				moved[path] = result
		except Exception:
			frappe.log_error(title="Ghost conversion hook failed", message=f"{path}\n{frappe.get_traceback()}")
	return moved


def convert_by_rename(ghost_email, real_email):
	"""Fast targeted rename for ghost→new-user conversion.

	frappe.rename_doc("User") fires UPDATE queries against 42+ tables regardless of
	whether the ghost user has any rows there.  On production this causes timeouts.
	Ghost users only ever accumulate data in a small, known set of tables, so we
	update only those and skip the rest entirely.
	"""
	frappe.db.commit()

	# 1. Rename the User document itself (sets name + email column).
	frappe.db.sql(
		"UPDATE `tabUser` SET `name` = %s, `email` = %s WHERE `name` = %s",
		(real_email, real_email, ghost_email),
	)

	# 2. Child tables — parent field references the user name.
	for child_dt in _GHOST_CHILD_TABLES:
		try:
			frappe.db.sql(
				f"UPDATE `tab{child_dt}` SET `parent` = %s"
				f" WHERE `parent` = %s AND `parenttype` = 'User'",
				(real_email, ghost_email),
			)
		except Exception:
			pass

	# 3. Link tables the ghost user may have populated.
	for dt, field in _GHOST_LINK_TABLES:
		try:
			frappe.db.sql(
				f"UPDATE `tab{dt}` SET `{field}` = %s WHERE `{field}` = %s",
				(real_email, ghost_email),
			)
		except Exception:
			pass

	# 4. Transfer the password hash row (no-op for ghost users but safe to call).
	try:
		rename_password("User", ghost_email, real_email)
	except Exception:
		pass

	frappe.db.commit()
	frappe.clear_cache()


def get_ghost_owned_reassignment_plan():
	"""
	Only includes app-owned doctypes and safe, explicit field updates.
	"""
	return [
		{
			"doctype": "OTP",
			"field": "user",
			"description": "Reassign OTP user reference from ghost to real user",
		},
		{
			"doctype": "OTP",
			"field": "email",
			"description": "Reassign OTP email when it matches ghost email",
		},
	]


def migrate_ghost_data_to_existing_user(ghost_email, real_email):
	migration_counts = {}
	for rule in get_ghost_owned_reassignment_plan():
		count = frappe.db.count(rule["doctype"], filters={rule["field"]: ghost_email})
		if count:
			frappe.db.sql(
				f"UPDATE `tab{rule['doctype']}` SET `{rule['field']}` = %s WHERE `{rule['field']}` = %s",
				(real_email, ghost_email),
			)
		migration_counts[f"{rule['doctype']}.{rule['field']}"] = count

	# Keep ghost user for audit/history; disable it so it cannot be used after migration.
	frappe.db.set_value("User", ghost_email, "enabled", 0, update_modified=False)
	return migration_counts


def apply_user_profile_and_roles(user, settings, first_name=None, last_name=None, conservative_name_update=False):
	ghost_role = settings.ghost_role or "Ghost"
	target_role = settings.default_user_role or "Website User"
	new_roles = [r for r in user.roles if r.role != ghost_role]
	existing_role_names = [r.role for r in new_roles]

	if target_role and target_role not in existing_role_names:
		if frappe.db.exists("Role", target_role):
			new_roles.append({"doctype": "Has Role", "role": target_role})
		else:
			frappe.log_error(f"Role '{target_role}' not found, skipping role assignment during conversion")

	if not new_roles:
		for fallback_role in ["Website User", "Guest", "All"]:
			if frappe.db.exists("Role", fallback_role):
				new_roles.append({"doctype": "Has Role", "role": fallback_role})
				break
	user.set("roles", new_roles)

	if first_name and (not conservative_name_update or not user.first_name):
		user.first_name = first_name
	if last_name and (not conservative_name_update or not user.last_name):
		user.last_name = last_name
