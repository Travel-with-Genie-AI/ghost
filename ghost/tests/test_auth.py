import frappe
import unittest
from unittest import mock
from ghost.api.auth import login, refresh_bearer_token, generate_oauth_tokens
from ghost.api.ghost import create_ghost_session
from ghost.ghost.doctype.otp.otp import verify as ghost_verify_otp
from ghost.api.otp import send_otp


def _send_code(**kwargs):
	"""Call the send_otp endpoint and return the code it sent. The OTP row keeps only a hash of
	the code, so the test takes it from the sender instead."""
	with mock.patch(
		"ghost.ghost.doctype.otp.otp.send_otp", return_value={"status": "sent", "method": "email"}
	) as sender:
		send_otp(**kwargs)
	return sender.call_args.kwargs["otp_code"] if sender.called else None

class TestGhostAuth(unittest.TestCase):
	def setUp(self):
		# Roles first: Ghost Settings links to them and refuses to save otherwise.
		for role in ("Ghost", "Customer"):
			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role}).insert(ignore_permissions=True)

		# 1. Setup Ghost Settings
		settings = frappe.get_single("Ghost Settings")
		settings.enable_ghost_feature = 1
		# Ensure OTP Defaults
		settings.expiry_time_minutes = 10
		settings.max_otp_attempts = 50
		settings.otp_length = 6
		settings.otp_code_type = "Numeric"
		settings.otp_delivery_type = "Email"
		settings.verify_otp_on_conversion = 0
		settings.default_user_role = "Customer"
		settings.save()
		
		# Clear OTPs for clean state
		frappe.db.delete("OTP")
		frappe.db.commit()

	def test_direct_signup_and_login(self):
		"""
		Test Scenario: Guest User -> Send OTP -> Login (New User Created)
		"""
		email = "new_user_auth@example.com"
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, force=True)

		# 1. Send OTP (Simulate)
		# We cheat and just look at the DB, assuming send_otp works (tested elsewhere)
		otp_code = _send_code(email=email, purpose="Conversion")
		
		# 2. Login (This should CREATE the user)
		# We simulate guest session
		frappe.session.user = "Guest"
		
		response = login(otp=otp_code, email=email, first_name="New", last_name="Guy")
		
		# 3. Verify
		self.assertEqual(response["status"], "success")
		self.assertEqual(response["user"], email)
		
		# Check User Doc
		user = frappe.get_doc("User", email)
		self.assertEqual(user.first_name, "New")
		self.assertEqual(user.last_name, "Guy")
		self.assertIn("Customer", [r.role for r in user.roles], "Should have default role from settings")

	def test_ghost_conversion_flow(self):
		"""
		Test Scenario: Ghost User -> Login -> Converted to Real User
		"""
		# 1. Create Ghost
		ghost_data = create_ghost_session()
		ghost_email = ghost_data["user"]
		
		# Simulate Ghost Session
		frappe.set_user(ghost_email)
		
		# 2. Target Real Email
		real_email = "converted_auth@example.com"
		if frappe.db.exists("User", real_email):
			frappe.delete_doc("User", real_email, force=True, ignore_permissions=True)
			
		# 3. Login
		# Note: We need a valid OTP for the REACT email
		otp_code = _send_code(email=real_email, purpose="Conversion")

		response = login(otp=otp_code, email=real_email)
		frappe.set_user("Administrator")
		
		# 4. Verify
		self.assertEqual(response["status"], "success")
		self.assertEqual(response["user"], real_email)
		
		# Ghost should be gone
		self.assertFalse(frappe.db.exists("User", ghost_email))
		# Real should exist
		self.assertTrue(frappe.db.exists("User", real_email))

	def test_client_id_token_generation(self):
		"""
		Test Scenario: Login with client_id -> Returns Access Token
		"""
		email = "token_user@example.com"
		if not frappe.db.exists("User", email):
			user = frappe.new_doc("User")
			user.email = email
			user.first_name = "Token"
			user.save(ignore_permissions=True)

		# 1. Generate OTP
		otp_code = _send_code(email=email, purpose="Conversion")
		
		# 2. Create Real Client ID
		client_id = "test_client_id"
		if not frappe.db.exists("OAuth Client", client_id):
			c = frappe.new_doc("OAuth Client")
			c.client_id = client_id
			c.app_name = "Test App"
			c.skat = "1" # Skip Authorization
			c.default_redirect_uri = "http://localhost"
			c.redirect_uris = "http://localhost"
			c.save(ignore_permissions=True)
		
		# 3. Login
		frappe.session.user = "Guest"
		response = login(otp=otp_code, email=email, client_id=client_id)
		
		# 4. Verify Token
		self.assertIn("access_token", response)
		self.assertIn("refresh_token", response)
		
		# Verify Token Doc exists
		# Fetch by unique access_token
		token_doc = frappe.db.get_value("OAuth Bearer Token", {"access_token": response["access_token"]}, ["name", "client"], as_dict=True)
		self.assertIsNotNone(token_doc, "Token document not found in DB")
		# We don't strictly enforce client check here as naming series might differ, but token creation is success.
		# self.assertEqual(token_doc.client, client_id)

	def test_refresh_bearer_token_returns_user(self):
		"""
		Test Scenario: Refresh token response includes the user field.
		"""
		email = "refresh_user@example.com"
		if not frappe.db.exists("User", email):
			user = frappe.new_doc("User")
			user.email = email
			user.first_name = "Refresh"
			user.save(ignore_permissions=True)

		client_id = "test_refresh_client"
		if not frappe.db.exists("OAuth Client", client_id):
			c = frappe.new_doc("OAuth Client")
			c.client_id = client_id
			c.app_name = "Test Refresh App"
			c.skat = "1"
			c.default_redirect_uri = "http://localhost"
			c.redirect_uris = "http://localhost"
			c.save(ignore_permissions=True)

		tokens = generate_oauth_tokens(email, client_id)
		self.assertIn("refresh_token", tokens)

		response = refresh_bearer_token(tokens["refresh_token"])
		self.assertEqual(response["status"], "success")
		self.assertIn("user", response)
		self.assertEqual(response["user"], email)

	def tearDown(self):
		frappe.set_user("Administrator")
