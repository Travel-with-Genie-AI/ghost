import unittest

import frappe

from ghost.api.ghost import convert_to_real_user, create_ghost_session, is_ghost_user


def _user(email, roles=()):
	if frappe.db.exists("User", email):
		frappe.delete_doc("User", email, force=True)
	return (
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "T",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


class TestConversionIsCallerOnly(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Ghost Settings")
		s.enable_ghost_feature = 1
		s.ghost_role = "Ghost"
		s.verify_otp_on_conversion = 0
		s.save()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_is_ghost_user(self):
		self.assertTrue(is_ghost_user("ghost_ab12cd34@guest.local"))
		self.assertFalse(is_ghost_user("ghost_buster@gmail.com"))
		self.assertFalse(is_ghost_user("someone@example.com"))
		self.assertFalse(is_ghost_user(None))

	def test_a_signed_in_user_cannot_rename_someone_elses_account(self):
		victim = _user("guard_victim@example.com", roles=("System Manager",))
		attacker = _user("guard_attacker@example.com")
		new_name = "guard_attacker_new@example.com"
		if frappe.db.exists("User", new_name):
			frappe.delete_doc("User", new_name, force=True)
		frappe.set_user(attacker)
		with self.assertRaises(frappe.PermissionError):
			convert_to_real_user(victim, new_name)
		frappe.set_user("Administrator")
		self.assertTrue(frappe.db.exists("User", victim))
		self.assertFalse(frappe.db.exists("User", new_name))

	def test_the_request_cannot_name_another_ghost(self):
		if frappe.db.exists("User", "guard_mine@example.com"):
			frappe.delete_doc("User", "guard_mine@example.com", force=True)
		mine = create_ghost_session()["user"]
		other = create_ghost_session()["user"]
		frappe.set_user(mine)
		convert_to_real_user(other, "guard_mine@example.com")
		frappe.set_user("Administrator")
		self.assertTrue(frappe.db.exists("User", other), "the other ghost is untouched")
		self.assertFalse(frappe.db.exists("User", mine), "the caller's own ghost was renamed")

	def test_targets_that_are_not_real_addresses_are_refused(self):
		ghost = create_ghost_session()["user"]
		frappe.set_user(ghost)
		for target in ("Administrator", "Guest", "919876543210@mobile.login", "ghost_zz@guest.local", "nope"):
			with self.assertRaises(frappe.ValidationError, msg=target):
				convert_to_real_user(ghost, target)

	def test_a_disabled_account_is_never_signed_in_to(self):
		target = _user("guard_disabled@example.com")
		frappe.db.set_value("User", target, "enabled", 0)
		ghost = create_ghost_session()["user"]
		frappe.set_user(ghost)
		with self.assertRaises(frappe.ValidationError):
			convert_to_real_user(ghost, target)

	def test_signing_in_to_an_existing_account_revokes_the_ghosts_tokens(self):
		s = frappe.get_single("Ghost Settings")
		s.invalidate_ghost_tokens_on_conversion = 1
		s.save()
		target = _user("guard_existing@example.com")
		session = create_ghost_session()
		frappe.set_user(session["user"])
		convert_to_real_user(session["user"], target)
		frappe.set_user("Administrator")
		status = frappe.db.get_value("OAuth Bearer Token", {"access_token": session["access_token"]}, "status")
		self.assertEqual(status, "Revoked")


class TestStaffAccountsAreNeverSignedInTo(unittest.TestCase):
	"""A guest's code never opens Administrator or a System Manager account, found by name or by
	email, and the refusal is a plain 400."""

	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Ghost Settings")
		s.enable_ghost_feature = 1
		s.ghost_role = "Ghost"
		s.verify_otp_on_conversion = 0
		s.save()

	def tearDown(self):
		frappe.set_user("Administrator")

	def _refused(self, target, **kwargs):
		ghost = create_ghost_session()["user"]
		frappe.set_user(ghost)
		with self.assertRaises(frappe.ValidationError) as ctx:
			convert_to_real_user(ghost, target, **kwargs)
		frappe.set_user("Administrator")
		self.assertTrue(frappe.db.exists("User", ghost), "the ghost is left as it was")
		return ctx.exception

	def test_a_system_manager_account_is_refused_with_a_400(self):
		staff = _user("guard_staff@example.com", roles=("System Manager",))
		self.assertEqual(self._refused(staff).http_status_code, 400)

	def test_administrator_is_refused_by_its_email_address_in_any_case(self):
		admin_email = frappe.db.get_value("User", "Administrator", "email")
		if not admin_email:
			admin_email = "guard_admin@example.com"
			frappe.db.set_value("User", "Administrator", "email", admin_email)
		self.assertEqual(self._refused(admin_email.upper()).http_status_code, 400)
		self.assertFalse(frappe.db.exists("User", admin_email), "no second account with its address")

	def test_a_system_manager_found_by_email_is_refused(self):
		staff = _user("guard_staff_by_email@example.com", roles=("System Manager",))
		frappe.db.set_value("User", staff, "email", "guard_staff_alias@example.com")
		self.assertEqual(self._refused("guard_staff_alias@example.com").http_status_code, 400)

	def test_the_refusal_comes_after_the_code_check(self):
		s = frappe.get_single("Ghost Settings")
		s.verify_otp_on_conversion = 1
		s.save()
		staff = _user("guard_staff_code@example.com", roles=("System Manager",))
		error = self._refused(staff, otp_code="000000")
		self.assertNotEqual(getattr(error, "http_status_code", None), 400, "a wrong code says nothing about staff")
