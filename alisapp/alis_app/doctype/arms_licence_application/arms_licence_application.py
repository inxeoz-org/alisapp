import frappe
from frappe.model.document import Document

class ArmsLicenceApplication(Document):
    pass


ADMIN_ROLES = {
    "System Manager",
    "Administrator",
    "ALIS DM",
    "ALIS Admin",
    "ALIS Back Office"
}

def get_permission_query_conditions(user):
    if not user:
        user = frappe.session.user

    # Administrator must see everything
    if user == "Administrator":
        return ""

    roles = set(frappe.get_roles(user))

    # Admin / Dept roles see all applications
    if roles & ADMIN_ROLES:
        return ""

    # Citizen sees only their own applications
    if "ALIS Citizen" in roles:
        return f"`tabArms Licence Application`.applicant_user = {frappe.db.escape(user)}"

    # Default: no restriction
    return ""
