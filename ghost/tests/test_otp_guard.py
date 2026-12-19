import threading
import unittest
from unittest import mock

import frappe

from ghost import otp_guard
from ghost.ghost.doctype.otp.otp import check_code, generate, verify

EMAIL = "guard_codes@example.com"


def _forget_counters():
	"""The send and guess counters live in Redis, not in the OTP table: deleting rows does not
	reset them."""
	frappe.cache.delete_keys("ghost_otp:")
	frappe.local.request_ip = None


class TestCodes(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Ghost Settings")
		s.sandbox_mode = 0
		s.otp_delivery_type = "Email"
		s.max_otp_attempts = 5
		s.save()
		frappe.db.delete("OTP", {"email": EMAIL})
		_forget_counters()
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
		_forget_counters()
		self._cooldown = otp_guard.RESEND_COOLDOWN_SECONDS

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown
		frappe.conf.pop("ghost_otp_sandbox", None)
		frappe.set_user("Administrator")
		_forget_counters()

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
		with self.assertRaises(otp_guard.TooSoon) as ctx:
			generate(email="guard_limit_c@example.com", purpose="Conversion", send=False)
		self.assertTrue(0 < ctx.exception.retry_in <= 15 * 60)
		# Fifteen minutes on: the rows have aged and the asker's counter has expired.
		frappe.db.sql(
			"update `tabOTP` set creation = creation - interval 16 minute where email = %s",
			"guard_limit_c@example.com",
		)
		frappe.cache.delete(otp_guard._key("sends", "guard_limit_c@example.com", otp_guard.asker()))
		generate(email="guard_limit_c@example.com", purpose="Conversion", send=False)

	def test_the_30_second_gap_is_per_asker(self):
		address = "guard_limit_gap@example.com"
		frappe.local.request_ip = "10.0.0.1"
		generate(email=address, purpose="Conversion", send=False)
		with self.assertRaises(otp_guard.TooSoon) as ctx:
			generate(email=address, purpose="Conversion", send=False)
		self.assertTrue(0 < ctx.exception.retry_in <= 30)
		frappe.local.request_ip = "10.0.0.2"
		generate(email=address, purpose="Conversion", send=False)

	def test_one_asker_gets_five_codes_and_another_still_gets_one(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = 0
		address = "guard_limit_f@example.com"
		frappe.local.request_ip = "10.0.0.3"
		for _i in range(5):
			generate(email=address, purpose="Conversion", send=False)
		with self.assertRaises(otp_guard.TooSoon):
			generate(email=address, purpose="Conversion", send=False)
		frappe.local.request_ip = "10.0.0.4"
		generate(email=address, purpose="Conversion", send=False)

	def test_an_address_gets_at_most_twelve_codes_in_fifteen_minutes(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = 0
		address = "guard_limit_g@example.com"
		for i in range(12):
			frappe.local.request_ip = f"10.0.1.{i}"
			generate(email=address, purpose="Conversion", send=False)
		frappe.local.request_ip = "10.0.1.99"
		with self.assertRaises(otp_guard.TooSoon) as ctx:
			generate(email=address, purpose="Conversion", send=False)
		self.assertTrue(0 < ctx.exception.retry_in <= 15 * 60)

	def test_the_asker_is_the_ghost_session_else_the_ip(self):
		from ghost.api.ghost import ghost_domain

		frappe.local.request_ip = "10.0.0.9"
		self.assertEqual(otp_guard.asker(), "ip:10.0.0.9")
		ghost = f"ghost_guard01@{ghost_domain()}"
		frappe.session.user = ghost
		self.assertEqual(otp_guard.asker(), "user:" + ghost)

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
		_forget_counters()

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

	def test_auth_login_is_no_longer_an_endpoint(self):
		from ghost.api import auth

		self.assertFalse(hasattr(auth, "login"))
		exposed = {f"{f.__module__}.{f.__qualname__}" for f in frappe.whitelisted}
		self.assertNotIn("ghost.api.auth.login", exposed)

	def test_send_otp_is_rate_limited_per_ip(self):
		import inspect

		from ghost.api import otp

		send_source = inspect.getsource(otp.send_otp)
		self.assertIn("rate_limit", send_source)
		self.assertIn("limit=20, seconds=60 * 60", send_source)


class TestCleanUp(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_forget_counters()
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

	def test_the_patch_hashes_live_codes_empties_the_clear_ones_and_expires_rows_with_neither(self):
		from ghost.patches.v2_0.scrub_stored_codes import execute

		address = "guard_scrub@example.com"
		frappe.db.delete("OTP", {"email": address})
		neither = generate(email=address, purpose="Conversion", send=False)["name"]
		live = generate(email=address, purpose="Conversion", send=False)["name"]
		# As the old code left them: the code in clear and no hash, and one row with neither.
		frappe.db.sql("update `tabOTP` set otp_code = '123456', code_hash = NULL where name = %s", live)
		frappe.db.sql(
			"update `tabOTP` set status = 'Valid', otp_code = NULL, code_hash = NULL where name = %s", neither
		)
		frappe.get_doc(
			{"doctype": "Version", "ref_doctype": "OTP", "docname": live, "data": "{}"}
		).insert(ignore_permissions=True)
		execute()
		row = frappe.db.get_value("OTP", live, ["otp_code", "status", "code_hash"], as_dict=True)
		self.assertFalse(row.otp_code)
		self.assertEqual(row.status, "Valid", "a guest mid sign-in keeps their code")
		self.assertEqual(row.code_hash, otp_guard.code_hash(live, "123456"))
		self.assertEqual(frappe.db.get_value("OTP", neither, "status"), "Expired")
		self.assertFalse(frappe.db.exists("Version", {"ref_doctype": "OTP"}))
		self.assertEqual(verify("123456", email=address, purpose="Conversion"), {"valid": True})

	def test_a_code_left_in_clear_by_an_old_worker_still_works_once(self):
		"""Between migrate and restart the old code may still write a code in clear."""
		address = "guard_scrub_late@example.com"
		frappe.db.delete("OTP", {"email": address})
		name = generate(email=address, purpose="Conversion", send=False)["name"]
		frappe.db.sql("update `tabOTP` set otp_code = '246810', code_hash = NULL where name = %s", name)
		self.assertEqual(verify("246810", email=address, purpose="Conversion"), {"valid": True})
		row = frappe.db.get_value("OTP", name, ["otp_code", "status"], as_dict=True)
		self.assertFalse(row.otp_code)
		self.assertEqual(row.status, "Used")


class TestAddressGuards(unittest.TestCase):
	ADDRESS = "guard_lock@example.com"

	def setUp(self):
		frappe.set_user("Administrator")
		s = frappe.get_single("Ghost Settings")
		s.sandbox_mode = 0
		s.otp_delivery_type = "Email"
		s.max_otp_attempts = 5
		s.save()
		frappe.db.delete("OTP", {"email": ["like", "guard_lock%"]})
		frappe.db.commit()
		_forget_counters()
		otp_guard.RESEND_COOLDOWN_SECONDS, self._cooldown = 0, otp_guard.RESEND_COOLDOWN_SECONDS

	def tearDown(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = self._cooldown
		_forget_counters()

	def _new(self, address=None):
		return generate(email=address or self.ADDRESS, purpose="Conversion", send=False)

	@staticmethod
	def _wrong(code):
		return "000000" if code != "000000" else "111111"

	def _guess_wrong(self, times, address=None):
		address = address or self.ADDRESS
		out = self._new(address)
		for _i in range(times):
			with self.assertRaises(frappe.ValidationError):
				verify(self._wrong(out["otp_code"]), email=address, purpose="Conversion")
		return out

	def test_ten_wrong_guesses_across_codes_lock_the_address_and_expire_its_codes(self):
		self._guess_wrong(5)
		second = self._guess_wrong(4)
		last = self._new()
		# Another live code for the address (a second session's, say).
		frappe.db.set_value("OTP", second["name"], "status", "Valid")
		with self.assertRaises(frappe.ValidationError) as ctx:
			verify(self._wrong(last["otp_code"]), email=self.ADDRESS, purpose="Conversion")
		self.assertIn("try again later", str(ctx.exception).lower())
		self.assertEqual(frappe.get_all("OTP", filters={"email": self.ADDRESS, "status": "Valid"}), [])
		with self.assertRaises(frappe.ValidationError) as ctx:
			verify(last["otp_code"], email=self.ADDRESS, purpose="Conversion")
		self.assertIn("try again later", str(ctx.exception).lower())
		with self.assertRaises(otp_guard.TooSoon):
			self._new()

	def test_the_guess_count_ignores_letter_case(self):
		self._guess_wrong(5)
		self._guess_wrong(5, address=self.ADDRESS.upper())
		with self.assertRaises(frappe.ValidationError) as ctx:
			verify("123456", email=self.ADDRESS, purpose="Conversion")
		self.assertIn("try again later", str(ctx.exception).lower())

	def test_another_address_is_not_locked(self):
		self._guess_wrong(5)
		self._guess_wrong(5)
		out = self._new("guard_lock_other@example.com")
		self.assertTrue(verify(out["otp_code"], email="guard_lock_other@example.com", purpose="Conversion")["valid"])

	def test_only_the_newest_code_is_live(self):
		first = self._new()
		second = self._new()
		self.assertEqual(frappe.db.get_value("OTP", first["name"], "status"), "Expired")
		self.assertEqual(frappe.db.get_value("OTP", second["name"], "status"), "Valid")

	def test_a_failed_send_leaves_no_live_code(self):
		with mock.patch("ghost.ghost.doctype.otp.otp.send_otp", side_effect=RuntimeError("smtp down")):
			out = generate(email=self.ADDRESS, purpose="Conversion")
		self.assertEqual(out["send_error"], "delivery_failed")
		self.assertEqual(frappe.db.get_value("OTP", out["name"], "status"), "Expired")
		with mock.patch("ghost.ghost.doctype.otp.otp.send_otp", return_value=None):
			out = generate(email=self.ADDRESS, purpose="Conversion")
		self.assertFalse(out["sent"])
		self.assertEqual(frappe.db.get_value("OTP", out["name"], "status"), "Expired")

	def test_a_send_waits_for_the_address_and_gives_up(self):
		otp_guard.SEND_LOCK_WAIT_SECONDS, wait = 0.2, otp_guard.SEND_LOCK_WAIT_SECONDS
		try:
			with otp_guard.send_lock(self.ADDRESS):
				with self.assertRaises(otp_guard.TooSoon):
					self._new()
		finally:
			otp_guard.SEND_LOCK_WAIT_SECONDS = wait
		self._new()

	def test_parallel_sends_from_one_asker_let_exactly_one_through(self):
		otp_guard.RESEND_COOLDOWN_SECONDS = 30
		address = "guard_lock_parallel@example.com"
		site, sites_path = frappe.local.site, frappe.local.sites_path
		results, start = [], threading.Barrier(6)

		def send():
			frappe.init(site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user("Administrator")
			try:
				start.wait()
				generate(email=address, purpose="Conversion", send=False)
				results.append("sent")
			except otp_guard.TooSoon:
				results.append("refused")
			except Exception as e:
				results.append(repr(e))
			finally:
				frappe.destroy()

		threads = [threading.Thread(target=send) for _i in range(6)]
		for t in threads:
			t.start()
		for t in threads:
			t.join(30)
		self.assertEqual(sorted(results), ["refused"] * 5 + ["sent"])
		self.assertEqual(frappe.db.count("OTP", {"email": address}), 1)


class TestCodeEmails(unittest.TestCase):
	SENDER = "guard_codes_sender@example.com"
	SUBJECT = "Your guard code"

	def setUp(self):
		frappe.set_user("Administrator")
		if not frappe.db.exists("Email Account", "Guard Codes"):
			frappe.get_doc(
				{
					"doctype": "Email Account",
					"name": "Guard Codes",
					"email_account_name": "Guard Codes",
					"email_id": self.SENDER,
				}
			).db_insert()
		if not frappe.db.exists("Email Template", "Guard Code"):
			frappe.get_doc(
				{
					"doctype": "Email Template",
					"name": "Guard Code",
					"subject": " " + self.SUBJECT,
					"response": "Your code is {{ otp_code }}",
				}
			).db_insert()
		self._saved = {
			f: frappe.db.get_single_value("Ghost Settings", f) for f in ("email_account", "email_template")
		}
		frappe.db.set_single_value("Ghost Settings", {"email_account": "Guard Codes", "email_template": "Guard Code"})
		frappe.clear_document_cache("Ghost Settings", "Ghost Settings")

	def tearDown(self):
		frappe.db.set_single_value("Ghost Settings", self._saved)
		frappe.clear_document_cache("Ghost Settings", "Ghost Settings")

	def test_code_emails_are_emptied_once_sent(self):
		from ghost.sender import send_otp_email

		with mock.patch("frappe.sendmail") as sendmail:
			send_otp_email("123456", "guard_to@example.com", frappe.get_single("Ghost Settings"), otp_name="OTP-X")
		self.assertIs(sendmail.call_args.kwargs.get("redact_message_after_send"), True)

	def _queued(self, subject, sender, status="Sent"):
		name = frappe.generate_hash(length=12)
		frappe.get_doc(
			{
				"doctype": "Email Queue",
				"name": name,
				"sender": sender,
				"status": status,
				"message": f"Subject: {subject}\nFrom: {sender}\nTo: guard_to@example.com\n\nYour code is 123456",
			}
		).db_insert()
		frappe.get_doc(
			{
				"doctype": "Email Queue Recipient",
				"name": frappe.generate_hash(length=12),
				"parent": name,
				"parenttype": "Email Queue",
				"parentfield": "recipients",
				"recipient": "guard_to@example.com",
				"status": status,
			}
		).db_insert()
		return name

	def test_the_patch_deletes_sent_code_emails_and_nothing_else(self):
		from ghost.patches.v2_0.delete_sent_code_emails import execute

		code_email = self._queued(self.SUBJECT, f"Hoppily <{self.SENDER}>")
		kept = [
			self._queued(self.SUBJECT, "someone_else@example.com"),
			self._queued("Re: " + self.SUBJECT, self.SENDER),
			self._queued("Your booking", self.SENDER),
			self._queued(self.SUBJECT, self.SENDER, status="Not Sent"),
		]
		execute()
		self.assertFalse(frappe.db.exists("Email Queue", code_email))
		self.assertFalse(frappe.db.exists("Email Queue Recipient", {"parent": code_email}))
		for name in kept:
			self.assertTrue(frappe.db.exists("Email Queue", name), name)
		frappe.db.delete("Email Queue Recipient", {"parent": ["in", kept]})
		frappe.db.delete("Email Queue", {"name": ["in", kept]})

	def test_the_patch_leaves_everything_when_the_subject_is_a_template(self):
		from ghost.patches.v2_0.delete_sent_code_emails import execute

		frappe.db.set_value("Email Template", "Guard Code", "subject", "Code for {{ email }}")
		try:
			name = self._queued("Code for x", self.SENDER)
			execute()
			self.assertTrue(frappe.db.exists("Email Queue", name))
		finally:
			frappe.db.set_value("Email Template", "Guard Code", "subject", " " + self.SUBJECT)
		frappe.db.delete("Email Queue Recipient", {"parent": name})
		frappe.db.delete("Email Queue", {"name": name})
