import frappe


def _require_login():
    # Standard pattern: block guest access for whitelisted methods
    if frappe.session.user == "Guest":
        raise frappe.PermissionError("Login required")


@frappe.whitelist(allow_guest=False)
def get_districts():
    _require_login()

    return frappe.get_all(
        "District",
        fields=["name", "district_name"],
        order_by="district_name asc",
        limit_page_length=2000,
    )


@frappe.whitelist(allow_guest=False)
def get_police_stations(district=None):
    _require_login()

    filters = {}
    # This assumes Police Station has a Link field named "district" -> District
    if district:
        filters["district"] = district

    return frappe.get_all(
        "Police Station",
        filters=filters,
        fields=["name", "police_station_name"],
        order_by="police_station_name asc",
        limit_page_length=2000,
    )


@frappe.whitelist(allow_guest=False)
def get_tehsils(district=None):
    _require_login()

    filters = {}
    # This assumes Tehsil has a Link field named "district" -> District
    if district:
        filters["district"] = district

    return frappe.get_all(
        "Tehsil",
        filters=filters,
        fields=["name", "tehsil_name"],
        order_by="tehsil_name asc",
        limit_page_length=2000,
    )


@frappe.whitelist(allow_guest=False)
def get_weapon_categories():
    _require_login()

    # Must match your Select options in Weapon Type Master & Arms Licence Application
    return [
        {"value": "PB (Prohibited Bore)", "label": "PB (Prohibited Bore)"},
        {"value": "NPB (Non-Prohibited Bore)", "label": "NPB (Non-Prohibited Bore)"},
    ]


@frappe.whitelist(allow_guest=False)
def get_weapon_types(weapon_category=None):
    _require_login()

    filters = {}
    # Weapon Type Master has Select field: weapon_category
    if weapon_category:
        filters["weapon_category"] = weapon_category

    # Weapon Type Master fields: weapon_category (Select), weapon_type (Data), calibre, is_active
    return frappe.get_all(
        "Weapon Type Master",
        filters=filters,
        fields=["name", "weapon_type", "weapon_category"],
        order_by="weapon_type asc",
        limit_page_length=2000,
    )


@frappe.whitelist(allow_guest=False)
def get_weapon_category_by_type(weapon_type_name=None):
    _require_login()

    if not weapon_type_name:
        return {"weapon_category": None}

    # Faster than get_doc(); returns None if not found
    weapon_category = frappe.get_value(
        "Weapon Type Master",
        weapon_type_name,
        "weapon_category"
    )
    return {"weapon_category": weapon_category}


@frappe.whitelist(allow_guest=False)
def get_purposes():
    _require_login()

    return frappe.get_all(
        "Purpose Master",
        fields=["name", "purpose_description"],
        order_by="purpose_description asc",
        limit_page_length=2000,
    )
