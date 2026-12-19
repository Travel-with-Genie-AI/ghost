import frappe
from frappe import _
from frappe.utils import now_datetime, add_to_date

# There is no direct sign-in endpoint. `auth.login` signed a caller in to whatever account an email
# address resolved to, staff accounts included, and the website never used it. Visitors sign in
# by converting their guest session: ghost.api.ghost.convert_to_real_user.


def generate_oauth_tokens(user, client_id=None):
	"""
	Creates OAuth Bearer Tokens with configurable expiration from Ghost Settings.
	Returns access_token, refresh_token, expires_in, and token_type.
	"""
	settings = frappe.get_single("Ghost Settings")
	
	# Use client_id from settings if not provided
	if not client_id:
		client_id = settings.client_id
	
	if not client_id:
		frappe.throw(_("OAuth Client ID is not configured in Ghost Settings"))
	
	# Verify client exists
	if not frappe.db.exists("OAuth Client", client_id):
		frappe.throw(_("OAuth Client {0} does not exist").format(client_id))
	
	# Get token configuration from settings
	access_expiry_seconds = int(settings.access_token_expiry_seconds or 3600)  # Default: 1 hour
	refresh_expiry_days = int(settings.refresh_token_expiry_days or 30)  # Default: 30 days
	scopes = settings.ghost_token_scope or "all"
	
	# Create OAuth Bearer Token
	bearer_token = frappe.new_doc("OAuth Bearer Token")
	bearer_token.client = client_id
	bearer_token.user = user
	bearer_token.scopes = scopes
	bearer_token.status = "Active"
	bearer_token.expires_in = access_expiry_seconds
	bearer_token.expiration_time = add_to_date(now_datetime(), seconds=access_expiry_seconds)
	
	# Generate secure random tokens
	bearer_token.access_token = frappe.generate_hash(length=30)
	bearer_token.refresh_token = frappe.generate_hash(length=30)
	
	# Store refresh token expiration in a custom field or calculate on refresh
	# For now, we'll handle expiration in the refresh endpoint
	
	bearer_token.insert(ignore_permissions=True)
	frappe.db.commit()
	
	frappe.logger().info(f"Generated OAuth tokens for user: {user}")
	
	return {
		"access_token": bearer_token.access_token,
		"refresh_token": bearer_token.refresh_token,
		"expires_in": access_expiry_seconds,
		"token_type": "Bearer"
	}

@frappe.whitelist(allow_guest=True)
def refresh_bearer_token(refresh_token):
	"""
	Refreshes an expired access token using a valid refresh token.
	Returns new access_token and optionally rotates refresh_token.
	"""
	if not refresh_token:
		frappe.throw(_("Refresh token is required"))
	
	# Find the bearer token by refresh_token
	token_name = frappe.db.get_value(
		"OAuth Bearer Token",
		{"refresh_token": refresh_token, "status": "Active"},
		["name", "user", "client", "creation"],
		as_dict=True
	)
	
	if not token_name:
		frappe.throw(_("Invalid or expired refresh token"), frappe.AuthenticationError)
	
	# Check if refresh token has expired (based on creation date + expiry days)
	settings = frappe.get_single("Ghost Settings")
	refresh_expiry_days = int(settings.refresh_token_expiry_days or 30)
	
	token_age = now_datetime() - token_name.creation
	if token_age.days > refresh_expiry_days:
		# Invalidate the old token
		frappe.db.set_value("OAuth Bearer Token", token_name.name, "status", "Revoked")
		frappe.db.commit()
		frappe.throw(_("Refresh token has expired. Please login again."), frappe.AuthenticationError)
	
	# Revoke the old token
	frappe.db.set_value("OAuth Bearer Token", token_name.name, "status", "Revoked")
	frappe.db.commit()
	
	# Generate new tokens for the same user and client
	new_tokens = generate_oauth_tokens(token_name.user, token_name.client)
	
	frappe.logger().info(f"Refreshed OAuth tokens for user: {token_name.user}")
	
	return {
		"status": "success",
		"message": "Token refreshed successfully",
		"user": token_name.user,
		**new_tokens
	}
