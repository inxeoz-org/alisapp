import re
import frappe
from frappe.utils import cint

MOBILE_RE = re.compile(r"^[6-9]\d{9}$")  # India-style 10-digit mobile (adjust if needed)

def _validate_aadhaar_last4(last4: str):
    if not (last4 and last4.isdigit() and len(last4) == 4):
        frappe.throw("Aadhaar last 4 digits are required (exactly 4 digits).")

def _validate_mobile(mobile: str):
    mobile = (mobile or "").strip()
    if not MOBILE_RE.match(mobile):
        frappe.throw("Enter a valid 10-digit mobile number.")
    return mobile

def _normalize_email(email: str):
    email = (email or "").strip().lower()
    if email and not frappe.utils.validate_email_address(email, throw=False):
        frappe.throw("Enter a valid email address.")
    return email

def _make_username(mobile: str, email: str):
    # Frappe requires a unique 'email' as user id.
    # If citizen does not provide email, generate a synthetic one.
    if email:
        return email
    return f"{mobile}@citizen.alis.local"

@frappe.whitelist(allow_guest=True)
def register(citizen_name: str, mobile_no: str, aadhaar_last4: str, password: str, email_id: str = None):
    """
    Creates:
      - Website User with role ALIS Citizen
      - ALIS Citizen profile linked to that user
    Then logs in the user.
    """
    citizen_name = (citizen_name or "").strip()
    if not citizen_name:
        frappe.throw("Citizen name is required.")

    mobile_no = _validate_mobile(mobile_no)
    email_id = _normalize_email(email_id)
    _validate_aadhaar_last4((aadhaar_last4 or "").strip())

    if not password or len(password) < 8:
        frappe.throw("Password must be at least 8 characters.")

    # prevent duplicate citizen by mobile
    if frappe.db.exists("ALIS Citizen", {"mobile_no": mobile_no}):
        frappe.throw("Mobile number is already registered. Please login.")

    username = _make_username(mobile_no, email_id)

    # prevent duplicate user
    if frappe.db.exists("User", username):
        frappe.throw("User already exists. Please login.")

    # Create User (website user)
    user = frappe.get_doc({
        "doctype": "User",
        "email": username,
        "first_name": citizen_name,
        "enabled": 1,
        "send_welcome_email": 0,
        "user_type": "Website User"
    })
    user.new_password = password
    user.insert(ignore_permissions=True)

    # Assign role
    user.add_roles("ALIS Citizen")

    # Create Citizen profile
    citizen = frappe.get_doc({
        "doctype": "ALIS Citizen",
        "citizen_name": citizen_name,
        "mobile_no": mobile_no,
        "email_id": email_id,
        "aadhaar_last4": aadhaar_last4.strip(),
        "user": user.name,
        "is_active": 1
    })
    citizen.insert(ignore_permissions=True)

    frappe.db.commit()

    # Auto login after registration
    lm = frappe.auth.LoginManager()
    lm.authenticate(user=username, pwd=password)
    lm.post_login()

    return {
        "ok": True,
        "user": frappe.session.user,
        "citizen": citizen.name
    }

@frappe.whitelist(allow_guest=True)
def login(mobile_or_email: str, password: str):
    mobile_or_email = (mobile_or_email or "").strip().lower()
    if not mobile_or_email or not password:
        frappe.throw("Login and password are required.")

    # If mobile provided, map to our synthetic email or stored email
    username = mobile_or_email
    if MOBILE_RE.match(mobile_or_email):
        # Prefer existing citizen->user mapping
        citizen = frappe.db.get_value("ALIS Citizen", {"mobile_no": mobile_or_email}, ["user"], as_dict=True)
        if not citizen:
            frappe.throw("Mobile not registered. Please register.")
        username = citizen.user

    lm = frappe.auth.LoginManager()
    lm.authenticate(user=username, pwd=password)
    lm.post_login()

    return {"ok": True, "user": frappe.session.user}

@frappe.whitelist()
def me():
    if frappe.session.user == "Guest":
        return {"ok": False, "is_guest": True}

    citizen = frappe.db.get_value("ALIS Citizen", {"user": frappe.session.user},
                                  ["name", "citizen_name", "mobile_no", "email_id", "district", "aadhaar_last4"], as_dict=True)
    return {"ok": True, "is_guest": False, "citizen": citizen}

@frappe.whitelist()
def logout():
    frappe.local.login_manager.logout()
    return {"ok": True}

def _require_login_user():
    if frappe.session.user == "Guest":
        frappe.throw("Login required.", frappe.PermissionError)
    return frappe.session.user

def _get_current_citizen_or_throw():
    user = _require_login_user()
    citizen = frappe.db.get_value(
        "ALIS Citizen",
        {"user": user, "is_active": 1},
        ["name", "citizen_name", "mobile_no", "email_id", "district", "user"],
        as_dict=True
    )
    if not citizen:
        frappe.throw("Citizen profile not found for logged-in user.")
    return citizen

# -------------------------------------------------------------------
# Citizen Portal - Applications APIs
# Doctype: Arms Licence Application
# Link field: applicant_user (stores frappe session user)
# -------------------------------------------------------------------

APPLICATION_DOCTYPE = "Arms Licence Application"

def _require_login_user():
    if frappe.session.user == "Guest":
        frappe.throw("Login required.", frappe.PermissionError)
    return frappe.session.user

def _get_current_citizen_or_throw():
    user = _require_login_user()
    citizen = frappe.db.get_value(
        "ALIS Citizen",
        {"user": user, "is_active": 1},
        ["name", "citizen_name", "mobile_no", "email_id", "district", "user"],
        as_dict=True
    )
    if not citizen:
        frappe.throw("Citizen profile not found for logged-in user.")
    return citizen

def _filters_for_current_user():
    """Your application doctype uses applicant_user to link records to logged-in citizen."""
    user = _require_login_user()
    return {"applicant_user": user}

@frappe.whitelist()
def get_approved_applications(limit=20, offset=0):
    citizen = _get_current_citizen_or_throw()
    limit = cint(limit) or 20
    offset = cint(offset) or 0

    filters = _filters_for_current_user()

    # IMPORTANT:
    # Use ONE of the below depending on your doctype field.
    # If your doctype uses workflow_state, switch to that.
    # If it uses status, keep status.
    #
    # filters["workflow_state"] = "Approved"
    filters["status"] = "Approved"

    fields = [
        "name",
        "creation",
        "modified",
        "status",
        # Add more fields used on the wireframe:
        # "weapon_category", "license_no", "valid_from", "valid_upto"
    ]

    rows = frappe.get_all(
        APPLICATION_DOCTYPE,
        filters=filters,
        fields=fields,
        order_by="modified desc",
        limit_start=offset,
        limit_page_length=limit
    )

    return {"ok": True, "citizen": citizen, "items": rows, "count": len(rows)}

@frappe.whitelist()
def get_my_applications(limit=20, offset=0, status=None):
    citizen = _get_current_citizen_or_throw()
    limit = cint(limit) or 20
    offset = cint(offset) or 0

    filters = _filters_for_current_user()

    if status:
        # filters["workflow_state"] = status
        filters["status"] = status

    fields = [
        "name",
        "creation",
        "modified",
        "status",
        # Add wireframe fields...
    ]

    rows = frappe.get_all(
        APPLICATION_DOCTYPE,
        filters=filters,
        fields=fields,
        order_by="modified desc",
        limit_start=offset,
        limit_page_length=limit
    )

    return {"ok": True, "citizen": citizen, "items": rows, "count": len(rows)}

@frappe.whitelist()
def get_application_status(app_id: str):
    citizen = _get_current_citizen_or_throw()

    if not app_id:
        frappe.throw("app_id is required")

    doc = frappe.get_doc(APPLICATION_DOCTYPE, app_id)

    # Enforce that this app belongs to logged-in user
    if getattr(doc, "applicant_user", None) != frappe.session.user:
        frappe.throw("Not permitted.", frappe.PermissionError)

    return {
        "ok": True,
        "citizen": citizen,
        "app": {
            "id": doc.name,
            "status": getattr(doc, "status", None),
            "workflow_state": getattr(doc, "workflow_state", None),
            "modified": doc.modified,
        }
    }
