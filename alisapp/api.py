import frappe
from frappe.utils import now

@frappe.whitelist()
def create_draft():
    if frappe.session.user == "Guest":
        frappe.throw("Login required.")

    doc = frappe.get_doc({
        "doctype": "Arms Licence Application",
        "applicant_user": frappe.session.user,
        "application_status": "Draft",
        "current_stage": "Draft"
    })
    doc.insert(ignore_permissions=True)
    return {"name": doc.name}

@frappe.whitelist()
def save_step(name, data):
    if frappe.session.user == "Guest":
        frappe.throw("Login required.")

    doc = frappe.get_doc("Arms Licence Application", name)

    # ownership check for citizen
    if "ALIS Citizen" in frappe.get_roles() and doc.applicant_user != frappe.session.user:
        frappe.throw("Not permitted.")

    payload = frappe.parse_json(data)

    # update allowed fields only (keep it safe)
    allowed = set([
        "applicant_name","aadhaar_masked","mobile_no","email_id","dob","age","applicant_photo",
        "address_line_1","address_line_2","city_village","pincode","district","police_station","tehsil",
        "weapon_category","weapon_type","purpose","quantity_requested","justification",
        "medical_certificate","medical_issue_date","declaration_accepted"
    ])

    for k, v in payload.items():
        if k in allowed:
            doc.set(k, v)

    doc.save(ignore_permissions=True)
    return {"ok": True, "name": doc.name}

@frappe.whitelist()
def submit_application(name):
    if frappe.session.user == "Guest":
        frappe.throw("Login required.")

    doc = frappe.get_doc("Arms Licence Application", name)

    if "ALIS Citizen" in frappe.get_roles() and doc.applicant_user != frappe.session.user:
        frappe.throw("Not permitted.")

    if doc.docstatus != 0:
        frappe.throw("Only drafts can be submitted.")

    # basic required checks (server-side)
    required = [
        "applicant_name","mobile_no","email_id","dob","applicant_photo",
        "address_line_1","city_village","pincode","district","police_station",
        "weapon_category","weapon_type","purpose","quantity_requested","justification",
        "medical_certificate","medical_issue_date","declaration_accepted"
    ]
    missing = [f for f in required if not doc.get(f)]
    if missing:
        frappe.throw("Missing required fields: " + ", ".join(missing))

    doc.submit()
    return {"ok": True, "name": doc.name, "status": doc.application_status}
