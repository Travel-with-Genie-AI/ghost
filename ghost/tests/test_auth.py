import frappe
import unittest
from ghost.api.auth import refresh_bearer_token, generate_oauth_tokens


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

	def test_client_id_token_generation(self):
		"""
		Test Scenario: tokens for a named OAuth client
		"""
		email = "token_user@example.com"
		if not frappe.db.exists("User", email):
			user = frappe.new_doc("User")
			user.email = email
			user.first_name = "Token"
			user.save(ignore_permissions=True)

		# An OAuth Client is named by a hash, not by the client_id typed into it.
		client_id = frappe.db.get_value("OAuth Client", {"app_name": "Test App"}, "name")
		if not client_id:
			c = frappe.new_doc("OAuth Client")
			c.app_name = "Test App"
			c.skat = "1" # Skip Authorization
			c.default_redirect_uri = "http://localhost"
			c.redirect_uris = "http://localhost"
			c.save(ignore_permissions=True)
			client_id = c.name

		response = generate_oauth_tokens(email, client_id)

		self.assertIn("access_token", response)
		self.assertIn("refresh_token", response)
		token_doc = frappe.db.get_value("OAuth Bearer Token", {"access_token": response["access_token"]}, ["name", "client"], as_dict=True)
		self.assertIsNotNone(token_doc, "Token document not found in DB")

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
