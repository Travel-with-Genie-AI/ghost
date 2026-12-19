import unittest
from unittest import mock

import frappe

from ghost import otp_guard
from ghost.api.ghost import create_ghost_session

SENT = []


def fake_sender(otp_code, phone, otp_name=None, **kwargs):
	"""Stands in for the WhatsApp sender. Ghost Settings.sms_sender points here in tests."""
	SENT.append({"code": otp_code, "phone": phone, "otp": otp_name})
	return {"send_id": "TEST"}


def failing_sender(otp_code, phone, otp_name=None, **kwargs):
	raise RuntimeError("not sent")


class PhoneCase(unittest.TestCase):
	MODE = "On"

	def setUp(self):
		frappe.set_user("Administrator")
		from ghost.setup import ensure_user_fields

		ensure_user_fields()
		s = frappe.get_single("Ghost Settings")
		s.enable_ghost_feature = 1
		s.ghost_role = "Ghost"
		s.sandbox_mode = 0
		s.phone_login_mode = self.MODE
		s.phone_login_test_numbers = "+919800000099"
		s.sms_sender = "ghost.tests.test_phone_login.fake_sender"
		s.save()
		frappe.db.delete("OTP", {"purpose": "Phone Login"})
		frappe.db.sql("delete from `tabUser` where name like 'phone\\_%%@mobile.login'")
		frappe.db.commit()
		SENT.clear()
		# Frappe refuses new users after 60 in an hour; these tests make more ghosts than that.
		self._throttle = frappe.conf.get("throttle_user_limit")
		frappe.conf["throttle_user_limit"] = 100000
		self._cooldown = otp_guard.RESEND_COOLDOWN_SECONDS
		otp_guard.RESEND_COOLDOWN_SECONDS = 0

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown
		frappe.conf.pop("turnstile_secret_key", None)
		if self._throttle is None:
			frappe.conf.pop("throttle_user_limit", None)
		else:
			frappe.conf["throttle_user_limit"] = self._throttle
		frappe.set_user("Administrator")

	def ghost(self):
		frappe.set_user("Administrator")
		return create_ghost_session()["user"]


class TestSetup(PhoneCase):
	def test_the_user_fields_exist_and_the_phone_is_unique(self):
		meta = frappe.get_meta("User")
		self.assertEqual(meta.get_field("verified_phone").unique, 1)
		self.assertEqual(meta.get_field("verified_phone").read_only, 1)
		self.assertEqual(meta.get_field("phone_verified_at").fieldtype, "Datetime")

	def test_setup_runs_on_install_and_migrate(self):
		from ghost import hooks

		self.assertIn("ghost.setup.ensure_user_fields", hooks.after_migrate)

	def test_the_mode_ships_off(self):
		field = frappe.get_meta("Ghost Settings").get_field("phone_login_mode")
		self.assertEqual(field.options.split("\n"), ["Off", "Test numbers", "On"])
		self.assertEqual(field.default, "Off")

	def test_otp_rows_can_be_phone_login_rows(self):
		meta = frappe.get_meta("OTP")
		self.assertIn("Phone Login", meta.get_field("purpose").options.split("\n"))
		self.assertTrue(meta.get_field("ip_hash"))
