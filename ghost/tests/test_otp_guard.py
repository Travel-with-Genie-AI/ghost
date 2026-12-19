import unittest

import frappe

from ghost import otp_guard
from ghost.ghost.doctype.otp.otp import check_code, generate, verify

EMAIL = "guard_codes@example.com"


class TestCodes(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Ghost Settings")
		s.sandbox_mode = 0
		s.otp_delivery_type = "Email"
		s.max_otp_attempts = 5
		s.save()
		frappe.db.delete("OTP", {"email": EMAIL})
		self._cooldown = otp_guard.RESEND_COOLDOWN_SECONDS
		otp_guard.RESEND_COOLDOWN_SECONDS = 0

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown

	def _new(self):
		out = generate(email=EMAIL, purpose="Conversion", send=False)
		return out["name"], out["otp_code"]

	def test_the_code_is_stored_only_as_a_hash(self):
		name, code = self._new()
		row = frappe.db.get_value("OTP", name, ["otp_code", "code_hash"], as_dict=True)
		self.assertFalse(row.otp_code)
		self.assertEqual(len(row.code_hash), 64)
		self.assertNotIn(code, row.code_hash)
		self.assertEqual(row.code_hash, otp_guard.code_hash(name, code))

	def test_the_same_code_hashes_differently_on_another_row(self):
		self.assertNotEqual(otp_guard.code_hash("OTP-A", "123456"), otp_guard.code_hash("OTP-B", "123456"))

	def test_a_row_without_a_hash_never_matches(self):
		self.assertFalse(otp_guard.code_matches("OTP-A", "123456", None))
		self.assertFalse(otp_guard.code_matches("OTP-A", "", otp_guard.code_hash("OTP-A", "")))

	def test_the_right_code_works_once(self):
		name, code = self._new()
		self.assertEqual(verify(code, email=EMAIL, purpose="Conversion"), {"valid": True})
		self.assertEqual(frappe.db.get_value("OTP", name, "status"), "Used")
		with self.assertRaises(frappe.ValidationError):
			verify(code, email=EMAIL, purpose="Conversion")

	def test_five_wrong_guesses_kill_the_code(self):
		name, code = self._new()
		wrong = "000000" if code != "000000" else "111111"
		for _ in range(4):
			with self.assertRaises(frappe.ValidationError) as ctx:
				verify(wrong, email=EMAIL, purpose="Conversion")
			self.assertIn("Invalid OTP", str(ctx.exception))
		with self.assertRaises(frappe.ValidationError) as ctx:
			verify(wrong, email=EMAIL, purpose="Conversion")
		self.assertIn("Too many wrong codes", str(ctx.exception))
		self.assertEqual(frappe.db.get_value("OTP", name, "status"), "Expired")
		with self.assertRaises(frappe.ValidationError):
			verify(code, email=EMAIL, purpose="Conversion")

	def test_a_wrong_guess_is_counted_even_though_the_request_fails(self):
		name, code = self._new()
		with self.assertRaises(frappe.ValidationError):
			check_code(name, "000000" if code != "000000" else "111111")
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("OTP", name, "wrong_guesses"), 1)

	def test_no_address_means_no_match(self):
		_name, code = self._new()
		with self.assertRaises(frappe.ValidationError):
			verify(code, purpose="Conversion")

	def test_an_expired_code_is_refused(self):
		name, code = self._new()
		frappe.db.set_value("OTP", name, "expiry", "2020-01-01 00:00:00")
		with self.assertRaises(frappe.ValidationError) as ctx:
			verify(code, email=EMAIL, purpose="Conversion")
		self.assertIn("expired", str(ctx.exception))


class TestSendLimits(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Ghost Settings")
		s.sandbox_mode = 0
		s.otp_delivery_type = "Email"
		s.max_otp_attempts = 5
		s.save()
		frappe.db.delete("OTP", {"email": ["like", "guard_limit%"]})
		self._cooldown = otp_guard.RESEND_COOLDOWN_SECONDS

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown
		frappe.conf.pop("ghost_otp_sandbox", None)

	def test_a_second_code_inside_30_seconds_is_refused_with_the_wait(self):
		generate(email="guard_limit_a@example.com", purpose="Conversion", send=False)
		with self.assertRaises(otp_guard.TooSoon) as ctx:
			generate(email="guard_limit_a@example.com", purpose="Conversion", send=False)
		self.assertTrue(0 < ctx.exception.retry_in <= 30)

	def test_the_cap_counts_the_address_whatever_user_the_caller_names(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = 0
		for _i in range(5):
			generate(email="guard_limit_b@example.com", purpose="Conversion", user=None, send=False)
		for user in (None, "Administrator", "Guest"):
			with self.assertRaises(otp_guard.TooSoon):
				generate(email="guard_limit_b@example.com", purpose="Conversion", user=user, send=False)

	def test_the_cap_frees_up_after_fifteen_minutes(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = 0
		for _i in range(5):
			generate(email="guard_limit_c@example.com", purpose="Conversion", send=False)
		frappe.db.sql(
			"update `tabOTP` set creation = creation - interval 16 minute where email = %s",
			"guard_limit_c@example.com",
		)
		generate(email="guard_limit_c@example.com", purpose="Conversion", send=False)

	def test_the_row_records_who_asked_never_who_the_caller_names(self):
		out = generate(email="guard_limit_e@example.com", purpose="Conversion", user="Administrator", send=False)
		self.assertIsNone(frappe.db.get_value("OTP", out["name"], "user"))

	def test_a_code_needs_an_address(self):
		with self.assertRaises(frappe.ValidationError):
			generate(purpose="Conversion", send=False)

	def test_the_sandbox_code_needs_the_site_config_flag(self):
		frappe.db.set_single_value("Ghost Settings", "sandbox_mode", 1)
		frappe.clear_document_cache("Ghost Settings", "Ghost Settings")
		sandbox = frappe.db.get_single_value("Ghost Settings", "sandbox_otp")
		try:
			with self.assertRaises(frappe.ValidationError):
				verify(sandbox, email="guard_limit_d@example.com", purpose="Conversion")
			frappe.conf["ghost_otp_sandbox"] = 1
			self.assertTrue(verify(sandbox, email="guard_limit_d@example.com", purpose="Conversion")["valid"])
		finally:
			frappe.db.set_single_value("Ghost Settings", "sandbox_mode", 0)
			frappe.clear_document_cache("Ghost Settings", "Ghost Settings")


class TestEndpoints(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.response = frappe._dict()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_send_otp_refuses_a_phone(self):
		from ghost.api.otp import send_otp

		send_otp(phone="+919876543210", purpose="Conversion")
		self.assertEqual(frappe.local.response.get("http_status_code"), 400)

	def test_send_otp_answers_429_with_the_wait(self):
		from ghost.api.otp import send_otp

		email = "guard_limit_endpoint@example.com"
		frappe.db.delete("OTP", {"email": email})
		generate(email=email, purpose="Conversion", send=False)
		send_otp(email=email, purpose="Conversion")
		self.assertEqual(frappe.local.response.get("http_status_code"), 429)
		self.assertTrue(0 < frappe.local.response.get("retry_in") <= 30)

	def test_validate_otp_is_not_an_endpoint(self):
		from ghost.api import otp as api

		self.assertNotIn(api.validate_otp, frappe.whitelisted)
		self.assertNotIn(api.validate_otp, frappe.guest_methods)

	def test_login_refuses_a_mobile_number(self):
		from ghost.api.auth import login

		with self.assertRaises(frappe.ValidationError):
			login(otp="123456", mobile_no="+919876543210")

	def test_login_never_signs_in_to_a_disabled_account(self):
		from ghost.api.auth import login

		email = "guard_login_disabled@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "T", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.db.set_value("User", email, "enabled", 0)
		frappe.db.delete("OTP", {"email": email})
		code = generate(email=email, purpose="Conversion", send=False)["otp_code"]
		frappe.set_user("Guest")
		with self.assertRaises(frappe.ValidationError):
			login(otp=code, email=email)

	def test_send_otp_and_login_are_rate_limited_per_ip(self):
		import inspect

		from ghost.api import auth, otp

		send_source = inspect.getsource(otp.send_otp)
		login_source = inspect.getsource(auth.login)
		self.assertIn("rate_limit", send_source)
		self.assertIn("rate_limit", login_source)
		self.assertIn("limit=20, seconds=60 * 60", send_source)
		self.assertIn("limit=30, seconds=60 * 60", login_source)


class TestCleanUp(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		otp_guard.RESEND_COOLDOWN_SECONDS, self._cooldown = 0, otp_guard.RESEND_COOLDOWN_SECONDS

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown

	def test_rows_older_than_seven_days_are_deleted(self):
		from ghost.tasks import purge_old_otps

		frappe.db.delete("OTP", {"email": "guard_purge@example.com"})
		old = generate(email="guard_purge@example.com", purpose="Conversion", send=False)["name"]
		frappe.db.sql("update `tabOTP` set creation = creation - interval 8 day where name = %s", old)
		new = generate(email="guard_purge@example.com", purpose="Conversion", send=False)["name"]
		purge_old_otps()
		self.assertFalse(frappe.db.exists("OTP", old))
		self.assertTrue(frappe.db.exists("OTP", new))

	def test_the_purge_is_scheduled_daily(self):
		from ghost import hooks

		self.assertIn("ghost.tasks.purge_old_otps", hooks.scheduler_events["daily"])

	def test_only_system_manager_keeps_custom_permissions_on_otp(self):
		from ghost.patches.v2_0.lock_otp_permissions import execute

		frappe.db.delete("Custom DocPerm", {"parent": "OTP"})
		for role in ("Guest", "System Manager"):
			frappe.get_doc(
				{
					"doctype": "Custom DocPerm",
					"parent": "OTP",
					"parenttype": "DocType",
					"parentfield": "permissions",
					"role": role,
					"read": 1,
				}
			).insert(ignore_permissions=True)
		execute()
		roles = frappe.get_all("Custom DocPerm", filters={"parent": "OTP"}, pluck="role")
		self.assertEqual(roles, ["System Manager"])
		frappe.db.delete("Custom DocPerm", {"parent": "OTP"})

	def test_stored_codes_are_emptied_and_rows_without_a_hash_expire(self):
		from ghost.patches.v2_0.scrub_stored_codes import execute

		frappe.db.delete("OTP", {"email": "guard_scrub@example.com"})
		name = generate(email="guard_scrub@example.com", purpose="Conversion", send=False)["name"]
		frappe.db.sql("update `tabOTP` set otp_code = '123456', code_hash = NULL where name = %s", name)
		frappe.get_doc(
			{"doctype": "Version", "ref_doctype": "OTP", "docname": name, "data": "{}"}
		).insert(ignore_permissions=True)
		execute()
		row = frappe.db.get_value("OTP", name, ["otp_code", "status"], as_dict=True)
		self.assertFalse(row.otp_code)
		self.assertEqual(row.status, "Expired")
		self.assertFalse(frappe.db.exists("Version", {"ref_doctype": "OTP"}))
