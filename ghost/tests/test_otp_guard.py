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
