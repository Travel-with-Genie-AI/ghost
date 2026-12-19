import frappe


def execute():
	"""Only System Manager may see OTP rows. A site that customised the permissions (Custom
	DocPerm replaces the doctype's own) may still let other roles read them."""
	extra = frappe.get_all(
		"Custom DocPerm", filters={"parent": "OTP", "role": ["!=", "System Manager"]}, pluck="name"
	)
	for name in extra:
		frappe.delete_doc("Custom DocPerm", name, ignore_permissions=True, force=True)
	if extra:
		frappe.clear_cache(doctype="OTP")
