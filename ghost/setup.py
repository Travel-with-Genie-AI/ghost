from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

USER_FIELDS = {
	"User": [
		{
			"fieldname": "verified_phone",
			"label": "Verified Phone",
			"fieldtype": "Data",
			"insert_after": "mobile_no",
			"unique": 1,
			"read_only": 1,
			"no_copy": 1,
			"description": "Proven with a WhatsApp code. Only the ghost app writes this.",
		},
		{
			"fieldname": "phone_verified_at",
			"label": "Phone Verified At",
			"fieldtype": "Datetime",
			"insert_after": "verified_phone",
			"read_only": 1,
			"no_copy": 1,
		},
	]
}


def ensure_user_fields():
	"""The proof that an account holds a phone number lives on User, in fields this app owns.
	mobile_no is not proof: anyone can type a number into it."""
	create_custom_fields(USER_FIELDS, ignore_validate=True, update=True)
