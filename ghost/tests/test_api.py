import frappe
import unittest
import uuid
from unittest import mock
from ghost.api.ghost import create_ghost_session


def _ensure_ghost_oauth_client(settings):
	if settings.client_id and frappe.db.exists("OAuth Client", settings.client_id):
		return
	client = frappe.get_doc({
		"doctype": "OAuth Client",
		"app_name": "Ghost Test Client",
		"scopes": "all",
		"redirect_uris": "http://localhost",
		"default_redirect_uri": "http://localhost",
		"grant_type": "Authorization Code",
		"response_type": "Code",
	}).insert(ignore_permissions=True)
	settings.client_id = client.name


class TestCreateGhostSessionIgnoresEmail(unittest.TestCase):
	"""create_ghost_session only ever creates, and issues tokens for, a brand new ghost user."""

	STAFF_EMAIL = "ghost_session_staff@example.com"

	def setUp(self):
		if not frappe.db.exists("Role", "Ghost"):
			frappe.get_doc({"doctype": "Role", "role_name": "Ghost"}).insert(ignore_permissions=True)

		settings = frappe.get_single("Ghost Settings")
		settings.enable_ghost_feature = 1
		settings.ghost_role = "Ghost"
		settings.ghost_email_domain = settings.ghost_email_domain or "guest.local"
		_ensure_ghost_oauth_client(settings)
		settings.save()
		self.domain = settings.ghost_email_domain

		if not frappe.db.exists("User", self.STAFF_EMAIL):
			frappe.get_doc({
				"doctype": "User",
				"email": self.STAFF_EMAIL,
				"first_name": "Staff",
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}).insert(ignore_permissions=True)

	def tearDown(self):
		frappe.set_user("Administrator")

	def _roles(self, user):
		return sorted(frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, pluck="role"))

	def _active_tokens(self, user):
		return frappe.db.count("OAuth Bearer Token", {"user": user, "status": "Active"})

	def _token_owner(self, access_token):
		return frappe.db.get_value("OAuth Bearer Token", {"access_token": access_token}, "user")

	def _existing_ghost(self, short_id):
		name = f"ghost_{short_id}@{self.domain}"
		if not frappe.db.exists("User", name):
			frappe.get_doc({
				"doctype": "User",
				"email": name,
				"first_name": "Ghost",
				"send_welcome_email": 0,
				"roles": [{"role": "Ghost"}],
			}).insert(ignore_permissions=True)
		return name

	def test_existing_user_email_returns_a_fresh_ghost_and_its_own_tokens(self):
		staff_tokens_before = self._active_tokens(self.STAFF_EMAIL)

		result = create_ghost_session(email=self.STAFF_EMAIL)

		ghost = result["user"]
		self.assertNotEqual(ghost, self.STAFF_EMAIL)
		self.assertTrue(ghost.startswith("ghost_") and ghost.endswith("@" + self.domain), ghost)
		self.assertEqual(self._token_owner(result["access_token"]), ghost)
		self.assertEqual(self._active_tokens(self.STAFF_EMAIL), staff_tokens_before)
		self.assertEqual(self._roles(ghost), ["Ghost"])

	def test_existing_user_roles_are_unchanged(self):
		roles_before = self._roles(self.STAFF_EMAIL)
		self.assertIn("System Manager", roles_before)
		self.assertNotIn("Ghost", roles_before)

		create_ghost_session(email=self.STAFF_EMAIL)

		self.assertEqual(self._roles(self.STAFF_EMAIL), roles_before)

	def test_unused_email_is_ignored_too(self):
		unused = "ghost_session_unused@example.com"
		if frappe.db.exists("User", unused):
			frappe.delete_doc("User", unused, force=True, ignore_permissions=True)

		result = create_ghost_session(email=unused)

		self.assertNotEqual(result["user"], unused)
		self.assertFalse(frappe.db.exists("User", unused))

	def test_normal_call_creates_a_ghost_with_tokens(self):
		result = create_ghost_session()

		ghost = result["user"]
		self.assertTrue(ghost.startswith("ghost_") and ghost.endswith("@" + self.domain), ghost)
		self.assertTrue(result["access_token"])
		self.assertTrue(result["refresh_token"])
		self.assertEqual(result["token_type"], "Bearer")
		self.assertEqual(self._token_owner(result["access_token"]), ghost)
		self.assertEqual(self._roles(ghost), ["Ghost"])

	def test_generated_address_already_taken_creates_another_ghost(self):
		taken = self._existing_ghost("c0111de0")
		taken_roles = self._roles(taken)
		taken_tokens = self._active_tokens(taken)
		fresh = uuid.uuid4()

		with mock.patch(
			"ghost.api.ghost.uuid.uuid4",
			side_effect=[uuid.UUID("c0111de0-0000-4000-8000-000000000000"), fresh],
		):
			result = create_ghost_session()

		self.assertEqual(result["user"], f"ghost_{str(fresh)[:8]}@{self.domain}")
		self.assertEqual(self._token_owner(result["access_token"]), result["user"])
		self.assertEqual(self._active_tokens(taken), taken_tokens)
		self.assertEqual(self._roles(taken), taken_roles)

	def test_insert_race_never_falls_back_to_the_existing_user(self):
		# The name is free at the existence check but taken by the time of the insert.
		taken = self._existing_ghost("dace0000")
		taken_tokens = self._active_tokens(taken)
		fresh = uuid.uuid4()
		real_exists = frappe.db.exists

		def exists(doctype, *args, **kwargs):
			if doctype == "User" and args and args[0] == taken:
				return None
			return real_exists(doctype, *args, **kwargs)

		with mock.patch.object(frappe.db, "exists", side_effect=exists), mock.patch(
			"ghost.api.ghost.uuid.uuid4",
			side_effect=[uuid.UUID("dace0000-0000-4000-8000-000000000000"), fresh],
		):
			result = create_ghost_session()

		self.assertEqual(result["user"], f"ghost_{str(fresh)[:8]}@{self.domain}")
		self.assertEqual(self._active_tokens(taken), taken_tokens)

	def test_gives_up_when_every_generated_address_is_taken(self):
		taken = self._existing_ghost("fade0000")
		taken_tokens = self._active_tokens(taken)

		with mock.patch(
			"ghost.api.ghost.uuid.uuid4",
			return_value=uuid.UUID("fade0000-0000-4000-8000-000000000000"),
		), self.assertRaises(frappe.ValidationError):
			create_ghost_session()

		self.assertEqual(self._active_tokens(taken), taken_tokens)


class TestFrappeIdentityAPI(unittest.TestCase):
	def setUp(self):
		# Ensure Ghost Role exists
		if not frappe.db.exists("Role", "Ghost"):
			frappe.get_doc({"doctype": "Role", "role_name": "Ghost"}).insert(ignore_permissions=True)

		# Ensure settings are enabled
		settings = frappe.get_single("Ghost Settings")
		settings.enable_ghost_feature = 1
		settings.ghost_role = "Ghost"
		# Set Mandatory OTP Fields
		settings.expiry_time_minutes = 10
		settings.max_otp_attempts = 5
		settings.otp_length = 6
		settings.otp_code_type = "Numeric"
		settings.otp_delivery_type = "Email"
		settings.verify_otp_on_conversion = 0
		settings.default_user_role = None 
		settings.save()

	def test_create_ghost_session(self):
		# Create a ghost
		result = create_ghost_session()
		
		# Verify return structure
		self.assertIn("user", result)
		self.assertIn("access_token", result)
		self.assertIn("refresh_token", result)
		
		email = result["user"]
		self.assertTrue(email.startswith("ghost_"))
		
		# Verify User document
		user = frappe.get_doc("User", email)
		self.assertTrue(user)
		
		# Verify Role
		roles = [r.role for r in user.roles]
		self.assertIn("Ghost", roles)
		
		print(f"\n[Success] Created Ghost User: {email}")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_cleanup_logic(self):
		from frappe.utils import add_days, now_datetime
		from ghost.tasks import delete_expired_ghost_users
		
		# Setup: Enable cleanup
		settings = frappe.get_single("Ghost Settings")
		settings.enable_auto_cleanup = 1
		settings.expiration_days = 30
		settings.save()

		# Create Old Ghost (expired)
		old_email = "old_ghost@guest.local"
		if not frappe.db.exists("User", old_email):
			u = frappe.get_doc({
				"doctype": "User",
				"email": old_email,
				"first_name": "Old",
				"roles": [{"role": "Ghost"}]
			}).insert(ignore_permissions=True)
			# Hack creation date
			frappe.db.set_value("User", old_email, "creation", add_days(now_datetime(), -35))
		
		# Create New Ghost (not expired)
		new_email = "new_ghost@guest.local"
		if not frappe.db.exists("User", new_email):
			frappe.get_doc({
				"doctype": "User",
				"email": new_email,
				"first_name": "New",
				"roles": [{"role": "Ghost"}]
			}).insert(ignore_permissions=True)

		# Run Cleanup
		delete_expired_ghost_users()

		# Verify
		self.assertFalse(frappe.db.exists("User", old_email), "Old ghost should be deleted")
		self.assertTrue(frappe.db.exists("User", new_email), "New ghost should be kept")
		print("\n[Success] Verified Cleanup: Old deleted, New kept.")

	def test_cleanup_disabled(self):
		from frappe.utils import add_days, now_datetime
		from ghost.tasks import delete_expired_ghost_users

		# Setup: DISABLE cleanup
		settings = frappe.get_single("Ghost Settings")
		settings.enable_auto_cleanup = 0
		settings.save()

		# Create Old Ghost
		old_email = "kept_ghost@guest.local"
		if not frappe.db.exists("User", old_email):
			u = frappe.get_doc({
				"doctype": "User",
				"email": old_email,
				"first_name": "Kept",
				"roles": [{"role": "Ghost"}]
			}).insert(ignore_permissions=True)
			frappe.db.set_value("User", old_email, "creation", add_days(now_datetime(), -35))

		# Run Cleanup
		delete_expired_ghost_users()

		# Verify
		self.assertTrue(frappe.db.exists("User", old_email), "Old ghost should remain when cleanup is disabled")
		print("\n[Success] Verified Control: Cleanup respects disabled setting.")

	def test_conversion_hooks_run_with_both_emails_and_a_failing_one_does_not_block(self):
		from unittest import mock
		from ghost.api.ghost import create_ghost_session, convert_to_real_user

		calls = []

		def good_hook(ghost_email, real_email):
			calls.append((ghost_email, real_email))
			return {"rows": 2}

		def broken_hook(ghost_email, real_email):
			raise RuntimeError("boom")

		real_get_attr = frappe.get_attr

		def get_attr(path, *args, **kwargs):
			# Only the two test hooks are faked; Frappe's own document events use get_attr too.
			return {"app.good": good_hook, "app.broken": broken_hook}.get(path) or real_get_attr(path, *args, **kwargs)

		ghost_email = create_ghost_session()["user"]
		real_email = "hooked_user@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=True)

		real_get_hooks = frappe.get_hooks
		with mock.patch(
			"frappe.get_hooks",
			side_effect=lambda key=None, *a, **k: ["app.broken", "app.good"]
			if key == "ghost_user_converted"
			else real_get_hooks(key, *a, **k),
		), mock.patch("frappe.get_attr", side_effect=get_attr):
			# Only the ghost itself may convert its session.
			frappe.set_user(ghost_email)
			try:
				result = convert_to_real_user(ghost_email, real_email, "Hooked", "User")
			finally:
				frappe.set_user("Administrator")

		self.assertEqual(calls, [(ghost_email, real_email)])
		self.assertEqual(result.get("moved_by_apps"), {"app.good": {"rows": 2}})
		self.assertTrue(result.get("access_token"), "the sign-in still succeeds")

	def test_convert_to_real_user(self):
		from ghost.api.ghost import create_ghost_session, convert_to_real_user

		# 1. Create Ghost
		ghost_data = create_ghost_session()
		ghost_email = ghost_data["user"]
		
		# 2. Simulate some data (e.g. assign a role or a doc)
		# For simplicity, just verify existence
		self.assertTrue(frappe.db.exists("User", ghost_email))
		
		# 3. Convert
		real_email = "real_user@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=True)

		frappe.set_user(ghost_email)
		result = convert_to_real_user(ghost_email, real_email, "Real", "Human")
		frappe.set_user("Administrator")
		
		# 4. Verify
		self.assertFalse(frappe.db.exists("User", ghost_email), "Ghost email should be renamed")
		self.assertTrue(frappe.db.exists("User", real_email), "Real email should exist")
		self.assertEqual(result.get("conversion_mode"), "rename")
		self.assertFalse(result.get("merged"))
		self.assertTrue(result.get("access_token"))
		
		user = frappe.get_doc("User", real_email)
		self.assertEqual(user.email, real_email)
		self.assertEqual(user.first_name, "Real")
		self.assertEqual(user.last_name, "Human")
		
		roles = [r.role for r in user.roles]
		self.assertNotIn("Ghost", roles, "Ghost role should be removed")
		self.assertIn("Website User", roles, "Should have default role")
		
		print(f"\n[Success] Converted {ghost_email} -> {real_email}")

	def test_convert_existing_user_manual_migration(self):
		"""
		Existing real user path should use app-level migration only.
		"""
		from ghost.api.ghost import create_ghost_session, convert_to_real_user
		from ghost.ghost.doctype.otp.otp import generate as generate_otp

		# 1. Create Ghost
		ghost_data = create_ghost_session()
		ghost_email = ghost_data["user"]
		
		# 2. Create Real User (Target)
		real_email = "existing_real@example.com"
		if not frappe.db.exists("User", real_email):
			u = frappe.new_doc("User")
			u.email = real_email
			u.first_name = "Existing"
			u.last_name = "Durable"
			u.save(ignore_permissions=True)
		
		# 3. Create app-owned ghost-linked data (OTP.user). The row records the session user
		# that asked for the code, so the ghost asks.
		frappe.db.delete("OTP", {"email": "manual_migration_source@example.com"})
		frappe.set_user(ghost_email)
		otp_result = generate_otp(email="manual_migration_source@example.com", purpose="Login", send=False)
		frappe.set_user("Administrator")
		otp_name = otp_result.get("name")
		self.assertTrue(otp_name)
		self.assertEqual(frappe.db.get_value("OTP", otp_name, "user"), ghost_email)
		
		# 4. Convert (manual migration path)
		frappe.set_user(ghost_email)
		result = convert_to_real_user(ghost_email, real_email, first_name="ShouldNot", last_name="Override")
		frappe.set_user("Administrator")
		
		# 5. Verify
		self.assertFalse(result.get("merged"), "No framework merge should be reported")
		self.assertEqual(result.get("conversion_mode"), "manual_migration")
		self.assertTrue(frappe.db.exists("User", ghost_email), "Ghost user should be retained in disabled state")
		self.assertTrue(frappe.db.exists("User", real_email), "Real user should remain")
		self.assertTrue(result.get("access_token"))
		
		# Check app-owned migration
		self.assertEqual(frappe.db.get_value("OTP", otp_name, "user"), real_email, "OTP.user should be reassigned")
		
		# Existing user remains source of truth for profile unless empty
		real_user = frappe.get_doc("User", real_email)
		self.assertEqual(real_user.first_name, "Existing")
		self.assertEqual(real_user.last_name, "Durable")

		ghost_user = frappe.get_doc("User", ghost_email)
		self.assertEqual(ghost_user.enabled, 0, "Ghost user should be disabled after migration")
		print(f"\n[Success] Migrated {ghost_email} -> {real_email} with manual path")

	def test_convert_with_otp_enforced(self):
		"""
		Test Strict OTP Enforcement for conversion.
		"""
		from ghost.api.ghost import create_ghost_session, convert_to_real_user
		from ghost.api.otp import send_otp

		# 1. Enable Strict Mode
		settings = frappe.get_single("Ghost Settings")
		settings.verify_otp_on_conversion = 1
		settings.otp_delivery_type = "Email" 
		settings.save()

		# 2. Create Ghost
		ghost_data = create_ghost_session()
		ghost_email = ghost_data["user"]
		
		real_email = "secure_user@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=True)

		# 3. Attempt Convert WITHOUT OTP -> Should Fail
		frappe.set_user(ghost_email)
		try:
			convert_to_real_user(ghost_email, real_email)
			self.fail("Should have raised exception for missing OTP")
		except Exception as e:
			self.assertIn("OTP Code is required", str(e))
		frappe.set_user("Administrator")


		# 4. Generate OTP
		frappe.local.response = frappe._dict()
		with mock.patch(
			"ghost.ghost.doctype.otp.otp.send_otp", return_value={"status": "sent", "method": "email"}
		) as sender:
			send_otp(email=real_email, purpose="Conversion")
		resp = frappe.local.response
		self.assertEqual(resp.get("http_status_code"), 200, f"Send OTP Failed: {resp}")

		
		otp_name = frappe.db.get_value("OTP", {"email": real_email, "purpose": "Conversion", "status": "Valid"}, "name")
		self.assertTrue(otp_name, "OTP should be generated")
		otp_code = sender.call_args.kwargs["otp_code"]

		
		# 5. Attempt Convert WITH OTP -> Should Success
		frappe.set_user(ghost_email)
		convert_to_real_user(ghost_email, real_email, otp_code=otp_code)
		frappe.set_user("Administrator")
		
		self.assertTrue(frappe.db.exists("User", real_email), "Real user should serve")
		print(f"\n[Success] Verified Strict OTP flow for {real_email}")

	def test_convert_with_invalid_otp(self):
		from ghost.api.ghost import create_ghost_session, convert_to_real_user

		settings = frappe.get_single("Ghost Settings")
		settings.verify_otp_on_conversion = 1
		settings.save()

		ghost_email = create_ghost_session()["user"]
		real_email = "invalid_otp_convert@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=True)

		frappe.set_user(ghost_email)
		with self.assertRaises(Exception) as ctx:
			convert_to_real_user(ghost_email, real_email, otp_code="000000")
		frappe.set_user("Administrator")
		self.assertIn("Invalid OTP", str(ctx.exception))

	def test_conversion_revokes_ghost_tokens_and_mints_new_tokens(self):
		from ghost.api.ghost import create_ghost_session, convert_to_real_user

		settings = frappe.get_single("Ghost Settings")
		settings.invalidate_ghost_tokens_on_conversion = 1
		settings.verify_otp_on_conversion = 0
		settings.save()

		ghost_data = create_ghost_session()
		ghost_email = ghost_data["user"]
		real_email = "token_rotate_convert@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=True)

		frappe.set_user(ghost_email)
		result = convert_to_real_user(ghost_email, real_email)
		frappe.set_user("Administrator")
		self.assertTrue(result.get("access_token"))
		self.assertTrue(result.get("refresh_token"))

		old_token_status = frappe.db.get_value(
			"OAuth Bearer Token",
			{"access_token": ghost_data["access_token"]},
			"status",
		)
		self.assertEqual(old_token_status, "Revoked")

		new_token_user = frappe.db.get_value(
			"OAuth Bearer Token",
			{"access_token": result["access_token"]},
			"user",
		)
		self.assertEqual(new_token_user, real_email)

	def test_role_transition(self):
		"""
		Test that Roles are correctly swapped after conversion.
		"""
		from ghost.api.ghost import create_ghost_session, convert_to_real_user

		# 1. Config
		target_role = "Blogger" 
		if not frappe.db.exists("Role", target_role):
			frappe.get_doc({"doctype": "Role", "role_name": target_role}).insert()

		settings = frappe.get_single("Ghost Settings")
		settings.default_user_role = target_role
		settings.ghost_role = "Ghost"
		settings.save()

		# 2. Create Ghost
		ghost_data = create_ghost_session()
		ghost_email = ghost_data["user"]
		
		# 3. Convert
		real_email = "role_test@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=1)

		frappe.set_user(ghost_email)
		convert_to_real_user(ghost_email, real_email)
		frappe.set_user("Administrator")

		# 4. Verify Roles
		real_user = frappe.get_doc("User", real_email)
		roles = [r.role for r in real_user.roles]
		
		self.assertIn(target_role, roles, f"User should have {target_role}")
		print(f"\n[Success] Verified Role Transition: Ghost -> {target_role}")

	def test_convert_prefers_session_user_over_stale_ghost_email(self):
		"""
		If frontend sends a stale ghost_email but session.user is a different
		ghost user, conversion should target the authenticated session user.
		"""
		from ghost.api.ghost import create_ghost_session, convert_to_real_user

		# 1. Create the "real" current ghost (authenticated via bearer/session)
		real_ghost_data = create_ghost_session()
		real_ghost_email = real_ghost_data["user"]

		# 2. Create another ghost to act as the stale client-supplied value
		stale_ghost_data = create_ghost_session()
		stale_ghost_email = stale_ghost_data["user"]

		# 3. Target real email
		target_real_email = "stale_override@example.com"
		if frappe.db.exists("User", target_real_email):
			frappe.delete_doc("User", target_real_email, force=True)

		# 4. Authenticate as real_ghost_email but supply stale_ghost_email
		frappe.set_user(real_ghost_email)
		result = convert_to_real_user(stale_ghost_email, target_real_email)
		frappe.set_user("Administrator")

		# 5. Verify session ghost was converted, stale ghost remains untouched
		self.assertFalse(frappe.db.exists("User", real_ghost_email), "Session ghost should be converted")
		self.assertTrue(frappe.db.exists("User", stale_ghost_email), "Stale ghost should remain")
		self.assertTrue(frappe.db.exists("User", target_real_email), "Target real user should exist")
		self.assertEqual(result.get("user"), target_real_email)
		print(f"\n[Success] Stale ghost_email override: converted {real_ghost_email} not {stale_ghost_email}")
