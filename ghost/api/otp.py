import frappe
import frappe.rate_limiter
from frappe import _

from ghost import otp_guard
from ghost.ghost.doctype.otp.otp import generate as generate_otp
from ghost.ghost.doctype.otp.otp import verify as verify_otp


# API: POST /api/method/ghost.api.send_otp
@frappe.whitelist(allow_guest=True, methods=["POST"])
@frappe.rate_limiter.rate_limit(limit=20, seconds=60 * 60)
def send_otp(email=None, phone=None, purpose=None, user=None):
	"""
	Send a one-time code to an email address.

	Args:
	    email: Email address (required)
	    phone: Refused. Phone codes are not sent from this endpoint.
	    purpose: Purpose of OTP (sign_up, reset_password, etc.)
	    user: Accepted and ignored. The code row records the signed-in caller, if any.

	Returns:
	    200 when the code was sent, 400 for a bad request, 429 with `retry_in` (seconds)
	    when codes are asked for too often, 502 when the send failed.
	"""
	if phone or not email:
		frappe.local.response["http_status_code"] = 400
		frappe.local.response["message"] = _("An email address is required")
		return
	try:
		response = generate_otp(email=email, purpose=purpose)

		# Sandbox mode never actually sends (by design, `sent` is always
		# False there); a real request with neither email nor phone has
		# nothing to deliver to either. Both are legitimate non-failures.
		# Anything else with `sent: False` means a real send was attempted
		# and failed (see generate_otp -> send_error, logged in full to
		# Error Log) — must not be reported as success to the frontend.
		delivery_attempted = bool(email) or bool(phone)
		delivered = response.get("sandbox") or response.get("sent") or not delivery_attempted

		if not delivered:
			frappe.local.response["http_status_code"] = 502
			frappe.local.response["message"] = _("Failed to send OTP — please try again")
			return

		frappe.local.response["http_status_code"] = 200
		frappe.local.response["message"] = _("OTP generated successfully")

	except otp_guard.TooSoon as e:
		frappe.local.response["http_status_code"] = 429
		frappe.local.response["message"] = str(e)
		frappe.local.response["retry_in"] = e.retry_in
		return

	except frappe.ValidationError as e:
		frappe.local.response["http_status_code"] = 400
		frappe.local.response["message"] = str(e)
		return

	except Exception as e:
		frappe.log_error(message=f"OTP Generation Error: {frappe.get_traceback()}", title="OTP Generation")
		frappe.local.response["http_status_code"] = 500
		frappe.local.response["message"] = _("Failed to generate OTP")
		frappe.local.response["error"] = str(e)
		return


# Not an endpoint: anyone could use it to guess and burn other people's codes. The
# conversion and login endpoints check codes themselves. Kept for code that imports it.
def validate_otp(otp_code, email=None, phone=None, purpose=None):
	"""
	Verify an OTP

	Args:
	    otp_code: The OTP code to verify
	    email: Email address (if verifying via email)
	    phone: Phone number (if verifying via phone)
	    purpose: Purpose of OTP (optional)

	Returns:
	    Standardized response indicating if OTP is valid
	"""
	try:
		if not otp_code:
			frappe.local.response["http_status_code"] = 400
			frappe.local.response["message"] = _("OTP code is required")
			return

		if not email and not phone:
			frappe.local.response["http_status_code"] = 400
			frappe.local.response["message"] = _("Either email or phone must be provided")
			return

		verify_otp(otp_code=otp_code, email=email, phone=phone, purpose=purpose)

		frappe.local.response["http_status_code"] = 200
		frappe.local.response["message"] = _("OTP verified successfully")
		return

	except frappe.ValidationError as e:
		frappe.local.response["http_status_code"] = 400
		frappe.local.response["message"] = str(e)
		return

	except Exception as e:
		frappe.log_error(
			message=f"OTP Verification Error: {frappe.get_traceback()}", title="OTP Verification"
		)
		frappe.local.response["http_status_code"] = 500
		frappe.local.response["message"] = _("OTP verification failed")
		frappe.local.response["error"] = str(e)
		return
