import frappe
from frappe.utils import now_datetime

CITIZEN_GROUP = "Citizen"
DEFAULT_TERRITORY = "MP State"

# Customer custom field holding NDAL Citizen ID (your system)
CUSTOMER_NDAL_FIELD = "custom_ndal_citizen_id_"


def before_insert_license_profile(doc, method=None):
    # ---- PROOF LOG (remove later if you want) ----
    frappe.log_error(
        title="ALIS License Profile Hook Fired",
        message=f"doctype={doc.doctype} name={doc.name} ndal_id={doc.ndal_citizen_id} customer={doc.customer}"
    )

    # ---- Basic validation ----
    ndal_id = (doc.ndal_citizen_id or "").strip()
    if not ndal_id:
        frappe.throw("NDAL Citizen ID is mandatory to create License Profile.")

    # ---- Validate required masters ----
    if not frappe.db.exists("Customer Group", CITIZEN_GROUP):
        frappe.throw(f"Customer Group '{CITIZEN_GROUP}' not found. Create it first.")
    if not frappe.db.exists("Territory", DEFAULT_TERRITORY):
        frappe.throw(f"Territory '{DEFAULT_TERRITORY}' not found. Create it first.")

    # =========================================================
    # CASE 1: Customer already selected on profile
    # =========================================================
    if doc.customer:
        cust_ndal = frappe.db.get_value("Customer", doc.customer, CUSTOMER_NDAL_FIELD)

        # If selected customer already has NDAL, it must match
        if cust_ndal and (cust_ndal or "").strip() != ndal_id:
            frappe.throw(
                f"Selected Customer NDAL ID ({cust_ndal}) does not match License Profile NDAL Citizen ID ({ndal_id})."
            )

        # Stamp NDAL on customer if missing
        if not cust_ndal:
            frappe.db.set_value("Customer", doc.customer, CUSTOMER_NDAL_FIELD, ndal_id)

        # Stamp citizen group always
        frappe.db.set_value("Customer", doc.customer, "customer_group", CITIZEN_GROUP)

        # Ensure customer_type = Individual (only if supported)
        df = frappe.get_meta("Customer").get_field("customer_type")
        if df:
            options = (df.options or "").splitlines()
            if "Individual" in options:
                frappe.db.set_value("Customer", doc.customer, "customer_type", "Individual")

        return

    # =========================================================
    # CASE 2: Customer not selected — find by NDAL ID
    # =========================================================
    existing_customer = frappe.db.get_value("Customer", {CUSTOMER_NDAL_FIELD: ndal_id}, "name")
    if existing_customer:
        # Ensure stamping is correct
        frappe.db.set_value("Customer", existing_customer, "customer_group", CITIZEN_GROUP)

        # Ensure customer_type = Individual (only if supported)
        df = frappe.get_meta("Customer").get_field("customer_type")
        if df:
            options = (df.options or "").splitlines()
            if "Individual" in options:
                frappe.db.set_value("Customer", existing_customer, "customer_type", "Individual")

        doc.customer = existing_customer

        # Final guard
        if not doc.customer:
            frappe.throw("Customer not linked (existing customer path).")
        return

    # =========================================================
    # CASE 3: Customer not selected — create new customer
    # =========================================================
    citizen_name = (getattr(doc, "citizen_name", "") or "").strip()
    customer_display_name = citizen_name if citizen_name else f"Citizen {ndal_id}"

    # Create minimal doc first (avoid relying on custom fields at insert)
    cust = frappe.get_doc({
        "doctype": "Customer",
        "customer_name": customer_display_name,
        "territory": DEFAULT_TERRITORY
    })

    try:
        cust.insert(ignore_permissions=True)

        # Force-set critical fields (guaranteed)
        frappe.db.set_value("Customer", cust.name, "customer_group", CITIZEN_GROUP)
        frappe.db.set_value("Customer", cust.name, CUSTOMER_NDAL_FIELD, ndal_id)

        # Ensure customer_type = Individual (only if supported)
        df = frappe.get_meta("Customer").get_field("customer_type")
        if df:
            options = (df.options or "").splitlines()
            if "Individual" in options:
                frappe.db.set_value("Customer", cust.name, "customer_type", "Individual")

        # Optional stamping if these columns exist
        if frappe.db.has_column("Customer", "ndal_last_synced_on"):
            frappe.db.set_value("Customer", cust.name, "ndal_last_synced_on", now_datetime())

        if frappe.db.has_column("Customer", "ndal_sync_status"):
            frappe.db.set_value("Customer", cust.name, "ndal_sync_status", (doc.data_source or "NDAL"))

        doc.customer = cust.name

    except frappe.DuplicateEntryError:
        # Race condition: someone created same NDAL customer in parallel
        cust_name = frappe.db.get_value("Customer", {CUSTOMER_NDAL_FIELD: ndal_id}, "name")
        if not cust_name:
            frappe.throw(
                "Customer already exists but could not be fetched by NDAL ID. "
                "Check uniqueness and fieldname for Customer NDAL ID."
            )

        # Ensure stamping
        frappe.db.set_value("Customer", cust_name, "customer_group", CITIZEN_GROUP)
        frappe.db.set_value("Customer", cust_name, CUSTOMER_NDAL_FIELD, ndal_id)

        # Ensure customer_type = Individual (only if supported)
        df = frappe.get_meta("Customer").get_field("customer_type")
        if df:
            options = (df.options or "").splitlines()
            if "Individual" in options:
                frappe.db.set_value("Customer", cust_name, "customer_type", "Individual")

        doc.customer = cust_name

    except Exception:
        frappe.log_error(title="ALIS Customer Create/Link Error", message=frappe.get_traceback())
        frappe.throw("Could not create/link Customer. Check Error Log: ALIS Customer Create/Link Error.")

    # ---- FINAL GUARD (never allow profile without customer) ----
    if not doc.customer:
        frappe.throw("Customer link not set by hook. Check Error Log: ALIS License Profile Hook Fired.")
