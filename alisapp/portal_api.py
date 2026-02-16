import frappe
import math
from functools import lru_cache
from frappe.utils import add_days, flt, getdate, cint, today
from frappe.model.workflow import apply_workflow, get_transitions
from frappe.contacts.doctype.address.address import get_default_address, get_address_display
from erpnext.stock.doctype.material_request.material_request import make_purchase_order
from erpnext.stock.doctype.item.item import get_last_purchase_details
from erpnext.stock.get_item_details import get_item_details
from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt as pr_from_po
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

APPLICATION_DOCTYPE = "Arms Licence Application"


def _require_user():
    if frappe.session.user == "Guest":
        frappe.throw("Login required", frappe.PermissionError)
    return frappe.session.user


def _user_roles(user):
    return set(frappe.get_roles(user))


def _detect_segment(roles: set[str]) -> str:
    if {"MoH Super Admin", "ALIS Home Officer"} & roles:
        return "dept"
    if {"ALIS DM", "ALIS District Operator"} & roles:
        return "distt"
    if "ALIS Dealer" in roles:
        return "dealer"
    return "citizen"


def _active_district(user: str):
    posting = frappe.db.get_value(
        "Officer Posting",
        {"user": user, "is_active": 1},
        ["district"],
        as_dict=True,
    )
    if posting and posting.get("district"):
        return posting.get("district")

    citizen = frappe.db.get_value(
        "ALIS Citizen",
        {"user": user},
        ["district"],
        as_dict=True,
    )
    if citizen and citizen.get("district"):
        return citizen.get("district")
    return None


def _dealer_profile_for_user(user: str):
    """Return active ALIS Dealer Profile mapped to the given user (if any)."""
    if not _doctype_exists("ALIS Dealer Profile"):
        return None

    # First, find a profile where the user is explicitly mapped via the child table.
    profile_name = frappe.db.get_value(
        "ALIS Dealer User Map",
        {"user": user, "parenttype": "ALIS Dealer Profile"},
        "parent",
    )
    rows = []
    if profile_name:
        rows = frappe.get_all(
            "ALIS Dealer Profile",
            filters={"name": profile_name},
            fields=["name", "dealer_name", "company", "primary_warehouse", "dealer_status"],
            limit=1,
            ignore_permissions=True,
        )

    if not rows:
        rows = frappe.get_all(
            "ALIS Dealer Profile",
            filters={"owner": user},
            fields=["name", "dealer_name", "company", "primary_warehouse", "dealer_status"],
            limit=1,
            ignore_permissions=True,
        )

    # Development / single-tenant safety net:
    # If the user has the Dealer role but is not explicitly mapped,
    # and there is only one active Dealer Profile, use it.
    if not rows and "ALIS Dealer" in _user_roles(user):
        fallback = frappe.get_all(
            "ALIS Dealer Profile",
            filters={"dealer_status": ("!=", "Blocked")},
            fields=["name", "dealer_name", "company", "primary_warehouse", "dealer_status"],
            limit=2,
            ignore_permissions=True,
        )
        if len(fallback) == 1:
            rows = fallback

    if not rows:
        return None

    profile = rows[0]
    allowed = []
    if _doctype_exists("ALIS Dealer Warehouse Map"):
        allowed_rows = frappe.get_all(
            "ALIS Dealer Warehouse Map",
            filters={"parent": profile.get("name")},
            fields=["warehouse"],
            limit=100,
            ignore_permissions=True,
        )
        allowed = [r.get("warehouse") for r in allowed_rows if r.get("warehouse")]
    profile["allowed_warehouses"] = allowed
    return profile


def _default_tax_category(company: str | None = None):
    preferred = frappe.defaults.get_user_default("alis_sales_tax_category") or frappe.defaults.get_global_default("alis_sales_tax_category")
    if preferred and frappe.db.exists("Tax Category", preferred):
        return preferred
    arms = "Arms Sales Tax Category"
    if frappe.db.exists("Tax Category", arms):
        return arms
    template_row = None
    if company and frappe.db.exists("DocType", "Sales Taxes and Charges Template"):
        template_row = frappe.db.get_value(
            "Sales Taxes and Charges Template",
            {"company": company, "disabled": 0},
            ["tax_category"],
            order_by="modified desc",
        )
    return template_row[0] if template_row and template_row[0] else None


def _default_sales_tax_template(company: str | None, tax_category: str | None = None):
    if not company:
        return None
    filters = {"company": company, "disabled": 0}
    if tax_category:
        filters["tax_category"] = tax_category
    row = frappe.get_all(
        "Sales Taxes and Charges Template",
        filters=filters,
        fields=["name"],
        order_by="is_default desc, modified desc",
        limit=1,
        ignore_permissions=True,
    )
    return row[0].name if row else None


def _arms_item_filters(company: str | None = None):
    filters = {"disabled": 0, "is_sales_item": 1}
    ig_default = (
        frappe.defaults.get_user_default("alis_arms_item_group")
        or frappe.defaults.get_global_default("alis_arms_item_group")
    )
    if (
        not ig_default
        and company
        and frappe.db.has_column("Company", "default_item_group")
    ):
        ig_default = frappe.db.get_value("Company", company, "default_item_group")
    if ig_default and frappe.db.exists("Item Group", ig_default):
        filters["item_group"] = ig_default
    return filters


@lru_cache(maxsize=None)
def _doctype_exists(doctype: str) -> bool:
    try:
        return bool(frappe.db.exists("DocType", doctype))
    except Exception:
        return False


def _maybe_district_filter(base_filters: dict, doctype: str, district: str | None):
    filters = dict(base_filters or {})
    try:
        if district and frappe.db.has_column(doctype, "district"):
            filters["district"] = district
    except Exception:
        pass
    return filters


def _status_counts(filters: dict | None):
    filters = filters or {}
    status_expr = (
        "IFNULL(workflow_state, application_status)"
        if frappe.db.has_column(APPLICATION_DOCTYPE, "workflow_state")
        else "application_status"
    )
    rows = frappe.get_all(
        APPLICATION_DOCTYPE,
        filters=filters,
        fields=[f"{status_expr} as status", "count(*) as total"],
        group_by=status_expr,
        order_by="total desc",
    )
    return [
        {"status": r.get("status") or "Unknown", "total": int(r.get("total") or 0)}
        for r in rows
    ]


def _stage_counts(filters: dict | None):
    filters = filters or {}
    rows = frappe.get_all(
        APPLICATION_DOCTYPE,
        filters=filters,
        fields=["current_stage as stage", "count(*) as total"],
        group_by="current_stage",
        order_by="total desc",
    )
    return [
        {"stage": r.get("stage") or "Unassigned", "total": int(r.get("total") or 0)}
        for r in rows
    ]


def _recent_records(filters: dict | None):
    filters = filters or {}
    return frappe.get_all(
        APPLICATION_DOCTYPE,
        filters=filters,
        fields=[
            "name",
            "application_status",
            "workflow_state",
            "current_stage",
            "district",
            "submission_date",
        ],
        order_by="modified desc",
        limit_page_length=8,
    )


def _recent_material_requests(filters: dict | None):
    filters = filters or {}
    base_fields = [
        "name",
        "workflow_state",
        "status",
        "material_request_type",
        "schedule_date",
        "transaction_date",
    ]
    if frappe.db.has_column("Material Request", "district"):
        base_fields.append("district")
    rows = frappe.get_all(
        "Material Request",
        filters=filters,
        fields=base_fields,
        order_by="modified desc",
        limit_page_length=8,
        ignore_permissions=True,
    )
    for r in rows:
        r["workflow_status"] = r.get("workflow_state") or r.get("status")
    return rows


def _pending_count(status_counts):
    return sum(
        c.get("total", 0)
        for c in status_counts
        if str(c.get("status", "")).lower() not in {"approved", "rejected", "cancelled"}
    )


def _module_menu(segment: str):
    if segment == "dept":
        return {
            "segment_label": "Department",
            "items": [
                "State Overview",
                "District Performance",
                "Workload & Aging",
                "Escalations",
            ],
        }
    if segment == "distt":
        return {
            "segment_label": "District Ops",
            "items": [
                "District Queue",
                "Police Verification",
                "Field Tasks",
                "Reports",
            ],
        }
    if segment == "dealer":
        return {
            "segment_label": "Dealer Workspace",
            "items": [
                "Assigned Applications",
                "Fulfilment",
                "Inventory & Compliance",
            ],
        }
    return {
        "segment_label": "Citizen",
        "items": [
            "Apply New Licence",
            "Track Applications",
            "Profile & Documents",
        ],
    }


def _dealer_metrics(user: str):
    row = frappe.db.sql(
        """
        select
            sum(case when application_status in ('Pending','In Progress','Draft') then 1 else 0 end) as pending,
            sum(case when application_status='Approved' then 1 else 0 end) as approved,
            sum(case when application_status in ('Rejected','Cancelled') then 1 else 0 end) as rejected,
            sum(case when datediff(now(), coalesce(submission_date, creation)) <= 3 then 1 else 0 end) as age_0_3,
            sum(case when datediff(now(), coalesce(submission_date, creation)) between 4 and 7 then 1 else 0 end) as age_4_7,
            sum(case when datediff(now(), coalesce(submission_date, creation)) > 7 then 1 else 0 end) as age_gt_7
        from `tabArms Licence Application`
        where assigned_officer=%s
        """,
        user,
        as_dict=True,
    )[0]

    return {
        "pending": row.pending or 0,
        "approved": row.approved or 0,
        "rejected": row.rejected or 0,
        "aging": {
            "age_0_3": row.age_0_3 or 0,
            "age_4_7": row.age_4_7 or 0,
            "age_gt_7": row.age_gt_7 or 0,
        },
        "by_stage": _stage_counts({"assigned_officer": user}),
        "by_status": _status_counts({"assigned_officer": user}),
        "recent_pending": frappe.get_all(
            APPLICATION_DOCTYPE,
            filters={
                "assigned_officer": user,
                "application_status": ["in", ["Pending", "In Progress", "Draft"]],
            },
            fields=[
                "name",
                "applicant_name",
                "application_status",
                "current_stage",
                "district",
                "submission_date",
            ],
            order_by="submission_date asc",
            limit_page_length=6,
        ),
    }


def _dm_mr_summary(user: str):
    has_district = frappe.db.has_column("Material Request", "district")
    district = _active_district(user)
    filters = {}
    if has_district and district:
        filters["district"] = district

    status_expr = (
        "IFNULL(workflow_state, status)"
        if frappe.db.has_column("Material Request", "workflow_state")
        else "status"
    )
    rows = frappe.get_all(
        "Material Request",
        filters=filters,
        fields=[f"{status_expr} as status", "count(*) as total"],
        group_by=status_expr,
        order_by="total desc",
        ignore_permissions=True,
    )
    counts = [
        {"status": r.get("status") or "Unknown", "total": int(r.get("total") or 0)}
        for r in rows
    ]
    total = sum(c.get("total", 0) for c in counts)
    pending = sum(
        c.get("total", 0)
        for c in counts
        if "pending" in str(c.get("status", "")).lower()
    )
    approved = sum(
        c.get("total", 0)
        for c in counts
        if "approved" in str(c.get("status", "")).lower()
    )
    rejected = sum(
        c.get("total", 0)
        for c in counts
        if any(k in str(c.get("status", "")).lower() for k in ["reject", "sent back"])
    )
    return {
        "counts": counts,
        "total": total,
        "pending": pending,
        "approved": approved,
        "rejected": rejected,
    }


@frappe.whitelist()
def session_context():
    """Lightweight session probe for SPA screens."""
    user = _require_user()
    roles = _user_roles(user)
    segment = _detect_segment(roles)
    return {
        "ok": True,
        "user": user,
        "full_name": frappe.get_value("User", user, "full_name"),
        "roles": list(roles),
        "segment": segment,
        "district": _active_district(user),
        "session_id": frappe.session.sid,
        "csrf_token": frappe.session.data.csrf_token,
        "server_time": frappe.utils.now(),
    }


@frappe.whitelist()
def dashboard():
    user = _require_user()
    roles = _user_roles(user)
    segment = _detect_segment(roles)
    district = _active_district(user)

    filters = {}
    if segment == "citizen":
        filters["applicant_user"] = user
    elif segment == "dealer":
        filters["assigned_officer"] = user
    elif segment == "distt" and district:
        filters["district"] = district

    status_counts = _status_counts(filters)
    stage_counts = _stage_counts(filters)
    recent = _recent_records(filters)
    recent_mrs = []
    dm_mr_summary = None

    mr_filters = {}
    if segment == "dealer":
        mr_filters["owner"] = user
    elif segment == "distt" and district:
        if frappe.db.has_column("Material Request", "district"):
            mr_filters["district"] = district
        if "ALIS DM" in roles:
            dm_mr_summary = _dm_mr_summary(user)
    elif segment == "dept":
        mr_filters = {}
    else:
        mr_filters = None

    if mr_filters is not None:
        recent_mrs = _recent_material_requests(mr_filters)

    total = sum(c.get("total", 0) for c in status_counts)
    approved = sum(
        c.get("total", 0)
        for c in status_counts
        if str(c.get("status", "")).lower() == "approved"
    )
    rejected = sum(
        c.get("total", 0)
        for c in status_counts
        if str(c.get("status", "")).lower() in {"rejected", "cancelled"}
    )
    pending = _pending_count(status_counts)

    module_menu = _module_menu(segment)
    module_menu["items"] = module_menu["items"] + [
        f"Role Scope: {segment.upper()}",
    ]

    dealer_summary = None
    if segment == "dealer":
        dealer_summary = {
            "pending_assignments": frappe.get_all(
                APPLICATION_DOCTYPE,
                filters={"assigned_officer": user, "application_status": ["in", ["Pending", "In Progress", "Draft"]]},
                fields=["name", "application_status", "current_stage", "district", "submission_date as assigned_on"],
                order_by="modified desc",
                limit_page_length=5,
            ),
            "upcoming_tasks": frappe.get_all(
                APPLICATION_DOCTYPE,
                filters={"assigned_officer": user, "application_status": ["in", ["Approved"]]},
                fields=["name", "application_status", "current_stage", "district", "submission_date as assigned_on"],
                order_by="submission_date asc",
                limit_page_length=5,
            ),
        }
        dealer_metrics = _dealer_metrics(user)
    else:
        dealer_metrics = None

    distt_summary = None
    if segment == "distt":
        distt_summary = {
            "district": district,
            "queue": frappe.get_all(
                APPLICATION_DOCTYPE,
                filters={**filters},
                fields=["name", "applicant_name", "application_status", "current_stage", "district", "submission_date"],
                order_by="modified desc",
                limit_page_length=6,
            ),
            "field_verifications": frappe.get_all(
                APPLICATION_DOCTYPE,
                filters={**filters, "current_stage": ["in", ["Police Verification", "Field Inspection"]]},
                fields=["name", "applicant_name", "current_stage", "district", "submission_date"],
                order_by="submission_date asc",
                limit_page_length=6,
            ),
        }

    dept_summary = None
    if segment == "dept":
        dept_summary = {
            "hotspots": frappe.get_all(
                APPLICATION_DOCTYPE,
                fields=["district", "count(*) as pending"],
                filters={"application_status": ["in", ["Pending", "In Progress", "Draft"]]},
                group_by="district",
                order_by="pending desc",
                limit_page_length=6,
            ),
            "aging": frappe.get_all(
                APPLICATION_DOCTYPE,
                fields=[
                    "application_status as label",
                    "count(*) as total",
                ],
                filters={},
                group_by="application_status",
                order_by="total desc",
                limit_page_length=6,
            ),
        }

    return {
        "ok": True,
        "user": {"id": user, "full_name": frappe.get_value("User", user, "full_name")},
        "roles": list(roles),
        "segment": segment,
        "district": district,
        "status_counts": status_counts,
        "stage_counts": stage_counts,
        "recent": recent,
        "recent_mrs": recent_mrs,
        "dm_mr_summary": dm_mr_summary,
        "totals": {
            "total": total,
            "pending": pending,
            "approved": approved,
            "rejected": rejected,
            "assigned_to_me": frappe.db.count(
                APPLICATION_DOCTYPE, {"assigned_officer": user}
            )
            if segment in {"dealer", "distt", "dept"}
            else None,
        },
        "module_menu": module_menu,
        "dealer_summary": dealer_summary,
        "dealer_metrics": dealer_metrics,
        "distt_summary": distt_summary,
        "dept_summary": dept_summary,
    }


@frappe.whitelist()
def dealer_material_requests(status=None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Requisition data.", frappe.PermissionError)

    page = max(1, cint(frappe.form_dict.get("page") or 1))
    page_size = cint(frappe.form_dict.get("page_size") or 20)
    page_size = max(1, min(page_size, 100))
    search = (frappe.form_dict.get("search") or "").strip()
    order_by = (frappe.form_dict.get("order_by") or "modified desc").lower()
    allowed_order = {
        "modified desc": "modified desc",
        "modified asc": "modified asc",
        "transaction_date desc": "transaction_date desc",
        "transaction_date asc": "transaction_date asc",
        "schedule_date desc": "schedule_date desc",
        "schedule_date asc": "schedule_date asc",
        "status desc": "status desc",
        "status asc": "status asc",
        "material_request_type desc": "material_request_type desc",
        "material_request_type asc": "material_request_type asc",
        "name desc": "name desc",
        "name asc": "name asc",
    }
    order_by_sql = allowed_order.get(order_by, "modified desc")

    filters = {"owner": user}
    if status and status.lower() != "all":
        filters["status"] = status

    # search across MR name and linked PO number (if provided)
    if search:
        search_like = f"%{search}%"
        candidates = set(
            frappe.get_all(
                "Material Request",
                filters={**filters, "name": ["like", search_like]},
                pluck="name",
                limit_page_length=0,
                ignore_permissions=True,
            )
        )

        po_links = frappe.get_all(
            "Purchase Order Item",
            filters={"parent": ["like", search_like], "material_request": ["is", "set"]},
            fields=["distinct material_request as material_request"],
            limit_page_length=200,
            ignore_permissions=True,
        )
        po_names = [row.get("material_request") for row in po_links if row.get("material_request")]
        if po_names:
            owned_pos = frappe.get_all(
                "Material Request",
                filters={**filters, "name": ["in", po_names]},
                pluck="name",
                ignore_permissions=True,
            )
            candidates.update(owned_pos)

        if candidates:
            filters["name"] = ["in", list(candidates)]
        else:
            filters["name"] = ["like", search_like]

    total_rows = frappe.db.count("Material Request", filters=filters)

    if total_rows and (page - 1) * page_size >= total_rows:
        page = max(1, math.ceil(total_rows / page_size))

    status_counts = frappe.get_all(
        "Material Request",
        filters=filters,
        fields=["status", "count(*) as total"],
        group_by="status",
        order_by="total desc",
        ignore_permissions=True,
    )
    monthly = frappe.db.sql(
        """
        select date_format(transaction_date, '%%Y-%%m') as ym,
               date_format(transaction_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabMaterial Request`
        where owner=%s
        group by ym
        order by ym desc
        limit 6
        """,
        user,
        as_dict=True,
    )

    recent = frappe.get_all(
        "Material Request",
        filters=filters,
        fields=[
            "name",
            "status",
            "workflow_state",
            "material_request_type",
            "schedule_date",
            "transaction_date",
        ],
        order_by=order_by_sql,
        limit_start=(page - 1) * page_size,
        limit_page_length=page_size,
        ignore_permissions=True,
    )

    if recent:
        mr_names = [r.get("name") for r in recent if r.get("name")]
        if mr_names:
            po_links = frappe.get_all(
                "Purchase Order Item",
                filters={"material_request": ["in", mr_names]},
                fields=["material_request", "parent"],
                group_by="material_request",
                order_by="modified desc",
                limit_page_length=len(mr_names),
                ignore_permissions=True,
            )
            po_map = {row.material_request: row.parent for row in po_links}
            for r in recent:
                r["purchase_order"] = po_map.get(r.get("name"))

    totals = {
        "total": sum((c.get("total") or 0) for c in status_counts),
        "open": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() in {"draft", "pending approval", "stopped"}),
        "ordered": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() in {"ordered", "partial ordered"}),
        "completed": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() in {"stopped", "completed", "closed"}),
    }
    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)

    return {
        "ok": True,
        "status_counts": [
            {"status": c.get("status") or "Unknown", "total": int(c.get("total") or 0)}
            for c in status_counts
        ],
        "monthly": [
            {
                "month": m.get("ym"),
                "month_label": m.get("month_label") or m.get("ym"),
                "total": int(m.get("total") or 0),
            }
            for m in monthly
        ],
        "recent": recent,
        "page": page,
        "page_size": page_size,
        "total": total_rows,
        "totals": totals,
        "max_status": max_status,
        "max_monthly": max_monthly,
    }

@frappe.whitelist()
def dm_material_requests():
    """Material Requests visible to DM (workflow-driven)."""
    user = _require_user()
    if "ALIS DM" not in _user_roles(user):
        frappe.throw("Only District Magistrates can access this list.", frappe.PermissionError)

    district = _active_district(user)
    has_district = frappe.db.has_column("Material Request", "district")
    page = max(1, cint(frappe.form_dict.get("page") or 1))
    page_size = max(1, min(cint(frappe.form_dict.get("page_size") or 20), 100))
    search = (frappe.form_dict.get("search") or "").strip()
    status = frappe.form_dict.get("status")
    order_by_in = (frappe.form_dict.get("order_by") or "modified desc").lower()
    allowed_order = {
        "modified desc": "modified desc",
        "transaction_date desc": "transaction_date desc",
        "transaction_date asc": "transaction_date asc",
        "schedule_date desc": "schedule_date desc",
        "schedule_date asc": "schedule_date asc",
        "name desc": "name desc",
        "name asc": "name asc",
    }
    order_by = allowed_order.get(order_by_in, "modified desc")

    filters = {}
    if status and status.lower() != "all":
        filters["workflow_state"] = status
    if has_district and district:
        filters["district"] = district

    if search:
        filters["name"] = ["like", f"%{search}%"]

    total = frappe.db.count("Material Request", filters=filters)

    if total and (page - 1) * page_size >= total:
        page = max(1, math.ceil(total / page_size))

    fields = [
        "name",
        "owner",
        "transaction_date",
        "workflow_state",
        "status",
        "material_request_type",
        "schedule_date",
    ]
    if has_district:
        fields.append("district")

    rows = frappe.get_all(
        "Material Request",
        filters=filters,
        fields=fields,
        order_by=order_by,
        limit_start=(page - 1) * page_size,
        limit_page_length=page_size,
        ignore_permissions=True,
    )

    # attach owner full name
    for r in rows:
        r["owner_full_name"] = frappe.get_value("User", r.get("owner"), "full_name")

    status_counts = frappe.get_all(
        "Material Request",
        filters=filters,
        fields=["workflow_state as status", "count(*) as total"],
        group_by="workflow_state",
        order_by="total desc",
        ignore_permissions=True,
    )
    monthly = frappe.db.sql(
        """
        select date_format(transaction_date, '%%Y-%%m') as ym,
               date_format(transaction_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabMaterial Request`
        where 1=1
          {wf_clause}
          {dist_clause}
        group by ym
        order by ym desc
        limit 6
        """.format(
            wf_clause="and workflow_state=%s" if status and status.lower() != "all" else "",
            dist_clause="and district=%s" if has_district and district else "",
        ),
        tuple(
            x
            for x in [
                status if status and status.lower() != "all" else None,
                district if has_district and district else None,
            ]
            if x is not None
        ),
        as_dict=True,
    )

    return {
        "ok": True,
        "items": rows,
        "district": district,
        "states": _mr_workflow_states(),
        "total": total,
        "page": page,
        "page_size": page_size,
        "status_counts": [{"status": s.get("status") or "Unknown", "total": int(s.get("total") or 0)} for s in status_counts],
        "monthly": [
            {"month": m.get("ym"), "month_label": m.get("month_label") or m.get("ym"), "total": int(m.get("total") or 0)}
            for m in monthly
        ],
        "max_status": max([int(s.get("total") or 0) for s in status_counts], default=0),
        "max_monthly": max([int(m.get("total") or 0) for m in monthly], default=0),
    }


def _mr_workflow_states():
    wf = frappe.get_all(
        "Workflow",
        filters={"document_type": "Material Request", "is_active": 1},
        fields=["name"],
        order_by="modified desc",
        limit=1,
    )
    if not wf:
        return []
    states = frappe.get_all(
        "Workflow Document State",
        filters={"parent": wf[0].name},
        fields=["state"],
        order_by="idx asc",
    )
    return [s.state for s in states]


def _dm_assert(user):
    if "ALIS DM" not in _user_roles(user):
        frappe.throw("Only District Magistrates can perform this action.", frappe.PermissionError)


@frappe.whitelist()
def dm_material_request_detail(name: str):
    user = _require_user()
    _dm_assert(user)
    district = _active_district(user)
    has_district = frappe.db.has_column("Material Request", "district")

    mr = frappe.get_doc("Material Request", name)
    if not getattr(mr, "district", None) and has_district:
        mr.district = frappe.db.get_value("Material Request", mr.name, "district")
    if has_district and district and getattr(mr, "district", None) and mr.district != district:
        frappe.throw("You can only view requests from your district.", frappe.PermissionError)

    transitions, wf_warning = _safe_transitions(mr, user)
    actions = [t.get("action") for t in transitions] if transitions else []

    return {
        "ok": True,
        "doc": _hydrate_mr_doc(mr),
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(mr, "workflow_state", None),
        "workflow_warning": wf_warning,
        "owner_full_name": frappe.get_value("User", mr.owner, "full_name"),
        "submitted_on": mr.transaction_date,
        "can_act": bool(actions),
    }


@frappe.whitelist()
def dm_material_request_action(name: str, action: str, comment: str | None = None):
    user = _require_user()
    _dm_assert(user)
    district = _active_district(user)
    has_district = frappe.db.has_column("Material Request", "district")

    mr = frappe.get_doc("Material Request", name)
    if not getattr(mr, "district", None) and has_district:
        mr.district = frappe.db.get_value("Material Request", mr.name, "district")
    if has_district and district and getattr(mr, "district", None) and mr.district != district:
        frappe.throw("You can only act on requests from your district.", frappe.PermissionError)

    transitions, wf_warning = _safe_transitions(mr, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow.", frappe.PermissionError)

    apply_workflow(mr, action)
    if comment:
        mr.add_comment("Workflow", comment)
    mr.reload()
    transitions, wf_warning = _safe_transitions(mr, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_mr_doc(mr),
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(mr, "workflow_state", None),
        "workflow_warning": wf_warning,
        "owner_full_name": frappe.get_value("User", mr.owner, "full_name"),
        "submitted_on": mr.transaction_date,
        "can_act": bool(actions),
    }

    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)

    return {
        "ok": True,
        "status_counts": [
            {"status": c.get("status") or "Unknown", "total": int(c.get("total") or 0)}
            for c in status_counts
        ],
        "monthly": [
            {
                "month": m.get("ym"),
                "month_label": m.get("month_label") or m.get("ym"),
                "total": int(m.get("total") or 0),
            }
            for m in monthly
        ],
        "recent": recent,
        "totals": totals,
        "max_status": max_status,
        "max_monthly": max_monthly,
    }


@frappe.whitelist()
def dealer_purchase_orders(status=None, page: int = 1, page_size: int = 20, search: str | None = None, from_date: str | None = None, to_date: str | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Orders.", frappe.PermissionError)

    filters = {"owner": user}
    if status and status.lower() != "all":
        filters["status"] = status
    if from_date:
        filters["transaction_date"] = [">=", from_date]
    if to_date:
        if "transaction_date" in filters and isinstance(filters["transaction_date"], list) and filters["transaction_date"][0] == ">=":
            filters["transaction_date"] = ["between", [filters["transaction_date"][1], to_date]]
        else:
            filters["transaction_date"] = ["<=", to_date]

    # base list with pagination
    start = max(0, (int(page) - 1) * int(page_size))
    fields = ["name", "status", "transaction_date", "schedule_date", "grand_total", "supplier", "company"]
    common_kwargs = dict(filters=filters, fields=fields, start=start, page_length=page_size, ignore_permissions=True, order_by="modified desc")
    if search:
        common_kwargs["or_filters"] = [["name", "like", f"%{search}%"], ["supplier", "like", f"%{search}%"]]
    data = frappe.get_list("Purchase Order", **common_kwargs)
    total = frappe.db.count("Purchase Order", filters=filters)

    status_counts = frappe.get_all(
        "Purchase Order",
        filters=filters,
        fields=["status", "count(*) as total"],
        group_by="status",
        order_by="total desc",
        ignore_permissions=True,
    )

    monthly = frappe.db.sql(
        """
        select date_format(transaction_date, '%%Y-%%m') as ym,
               date_format(transaction_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabPurchase Order`
        where owner=%s
        group by ym
        order by ym desc
        limit 6
        """,
        user,
        as_dict=True,
    )

    recent = frappe.get_all(
        "Purchase Order",
        filters=filters,
        fields=[
            "name",
            "status",
            "transaction_date",
            "schedule_date",
            "grand_total",
            "supplier",
        ],
        order_by="modified desc",
        limit_page_length=20,
        ignore_permissions=True,
    )

    totals = {
        "total": sum((c.get("total") or 0) for c in status_counts),
        "open": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() in {"draft", "to receive and bill", "to receive", "to bill"}),
        "completed": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() in {"completed", "closed"}),
    }
    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)

    return {
        "ok": True,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "status_counts": [
            {"status": c.get("status") or "Unknown", "total": int(c.get("total") or 0)}
            for c in status_counts
        ],
        "recent": recent,
        "totals": totals,
        "max_status": max_status,
        "monthly": [
            {"month": m.get("ym"), "month_label": m.get("month_label") or m.get("ym"), "total": int(m.get("total") or 0)}
            for m in monthly
        ],
        "max_monthly": max_monthly,
    }


@frappe.whitelist()
def purchase_order_detail(name: str):
    """Fetch a Purchase Order with workflow-aware metadata."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Orders.", frappe.PermissionError)
    _assert_po_owner(name, user)

    po = frappe.get_doc("Purchase Order", name)
    transitions, wf_warning = _safe_transitions(po, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_po_doc(po),
        "editable": po.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(po, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def update_purchase_order(name: str, payload: dict | str | None = None, **kwargs):
    """Update a draft Purchase Order using the backend system validations."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can update Purchase Orders.", frappe.PermissionError)
    _assert_po_owner(name, user)

    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    po = frappe.get_doc("Purchase Order", name)
    if po.docstatus != 0:
        frappe.throw("Only Draft Purchase Orders can be edited.")

    simple_fields = [
        "transaction_date",
        "schedule_date",
        "supplier",
        "company",
        "buying_price_list",
        "remarks",
        "tc_name",
    ]
    for fieldname in simple_fields:
        if fieldname in data:
            setattr(po, fieldname, data.get(fieldname))

    rows = data.get("items")
    if rows is not None:
        if not rows:
            frappe.throw("At least one item is required.")
        po.items = []
        for row in rows:
            item_code = (row.get("item_code") or "").strip()
            if not item_code:
                frappe.throw("Item Code is required for all rows.")
            if not frappe.db.exists("Item", item_code):
                frappe.throw(f"Item Code {item_code} does not exist.")
            try:
                qty = float(row.get("qty") or 0)
            except Exception:
                qty = 0
            if qty <= 0:
                frappe.throw(f"Quantity for {item_code} must be greater than zero.")
            po.append(
                "items",
                {
                    "item_code": item_code,
                    "qty": qty,
                    "description": row.get("description"),
                    "uom": row.get("uom") or frappe.get_value("Item", item_code, "stock_uom"),
                    "rate": row.get("rate"),
                    "warehouse": row.get("warehouse"),
                    "schedule_date": row.get("schedule_date") or po.schedule_date,
                },
            )

    po.save(ignore_permissions=True)
    po.reload()
    transitions, wf_warning = _safe_transitions(po, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_po_doc(po),
        "editable": po.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(po, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def submit_purchase_order(name: str):
    """Submit a draft Purchase Order using standard the backend system submit."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can submit Purchase Orders.", frappe.PermissionError)
    _assert_po_owner(name, user)

    po = frappe.get_doc("Purchase Order", name)
    if po.docstatus != 0:
        frappe.throw("Only Draft Purchase Orders can be submitted.")

    po.submit()
    po.reload()
    transitions, wf_warning = _safe_transitions(po, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_po_doc(po),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(po, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def purchase_order_action(name: str, action: str):
    """Apply a workflow action to a Purchase Order."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can perform actions on Purchase Orders.", frappe.PermissionError)
    _assert_po_owner(name, user)

    po = frappe.get_doc("Purchase Order", name)
    transitions, wf_warning = _safe_transitions(po, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow. Allowed: {', '.join(allowed) if allowed else 'None'}", frappe.PermissionError)

    apply_workflow(po, action)
    po.reload()
    transitions, wf_warning = _safe_transitions(po, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_po_doc(po),
        "editable": po.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(po, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def purchase_order_transitions(name: str):
    """Expose workflow transitions for Purchase Order."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Orders.", frappe.PermissionError)
    _assert_po_owner(name, user)
    po = frappe.get_doc("Purchase Order", name)
    transitions, wf_warning = _safe_transitions(po, user)
    return {"ok": True, "transitions": transitions or [], "workflow_warning": wf_warning}


# --- Purchase Receipt (slice 1) ---


def _hydrate_pr(doc):
    po_name = getattr(doc, "purchase_order", None)
    po_status = frappe.get_value("Purchase Order", po_name, "status") if po_name else None
    return {
        "name": doc.name,
        "doctype": doc.doctype,
        "owner": doc.owner,
        "status": doc.status,
        "workflow_state": getattr(doc, "workflow_state", None),
        "docstatus": doc.docstatus,
        "posting_date": doc.posting_date,
        "posting_time": str(getattr(doc, "posting_time", "") or ""),
        "supplier": getattr(doc, "supplier", None),
        "supplier_name": getattr(doc, "supplier_name", None),
        "company": doc.company,
        "supplier_delivery_note": getattr(doc, "supplier_delivery_note", None),
        "apply_putaway_rule": bool(getattr(doc, "apply_putaway_rule", False)),
        "is_return": bool(getattr(doc, "is_return", False)),
        "return_against": getattr(doc, "return_against", None),
        "cost_center": getattr(doc, "cost_center", None),
        "project": getattr(doc, "project", None),
        "accounting_dimensions": getattr(doc, "accounting_dimensions", None),
        "currency": getattr(doc, "currency", None),
        "conversion_rate": getattr(doc, "conversion_rate", None),
        "buying_price_list": getattr(doc, "buying_price_list", None),
        "price_list_currency": getattr(doc, "price_list_currency", None),
        "plc_conversion_rate": getattr(doc, "plc_conversion_rate", None),
        "ignore_pricing_rule": bool(getattr(doc, "ignore_pricing_rule", False)),
        "scan_barcode": getattr(doc, "scan_barcode", None),
        "accepted_warehouse": getattr(doc, "accepted_warehouse", None),
        "rejected_warehouse": getattr(doc, "rejected_warehouse", None),
        "is_subcontracted": bool(getattr(doc, "is_subcontracted", False)),
        "set_warehouse": getattr(doc, "set_warehouse", None),
        "tax_category": getattr(doc, "tax_category", None),
        "taxes_and_charges_template": getattr(doc, "taxes_and_charges_template", None),
        "purchase_order": po_name,
        "po_status": po_status,
        "items": [
            {
                "name": row.name,
                "item_code": row.item_code,
                "item_name": row.item_name,
                "description": row.description,
                "qty": float(row.qty or 0),
                "accepted_qty": float(
                    (getattr(row, "accepted_qty", None))
                    if getattr(row, "accepted_qty", None) is not None
                    else (flt(row.qty or 0) - flt(getattr(row, "rejected_qty", 0) or 0))
                ),
                "received_qty": float(getattr(row, "received_qty", None) or row.qty or 0),
                "rejected_qty": float(getattr(row, "rejected_qty", 0) or 0),
                "uom": row.uom,
                "warehouse": row.warehouse,
                "rate": float(row.rate or 0),
                "amount": float(row.amount or 0),
                "idx": row.idx,
            }
            for row in doc.items
        ],
        "total_qty": float(getattr(doc, "total_qty", 0) or 0),
        "total_net_weight": float(getattr(doc, "total_net_weight", 0) or 0),
        "net_total": float(getattr(doc, "net_total", 0) or 0),
        "total": float(getattr(doc, "total", 0) or 0),
        "other_charges_added": float(getattr(doc, "other_charges_added", 0) or 0),
        "other_charges_deducted": float(getattr(doc, "other_charges_deducted", 0) or 0),
        "total_taxes_and_charges": float(getattr(doc, "total_taxes_and_charges", 0) or 0),
        "rounding_adjustment": float(getattr(doc, "rounding_adjustment", 0) or 0),
        "rounded_total": float(getattr(doc, "rounded_total", 0) or 0),
        "grand_total": float(getattr(doc, "grand_total", 0) or 0),
    }


@frappe.whitelist()
def purchase_receipt_meta():
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Receipts.", frappe.PermissionError)
    return {
        "ok": True,
        "meta": _get_meta("Purchase Receipt"),
        "item_meta": _get_meta("Purchase Receipt Item"),
    }


@frappe.whitelist()
def purchase_receipt_list(
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    status: str | None = None,
    company: str | None = None,
    supplier: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Receipts.", frappe.PermissionError)
    start = max(0, (int(page) - 1) * int(page_size))
    filters: dict[str, object] = {}
    if status and status.lower() != "all":
        filters["status"] = status
    if company:
        filters["company"] = company
    if supplier:
        filters["supplier"] = supplier
    if from_date:
        filters["posting_date"] = filters.get("posting_date") or []
        filters["posting_date"] = [">=", from_date]
    if to_date:
        # use combined between if from already added
        if "posting_date" in filters and isinstance(filters["posting_date"], list) and filters["posting_date"][0] == ">=":
            filters["posting_date"] = ["between", [filters["posting_date"][1], to_date]]
        else:
            filters["posting_date"] = ["<=", to_date]
    fields = ["name", "status", "posting_date", "supplier", "company", "grand_total"]
    or_filters = []
    if search:
        or_filters = [["name", "like", f"%{search}%"], ["supplier", "like", f"%{search}%"], ["company", "like", f"%{search}%"]]
    data = frappe.get_list(
        "Purchase Receipt",
        filters=filters,
        fields=fields,
        start=start,
        page_length=page_size,
        or_filters=or_filters,
        order_by="modified desc",
    )
    # annotate purchase invoice (if any)
    for row in data:
        pi_row = frappe.get_all(
            "Purchase Invoice Item",
            filters={"purchase_receipt": row.name},
            fields=["parent"],
            limit=1,
            order_by="creation desc",
            ignore_permissions=True,
        )
        row["purchase_invoice"] = pi_row[0].get("parent") if pi_row else None
    total = frappe.db.count("Purchase Receipt", filters=filters)
    status_counts_raw = frappe.get_all(
        "Purchase Receipt",
        filters=filters,
        fields=["status", "count(*) as total"],
        group_by="status",
        order_by="total desc",
    )
    status_counts = [{"status": s.get("status") or "Unknown", "total": int(s.get("total") or 0)} for s in status_counts_raw]
    monthly = frappe.db.sql(
        """
        select date_format(posting_date, '%%Y-%%m') as ym,
               date_format(posting_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabPurchase Receipt`
        {where_clause}
        group by ym
        order by ym desc
        limit 6
        """.format(
            where_clause="where " + " and ".join([f"{k}=%s" for k in filters.keys()]) if filters else ""
        ),
        tuple(filters.values()),
        as_dict=True,
    )
    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)
    totals = {
        "total": total,
        "draft": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "draft"),
        "submitted": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "submitted"),
        "cancelled": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "cancelled"),
        "completed": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "completed"),
    }
    return {
        "ok": True,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "status_counts": status_counts,
        "monthly": [
            {"month": m.get("ym"), "month_label": m.get("month_label") or m.get("ym"), "total": int(m.get("total") or 0)}
            for m in monthly
        ],
        "totals": totals,
        "max_status": max_status,
        "max_monthly": max_monthly,
    }


@frappe.whitelist()
def purchase_receipt_detail(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user)
    doc = frappe.get_doc("Purchase Receipt", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pr(doc),
        "editable": doc.docstatus == 0,
        "meta": _get_meta("Purchase Receipt"),
        "item_meta": _get_meta("Purchase Receipt Item"),
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
        "can_create_stock_entry": doc.docstatus == 1
        and (doc.status or "").lower() in {"to bill", "to receive and bill", "completed"},
        "can_create_purchase_invoice": doc.docstatus == 1
        and (doc.status or "").lower() in {"to bill", "to receive and bill", "completed"},
    }


@frappe.whitelist()
def purchase_receipt_save(payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can save Purchase Receipts.", frappe.PermissionError)

    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    name = data.get("name")
    po_name = data.get("po_name") or data.get("purchase_order")

    if name:
        _assert_pr_owner(name, user, "write")
        doc = frappe.get_doc("Purchase Receipt", name)
        if doc.docstatus != 0:
            frappe.throw("Only Draft Purchase Receipts can be edited.")
    else:
        if po_name:
            po_status = frappe.get_value("Purchase Order", po_name, "status")
            allowed_status = {"Purchase Requisition", "To Receive and Bill"}
            if po_status and str(po_status) not in allowed_status:
                frappe.throw("Purchase Receipt can be created only from Purchase Orders in status 'Purchase Requisition' or 'To Receive and Bill'.")
            
            _prev_flag = getattr(frappe.local, "flags", None) and frappe.local.flags.get("ignore_permissions")
            frappe.local.flags.ignore_permissions = True
            try:
                mapped = pr_from_po(po_name)
            finally:
                frappe.local.flags.ignore_permissions = _prev_flag
            
            doc = frappe.new_doc("Purchase Receipt")
            doc.update(mapped.as_dict())
            doc.name = None
        else:
            doc = frappe.new_doc("Purchase Receipt")
        
        doc.owner = user

    # 1. Ensure company is set first
    company = (
        data.get("company") 
        or doc.company 
        or frappe.defaults.get_user_default("Company") 
        or frappe.defaults.get_global_default("company")
    )
    if not company:
        frappe.throw("Company is required to create a Purchase Receipt.")
    doc.company = company

    # 2. Map fields including the Header Cost Center
    for key, value in data.items():
        if key in {"items", "name", "po_name", "purchase_order"}:
            continue
        try:
            doc.set(key, value)
        except Exception:
            continue

    # Warehouse fallback
    company_warehouses = [
        w.name for w in frappe.get_all("Warehouse", fields=["name"], filters={"company": company}, limit=1, ignore_permissions=True)
    ]
    default_wh = company_warehouses[0] if company_warehouses else None

    # 3. RE-BUILD ITEMS (WITH EXPLICIT COST CENTER FIX)
    doc.items = []
    header_cc = data.get("cost_center") or doc.cost_center

    for row in data.get("items") or []:
        # Warehouse alignment
        if row.get("warehouse"):
            wh_co = frappe.get_value("Warehouse", row.get("warehouse"), "company")
            if wh_co and wh_co != company:
                row["warehouse"] = default_wh
        
        # --- CRITICAL FIX START ---
        # If the front-end didn't send a cost center inside the item row,
        # FORCE the item to use the header cost center.
        # This prevents the backend system from defaulting to "Main - MoH"
        if not row.get("cost_center"):
            row["cost_center"] = header_cc
        # --- CRITICAL FIX END ---
                    
        doc.append("items", row)

    # 4. Save the document
    if name:
        doc.save(ignore_permissions=True)
    else:
        doc.insert(ignore_permissions=True)

    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pr(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
        "can_create_stock_entry": doc.docstatus == 1
        and (doc.status or "").lower() in {"to bill", "to receive and bill", "completed"},
        "can_create_purchase_invoice": doc.docstatus == 1 and (doc.status or "").lower() in {"completed"},
    }

@frappe.whitelist()
def purchase_receipt_submit(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can submit Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user, "write")
    doc = frappe.get_doc("Purchase Receipt", name)
    if doc.docstatus != 0:
        frappe.throw("Only Draft Purchase Receipts can be submitted.")
    doc.submit()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pr(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
        "can_create_stock_entry": doc.docstatus == 1
        and (doc.status or "").lower() in {"to bill", "to receive and bill", "completed"},
        "can_create_purchase_invoice": doc.docstatus == 1 and (doc.status or "").lower() in {"completed"},
    }


@frappe.whitelist()
def purchase_receipt_cancel(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can cancel Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user, "write")
    doc = frappe.get_doc("Purchase Receipt", name)
    if doc.docstatus != 1:
        frappe.throw("Only Submitted Purchase Receipts can be cancelled.")
    doc.cancel()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pr(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
        "can_create_stock_entry": doc.docstatus == 1
        and (doc.status or "").lower() in {"to bill", "to receive and bill", "completed"},
        "can_create_purchase_invoice": doc.docstatus == 1 and (doc.status or "").lower() in {"completed"},
    }


@frappe.whitelist()
def purchase_receipt_transitions(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user)
    doc = frappe.get_doc("Purchase Receipt", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    return {"ok": True, "transitions": transitions or [], "workflow_warning": wf_warning}


@frappe.whitelist()
def purchase_receipt_action(name: str, action: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can perform actions on Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user, "write")
    doc = frappe.get_doc("Purchase Receipt", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow. Allowed: {', '.join(allowed) if allowed else 'None'}", frappe.PermissionError)
    apply_workflow(doc, action)
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pr(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
        "can_create_stock_entry": doc.docstatus == 1
        and (doc.status or "").lower() in {"to bill", "to receive and bill", "completed"},
        "can_create_purchase_invoice": doc.docstatus == 1 and (doc.status or "").lower() in {"completed"},
    }


@frappe.whitelist()
def purchase_receipt_from_po(po_name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Purchase Receipts from Purchase Orders.", frappe.PermissionError)
    if not frappe.db.exists("Purchase Order", po_name):
        frappe.throw("Purchase Order not found.")
    po_status = frappe.get_value("Purchase Order", po_name, "status")
    allowed_status = {"Purchase Requisition", "To Receive and Bill"}
    if po_status and str(po_status) not in allowed_status:
        frappe.throw("Purchase Receipt can be created only from Purchase Orders in status 'Purchase Requisition' or 'To Receive and Bill'.")
    # Map using the backend system helper but bypass permission check because this endpoint already enforces dealer role
    from frappe.model.mapper import get_mapped_doc
    from erpnext.buying.doctype.purchase_order.purchase_order import set_missing_values as po_set_missing_values

    has_unit_price_items = frappe.db.get_value("Purchase Order", po_name, "has_unit_price_items")

    def _is_unit_price_row(source):
        return has_unit_price_items and source.qty == 0

    def _update_item(obj, target, source_parent):
        target.qty = flt(obj.qty) if _is_unit_price_row(obj) else flt(obj.qty) - flt(obj.received_qty)
        target.stock_qty = (flt(obj.qty) - flt(obj.received_qty)) * flt(obj.conversion_factor)
        target.amount = (flt(obj.qty) - flt(obj.received_qty)) * flt(obj.rate)
        target.base_amount = (
            (flt(obj.qty) - flt(obj.received_qty)) * flt(obj.rate) * flt(source_parent.conversion_rate)
        )

    def _select_item(d):
        filtered_items = frappe.flags.selected_children or []
        child_filter = d.name in filtered_items if filtered_items else True
        return child_filter

    pr_doc = get_mapped_doc(
        "Purchase Order",
        po_name,
        {
            "Purchase Order": {
                "doctype": "Purchase Receipt",
                "field_map": {"supplier_warehouse": "supplier_warehouse"},
                "validation": {"docstatus": ["=", 1]},
            },
            "Purchase Order Item": {
                "doctype": "Purchase Receipt Item",
                "field_map": {
                    "name": "purchase_order_item",
                    "parent": "purchase_order",
                    "bom": "bom",
                    "material_request": "material_request",
                    "material_request_item": "material_request_item",
                    "sales_order": "sales_order",
                    "sales_order_item": "sales_order_item",
                    "wip_composite_asset": "wip_composite_asset",
                },
                "postprocess": _update_item,
                "condition": lambda doc: (
                    True if _is_unit_price_row(doc) else abs(doc.received_qty) < abs(doc.qty)
                )
                and doc.delivered_by_supplier != 1
                and _select_item(doc),
            },
            "Purchase Taxes and Charges": {"doctype": "Purchase Taxes and Charges", "reset_value": True},
        },
        None,
        po_set_missing_values,
        ignore_permissions=True,
    )
    pr_doc.owner = user
    pr_doc.po_status = po_status
    pr_doc.purchase_order = getattr(pr_doc, "purchase_order", None) or po_name
    payload = pr_doc.as_dict()
    payload.pop("name", None)
    return {"ok": True, "doc": payload, "po_name": po_name}


@frappe.whitelist()
def purchase_receipt_create_stock_entry(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Stock Entries from Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user, "write")
    pr_doc = frappe.get_doc("Purchase Receipt", name)
    if pr_doc.docstatus != 1 or (pr_doc.status or "").lower() not in {"to bill", "to receive and bill", "completed"}:
        frappe.throw("Stock Entry can be created only after Purchase Receipt is submitted and in To Bill or Completed state.")

    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Receipt"
    se.company = pr_doc.company
    se.posting_date = pr_doc.posting_date
    se.posting_time = pr_doc.posting_time
    se_meta = frappe.get_meta("Stock Entry")
    pr_link = pr_doc.name
    po_link = None
    # derive PO from PR items (first available)
    for row in pr_doc.items:
        if getattr(row, "purchase_order", None):
            po_link = row.purchase_order
            break
    if se_meta.has_field("purchase_receipt"):
        se.purchase_receipt = pr_link
    if po_link and se_meta.has_field("purchase_order"):
        se.purchase_order = po_link
    for row in pr_doc.items:
        se.append(
            "items",
            {
                "item_code": row.item_code,
                "qty": row.received_qty or row.qty,
                "uom": row.uom,
                "conversion_factor": getattr(row, "conversion_factor", 1) or 1,
                "t_warehouse": row.warehouse,
                "basic_rate": getattr(row, "rate", None),
            },
        )

    se.insert(ignore_permissions=True)
    return {"ok": True, "name": se.name}


@frappe.whitelist()
def purchase_receipt_create_purchase_invoice(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Purchase Invoices from Purchase Receipts.", frappe.PermissionError)
    _assert_pr_owner(name, user, "write")
    pr_doc = frappe.get_doc("Purchase Receipt", name)
    if pr_doc.docstatus != 1 or (pr_doc.status or "").lower() not in {"to bill", "to receive and bill", "completed"}:
        frappe.throw("Purchase Invoice can be created only after Purchase Receipt is Submitted and in a billable state.")

    # the backend system keeps Purchase Receipt under stock; use canonical path
    from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

    pi = make_purchase_invoice(name)
    pi.owner = user
    pi.insert(ignore_permissions=True)
    return {"ok": True, "name": pi.name}


# --- Stock Entry (slice 2) ---


def _hydrate_se(doc):
    return {
        "name": doc.name,
        "doctype": doc.doctype,
        "owner": doc.owner,
        "status": getattr(doc, "status", None) or {0: "Draft", 1: "Submitted", 2: "Cancelled"}.get(doc.docstatus, None),
        "workflow_state": getattr(doc, "workflow_state", None),
        "docstatus": doc.docstatus,
        "purpose": getattr(doc, "purpose", None),
        "stock_entry_type": getattr(doc, "stock_entry_type", None),
        "company": doc.company,
        "posting_date": getattr(doc, "posting_date", None),
        "posting_time": getattr(doc, "posting_time", None),
        "from_warehouse": getattr(doc, "from_warehouse", None),
        "to_warehouse": getattr(doc, "to_warehouse", None),
        "items": [
            {
                "name": row.name,
                "item_code": row.item_code,
                "item_name": row.item_name,
                "description": row.description,
                "s_warehouse": getattr(row, "s_warehouse", None),
                "t_warehouse": getattr(row, "t_warehouse", None),
                "qty": float(row.qty or 0),
                "transfer_qty": float(getattr(row, "transfer_qty", 0) or 0),
                "uom": row.uom,
                "conversion_factor": float(getattr(row, "conversion_factor", 0) or 0),
                "basic_rate": float(getattr(row, "basic_rate", 0) or 0),
                "basic_amount": float(getattr(row, "basic_amount", 0) or 0),
            }
            for row in doc.items
        ],
    }


@frappe.whitelist()
def stock_entry_meta():
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Stock Entries.", frappe.PermissionError)
    return {
        "ok": True,
        "meta": _get_meta("Stock Entry"),
        "item_meta": _get_meta("Stock Entry Detail"),
    }


@frappe.whitelist()
def stock_entry_list(page: int = 1, page_size: int = 20, search: str | None = None, status: str | None = None, from_date: str | None = None, to_date: str | None = None, debug: int | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Stock Entries.", frappe.PermissionError)
    start = max(0, (int(page) - 1) * int(page_size))
    filters = {"owner": user}
    status_map = {"draft": 0, "submitted": 1, "cancelled": 2}
    if status and status.lower() != "all":
        mapped = status_map.get(status.lower())
        if mapped is not None:
            filters["docstatus"] = mapped
    if from_date:
        filters["posting_date"] = [">=", from_date]
    if to_date:
        if "posting_date" in filters and isinstance(filters["posting_date"], list) and filters["posting_date"][0] == ">=":
            filters["posting_date"] = ["between", [filters["posting_date"][1], to_date]]
        else:
            filters["posting_date"] = ["<=", to_date]
    se_meta = frappe.get_meta("Stock Entry")
    fields = ["name", "docstatus", "posting_date", "purpose", "company"]
    if se_meta.has_field("purchase_receipt"):
        fields.append("purchase_receipt")
    if se_meta.has_field("purchase_order"):
        fields.append("purchase_order")
    common_kwargs = dict(filters=filters, fields=fields, start=start, page_length=page_size, ignore_permissions=True, order_by="modified desc")
    if search:
        common_kwargs["or_filters"] = [["name", "like", f"%{search}%"], ["purpose", "like", f"%{search}%"]]
    data = frappe.get_list("Stock Entry", **common_kwargs)
    po_map: dict[str, str | None] = {}
    pr_map: dict[str, str | None] = {}
    se_names = [d.name for d in data if d.get("name")]

    # start with header links when present
    for row in data:
        po_map[row.name] = row.get("purchase_order")
        pr_map[row.name] = row.get("purchase_receipt")

    # item-level links (if columns exist)
    try:
        sed_meta = frappe.get_meta("Stock Entry Detail")
        child_fields = ["parent"]
        if sed_meta.has_field("purchase_order"):
            child_fields.append("purchase_order")
        if sed_meta.has_field("purchase_receipt"):
            child_fields.append("purchase_receipt")
        if len(child_fields) > 1 and se_names:
            child_rows = frappe.get_all(
                "Stock Entry Detail",
                filters={"parent": ["in", se_names]},
                fields=child_fields,
                limit_page_length=5000,
                ignore_permissions=True,
            )
            for c in child_rows:
                parent = c.get("parent")
                if not parent:
                    continue
                if "purchase_order" in c and c.get("purchase_order") and not po_map.get(parent):
                    po_map[parent] = c.get("purchase_order")
                if "purchase_receipt" in c and c.get("purchase_receipt") and not pr_map.get(parent):
                    pr_map[parent] = c.get("purchase_receipt")
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Stock Entry linkage resolution failed (child)")

    # map PR -> PO using Purchase Receipt Item (standard linkage)
    pr_names = [p for p in pr_map.values() if p]
    pr_po_map: dict[str, str | None] = {}
    if pr_names:
        try:
            pri_rows = frappe.get_all(
                "Purchase Receipt Item",
                filters={"parent": ["in", pr_names]},
                fields=["parent", "purchase_order"],
                ignore_permissions=True,
                limit_page_length=5000,
            )
            for pri in pri_rows:
                if pri.get("parent") and pri.get("purchase_order") and pri["parent"] not in pr_po_map:
                    pr_po_map[pri["parent"]] = pri.get("purchase_order")
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Stock Entry linkage resolution failed (PR->PO)")

    # apply with permission checks
    for row in data:
        pr = pr_map.get(row.get("name"))
        po = po_map.get(row.get("name"))
        if pr and pr_po_map.get(pr) and not po:
            po = pr_po_map.get(pr)
        if pr:
            try:
                if not frappe.has_permission("Purchase Receipt", ptype="read", doc=pr, user=user):
                    pr = None
            except Exception:
                frappe.log_error(frappe.get_traceback(), "Stock Entry PR permission check failed")
                pr = None
        if po:
            try:
                if not frappe.has_permission("Purchase Order", ptype="read", doc=po, user=user):
                    po = None
            except Exception:
                frappe.log_error(frappe.get_traceback(), "Stock Entry PO permission check failed")
                po = None
        row["purchase_receipt"] = pr
        row["purchase_order"] = po
    # map docstatus to human-readable status for UI parity
    status_labels = {0: "Draft", 1: "Submitted", 2: "Cancelled"}
    for row in data:
        row["status"] = status_labels.get(row.get("docstatus"), "Unknown")
    # status distribution (by docstatus)
    status_counts_raw = frappe.get_all(
        "Stock Entry",
        filters=filters,
        fields=["docstatus", "count(*) as total"],
        group_by="docstatus",
        order_by="total desc",
        ignore_permissions=True,
    )
    status_counts = [
        {"status": status_labels.get(int(c.get("docstatus") or 0), "Unknown"), "total": int(c.get("total") or 0)}
        for c in status_counts_raw
    ]
    monthly = frappe.db.sql(
        """
        select date_format(posting_date, '%%Y-%%m') as ym,
               date_format(posting_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabStock Entry`
        where owner=%s
        group by ym
        order by ym desc
        limit 6
        """,
        user,
        as_dict=True,
    )
    totals = {
        "total": sum((c.get("total") or 0) for c in status_counts),
        "draft": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() == "draft"),
        "submitted": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() == "submitted"),
        "cancelled": sum((c.get("total") or 0) for c in status_counts if (c.get("status") or "").lower() == "cancelled"),
    }
    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)
    diag = None
    if debug:
        diag = {
            "se_has_pr": se_meta.has_field("purchase_receipt"),
            "se_has_po": se_meta.has_field("purchase_order"),
            "sed_has_pr": frappe.get_meta("Stock Entry Detail").has_field("purchase_receipt"),
            "sed_has_po": frappe.get_meta("Stock Entry Detail").has_field("purchase_order"),
            "pr_count": sum(1 for v in pr_map.values() if v),
            "po_count": sum(1 for v in po_map.values() if v),
            "header_sample": [
                {
                    "name": row.get("name"),
                    "purchase_receipt": pr_map.get(row.get("name")),
                    "purchase_order": po_map.get(row.get("name")),
                }
                for row in data[:5]
            ],
        }
    return {
        "ok": True,
        "data": data,
        "total": totals.get("total", 0),
        "page": page,
        "page_size": page_size,
        "status_counts": [{"status": c.get("status") or "Unknown", "total": int(c.get("total") or 0)} for c in status_counts],
        "monthly": [
            {
                "month": m.get("ym"),
                "month_label": m.get("month_label") or m.get("ym"),
                "total": int(m.get("total") or 0),
            }
            for m in monthly
        ],
        "totals": totals,
        "max_status": max_status,
        "max_monthly": max_monthly,
        **({"debug": diag} if diag else {}),
    }


@frappe.whitelist()
def stock_entry_detail(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Stock Entries.", frappe.PermissionError)
    _assert_se_owner(name, user)
    doc = frappe.get_doc("Stock Entry", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_se(doc),
        "editable": doc.docstatus == 0,
        "meta": _get_meta("Stock Entry"),
        "item_meta": _get_meta("Stock Entry Detail"),
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def stock_entry_save(payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can save Stock Entries.", frappe.PermissionError)
    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    name = data.get("name")
    if name:
        _assert_se_owner(name, user)
        doc = frappe.get_doc("Stock Entry", name)
        if doc.docstatus != 0:
            frappe.throw("Only Draft Stock Entries can be edited.")
    else:
        doc = frappe.new_doc("Stock Entry")
        doc.owner = user

    for key, value in data.items():
        if key in {"items", "name"}:
            continue
        try:
            doc.set(key, value)
        except Exception:
            continue

    doc.items = []
    for row in data.get("items") or []:
        doc.append("items", row)

    if name:
        doc.save(ignore_permissions=True)
    else:
        doc.insert(ignore_permissions=True)

    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_se(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def stock_entry_submit(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can submit Stock Entries.", frappe.PermissionError)
    _assert_se_owner(name, user)
    doc = frappe.get_doc("Stock Entry", name)
    if doc.docstatus != 0:
        frappe.throw("Only Draft Stock Entries can be submitted.")
    doc.submit()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_se(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def stock_entry_cancel(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can cancel Stock Entries.", frappe.PermissionError)
    _assert_se_owner(name, user)
    doc = frappe.get_doc("Stock Entry", name)
    if doc.docstatus != 1:
        frappe.throw("Only Submitted Stock Entries can be cancelled.")
    doc.cancel()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_se(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def stock_entry_transitions(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Stock Entries.", frappe.PermissionError)
    _assert_se_owner(name, user)
    doc = frappe.get_doc("Stock Entry", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    return {"ok": True, "transitions": transitions or [], "workflow_warning": wf_warning}


@frappe.whitelist()
def stock_entry_action(name: str, action: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can perform actions on Stock Entries.", frappe.PermissionError)
    _assert_se_owner(name, user)
    doc = frappe.get_doc("Stock Entry", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow. Allowed: {', '.join(allowed) if allowed else 'None'}", frappe.PermissionError)
    apply_workflow(doc, action)
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_se(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def create_material_request(payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Purchase Requisitions.", frappe.PermissionError)

    # Accept both explicit payload arg and direct JSON body fields
    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    raw_items = data.get("items") or []
    if not raw_items:
        frappe.throw("At least one item is required.")

    # safe defaults
    companies = [c.name for c in frappe.get_all("Company", fields=["name"], limit=1, ignore_permissions=True)]
    warehouses = [w.name for w in frappe.get_all("Warehouse", fields=["name"], limit=1, ignore_permissions=True)]
    uoms = [u.name for u in frappe.get_all("UOM", fields=["name"], limit=1, ignore_permissions=True)]
    price_lists = [p.name for p in frappe.get_all("Price List", filters={"buying": 1}, fields=["name"], limit=1, ignore_permissions=True)]

    company = (
        data.get("company")
        or frappe.defaults.get_user_default("Company")
        or frappe.defaults.get_global_default("company")
        or (companies[0] if companies else None)
    )
    if not company:
        frappe.throw("Company is required to create a Material Request.")

    header_schedule = data.get("schedule_date") or frappe.utils.nowdate()
    mr_type = data.get("material_request_type") or "Purchase"
    naming_series = data.get("naming_series") or "MAT-MR-.YYYY.-"
    provided_price_list = data.get("price_list")
    if provided_price_list and not frappe.db.exists("Price List", provided_price_list):
        provided_price_list = None
    price_list = provided_price_list or (price_lists[0] if price_lists else None) or "Standard Buying"
    transaction_date = data.get("transaction_date") or frappe.utils.nowdate()

    # Warehouses aligned to selected company
    company_whs = [w.name for w in frappe.get_all("Warehouse", filters={"company": company}, fields=["name"], limit=100, ignore_permissions=True)]
    default_company_wh = company_whs[0] if company_whs else None

    items = []
    for row in raw_items:
        item_code = (row.get("item_code") or "").strip()
        if not item_code:
            frappe.throw("Item Code is required for all rows.")
        if not frappe.db.exists("Item", item_code):
            frappe.throw(f"Item Code {item_code} does not exist.")
        try:
            qty = float(row.get("qty") or 0)
        except Exception:
            qty = 0
        if qty <= 0:
            frappe.throw(f"Quantity for {item_code} must be greater than zero.")
        item_uom = row.get("uom") or frappe.get_value("Item", item_code, "stock_uom") or (uoms[0] if uoms else None)
        if not item_uom:
            frappe.throw(f"UOM is required for item {item_code}.")
        wh = row.get("warehouse") or default_company_wh
        if wh:
            wh_company = frappe.get_value("Warehouse", wh, "company")
            if wh_company and wh_company != company:
                # try to realign to a warehouse under the selected company
                wh = default_company_wh
        if not wh:
            frappe.throw(f"Warehouse is required for item {item_code}. Please select a warehouse under company {company}.")
        items.append(
            {
                "item_code": item_code,
                "qty": qty,
                "warehouse": wh,
                "description": row.get("description"),
                "schedule_date": row.get("schedule_date") or header_schedule,
                "uom": item_uom,
            }
        )

    if not items:
        frappe.throw("Add at least one item with Item Code and quantity.")

    doc = frappe.get_doc(
        {
            "doctype": "Material Request",
            "naming_series": naming_series,
            "material_request_type": mr_type,
            "title": data.get("title") or "Purchase Requisition",
            "schedule_date": header_schedule,
            "transaction_date": transaction_date,
            "company": company,
            "buying_price_list": price_list if price_list and frappe.db.exists("Price List", price_list) else None,
        }
    )

    for row in items:
        doc.append("items", row)

    doc.insert(ignore_permissions=True)
    return {"ok": True, "name": doc.name}


@frappe.whitelist()
def purchase_receipt_options():
    """Dropdown options for Purchase Receipt create/edit."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Receipt options.", frappe.PermissionError)

    company_filter = frappe.form_dict.get("company") or frappe.defaults.get_user_default("Company") or frappe.defaults.get_global_default("company")

    companies = [c.name for c in frappe.get_all("Company", fields=["name"], limit=50, ignore_permissions=True)]
    suppliers = [s.name for s in frappe.get_all("Supplier", fields=["name"], limit=100, ignore_permissions=True)]
    warehouse_filters = {"company": company_filter} if company_filter else {"name": ["is", "set to null"]}  # empty if no company
    warehouses = [w.name for w in frappe.get_all("Warehouse", fields=["name"], filters=warehouse_filters, limit=200, ignore_permissions=True)] if company_filter else []
    tax_categories = [t.name for t in frappe.get_all("Tax Category", fields=["name"], limit=50, ignore_permissions=True)]
    tax_templates = [
        t.name
        for t in frappe.get_all(
            "Purchase Taxes and Charges Template", fields=["name"], limit=100, ignore_permissions=True
        )
    ]
    price_lists = [
        p.name for p in frappe.get_all("Price List", filters={"buying": 1}, fields=["name"], limit=50, ignore_permissions=True)
    ]
    cc_filters = {"is_group": 0}
    if company_filter:
        cc_filters["company"] = company_filter
    cost_centers = (
        [c.name for c in frappe.get_all("Cost Center", fields=["name"], filters=cc_filters, limit=200, ignore_permissions=True)]
        if company_filter
        else []
    )
    projects = [p.name for p in frappe.get_all("Project", fields=["name"], limit=100, ignore_permissions=True)]
    accounts = [a.name for a in frappe.get_all("Account", fields=["name"], filters={"is_group": 0}, limit=200, ignore_permissions=True)]

    return {
        "companies": companies,
        "suppliers": suppliers,
        "warehouses": warehouses,
        "tax_categories": tax_categories,
        "tax_templates": tax_templates,
        "price_lists": price_lists,
        "cost_centers": cost_centers,
        "projects": projects,
        "accounts": accounts,
    }


@frappe.whitelist()
def material_request_options():
    """Options for dealer MR form."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Requisitions.", frappe.PermissionError)

    # Respect user-specific company permissions; do not bypass ERP permission model
    companies = [
        c.name
        for c in frappe.get_all("Company", fields=["name"], limit=200)
        if frappe.permissions.has_permission("Company", user=user, doc=c.name)
    ]

    warehouses = []
    if companies:
        warehouses = [
            w.name
            for w in frappe.get_all(
                "Warehouse",
                fields=["name", "company"],
                filters={"company": ["in", companies]},
                limit=200,
            )
            if frappe.permissions.has_permission("Warehouse", user=user, doc=w.name)
        ]

    item_rows = frappe.get_all("Item", fields=["name", "stock_uom"], limit=200, ignore_permissions=True)
    items = [i.name for i in item_rows]
    item_defaults = {i.name: i.stock_uom for i in item_rows if i.get("stock_uom")}
    uoms = [u.name for u in frappe.get_all("UOM", fields=["name"], limit=50, ignore_permissions=True)]
    price_lists = [p.name for p in frappe.get_all("Price List", filters={"buying": 1}, fields=["name"], limit=20, ignore_permissions=True)]
    # Pull allowed material request types from DocField to avoid hardcoding
    mr_meta = frappe.get_meta("Material Request")
    purpose_field = mr_meta.get_field("material_request_type")
    purposes = []
    if purpose_field and getattr(purpose_field, "options", None):
        purposes = [p.strip() for p in str(purpose_field.options).split("\n") if p and p.strip()]

    return {
        "companies": companies,
        "warehouses": warehouses,
        "items": items,
        "item_defaults": item_defaults,
        "uoms": uoms,
        "price_lists": price_lists,
        "purposes": purposes,
    }


@frappe.whitelist()
def procurement_journey(doctype: str, name: str):
    """Return procurement chain for a given document."""
    user = _require_user()

    def status_entry(label, dt, doc):
        return _stage_entry(label, dt, doc, user)

    # Resolve current context
    doc = frappe.get_doc(doctype, name)
    if doc.owner != user and not frappe.has_permission(doctype, "read", doc=doc, user=user):
        frappe.throw("Not permitted", frappe.PermissionError)

    mr_doc = None
    po_doc = None
    pr_doc = None
    pi_doc = None
    pe_doc = None

    # Locate based on current doctype
    if doctype == "Material Request":
        mr_doc = {"name": doc.name, "docstatus": doc.docstatus, "status": getattr(doc, "status", None), "workflow_state": getattr(doc, "workflow_state", None)}
    if doctype == "Purchase Order":
        po_doc = {"name": doc.name, "docstatus": doc.docstatus, "status": getattr(doc, "status", None), "workflow_state": getattr(doc, "workflow_state", None)}
    if doctype == "Purchase Receipt":
        pr_doc = {"name": doc.name, "docstatus": doc.docstatus, "status": getattr(doc, "status", None), "workflow_state": getattr(doc, "workflow_state", None)}
    if doctype == "Purchase Invoice":
        pi_doc = {"name": doc.name, "docstatus": doc.docstatus, "status": getattr(doc, "status", None), "workflow_state": getattr(doc, "workflow_state", None)}
    if doctype == "Payment Entry":
        pe_doc = {"name": doc.name, "docstatus": doc.docstatus, "status": getattr(doc, "status", None), "workflow_state": getattr(doc, "workflow_state", None)}

    # Downstream from MR -> PO
    if not po_doc and mr_doc:
        if getattr(doc, "purchase_order", None):
            po_doc = _first_doc("Purchase Order", {"name": doc.purchase_order})
        if not po_doc:
            linked_po = frappe.get_all(
                "Purchase Order Item",
                filters={"material_request": mr_doc["name"]},
                fields=["parent"],
                limit=1,
                ignore_permissions=True,
            )
            if linked_po and linked_po[0].get("parent"):
                po_doc = _first_doc("Purchase Order", {"name": linked_po[0].get("parent")})

    # Upstream lookups
    if not po_doc and pr_doc:
        if getattr(doc, "purchase_order", None):
            po_doc = _first_doc("Purchase Order", {"name": doc.purchase_order})
        else:
            linked = frappe.get_all(
                "Purchase Receipt Item",
                filters={"parent": pr_doc["name"]},
                fields=["purchase_order"],
                limit=1,
                ignore_permissions=True,
            )
            if linked and linked[0].get("purchase_order"):
                po_doc = _first_doc("Purchase Order", {"name": linked[0].get("purchase_order")})

    if not pr_doc and po_doc:
        pr_doc = _first_doc("Purchase Receipt", {"purchase_order": po_doc.get("name")}) or _first_doc(
            "Purchase Receipt Item", {"purchase_order": po_doc.get("name")}
        )

    if not mr_doc and po_doc:
        linked_mr = frappe.get_all(
            "Purchase Order Item",
            filters={"parent": po_doc.get("name")},
            fields=["material_request"],
            limit=1,
            ignore_permissions=True,
        )
        if linked_mr and linked_mr[0].get("material_request"):
            mr_doc = _first_doc("Material Request", {"name": linked_mr[0].get("material_request")})

    if not pi_doc and pr_doc:
        pi_doc = _first_doc("Purchase Invoice Item", {"purchase_receipt": pr_doc.get("name")}) or _first_doc(
            "Purchase Invoice", {"purchase_receipt": pr_doc.get("name")}
        )
    if not pi_doc and po_doc:
        pi_doc = _first_doc("Purchase Invoice Item", {"purchase_order": po_doc.get("name")}) or _first_doc(
            "Purchase Invoice", {"purchase_order": po_doc.get("name")}
        )

    if not pe_doc and pi_doc:
        pe_doc = _first_doc("Payment Entry Reference", {"reference_name": pi_doc.get("name")}) or _first_doc(
            "Payment Entry", {"reference_name": pi_doc.get("name")}
        )

    stages = [
        status_entry("Material Request", "Material Request", mr_doc),
        status_entry("Purchase Order", "Purchase Order", po_doc),
        status_entry("Purchase Receipt", "Purchase Receipt", pr_doc),
        status_entry("Purchase Invoice", "Purchase Invoice", pi_doc),
        status_entry("Payment", "Payment Entry", pe_doc),
    ]

    # mark current stage
    current_dt = doctype
    for st in stages:
        st["current"] = st["doctype"] == current_dt

    return {"ok": True, "stages": stages}


def _assert_dealer_owner(mr_name: str, user: str):
    owner = frappe.db.get_value("Material Request", mr_name, "owner")
    if owner and owner != user:
        frappe.throw("You can only access your own Purchase Requisitions.", frappe.PermissionError)


def _assert_po_owner(po_name: str, user: str):
    owner = frappe.db.get_value("Purchase Order", po_name, "owner")
    if owner and owner != user:
        frappe.throw("You can only access your own Purchase Orders.", frappe.PermissionError)


def _assert_pr_owner(pr_name: str, user: str, ptype: str = "read"):
    pr_doc = frappe.get_doc("Purchase Receipt", pr_name)
    if not frappe.permissions.has_permission(pr_doc, ptype=ptype, user=user):
        frappe.throw("You do not have permission to access this Purchase Receipt.", frappe.PermissionError)


def _assert_se_owner(se_name: str, user: str):
    owner = frappe.db.get_value("Stock Entry", se_name, "owner")
    if owner and owner != user:
        frappe.throw("You can only access your own Stock Entries.", frappe.PermissionError)


def _assert_pi_owner(pi_name: str, user: str):
    roles = _user_roles(user)
    if _outstanding_allowed(roles):
        return
    try:
        if frappe.has_permission("Purchase Invoice", "read", doc=pi_name, user=user):
            return
    except Exception:
        pass
    owner = frappe.db.get_value("Purchase Invoice", pi_name, "owner")
    if owner and owner == user:
        return
    frappe.throw("You can only access your own Purchase Invoices.", frappe.PermissionError)


def _assert_si_owner(si_name: str, user: str):
    """Ensure dealer only accesses their own Sales Invoice unless explicit permission exists."""
    try:
        if frappe.has_permission("Sales Invoice", "read", doc=si_name, user=user):
            return
    except Exception:
        pass
    owner = frappe.db.get_value("Sales Invoice", si_name, "owner")
    if owner and owner == user:
        return
    frappe.throw("You can only access your own Sales Invoices.", frappe.PermissionError)


def _assert_pe_owner(pe_name: str, user: str):
    roles = _user_roles(user)
    if _outstanding_allowed(roles):
        return
    try:
        if frappe.has_permission("Payment Entry", "read", doc=pe_name, user=user):
            return
    except Exception:
        pass
    owner = frappe.db.get_value("Payment Entry", pe_name, "owner")
    if owner and owner == user:
        return
    frappe.throw("You can only access your own Payments.", frappe.PermissionError)


def _get_meta(doctype: str):
    meta = frappe.get_meta(doctype)
    return {
        "name": meta.name,
        "fields": [
            {
                "fieldname": df.fieldname,
                "label": df.label,
                "fieldtype": df.fieldtype,
                "options": df.options,
                "reqd": df.reqd,
                "read_only": df.read_only,
                "hidden": df.hidden,
                "default": df.default,
                "in_list_view": df.in_list_view,
                "in_filter": df.in_filter,
                "depends_on": df.depends_on,
                "mandatory_depends_on": df.mandatory_depends_on,
                "precision": df.precision,
            }
            for df in meta.fields
        ],
    }


def _first_doc(doctype: str, filters: dict):
    meta = frappe.get_meta(doctype)
    fields = ["name", "docstatus", "modified"]
    if meta.has_field("status"):
        fields.append("status")
    if meta.has_field("workflow_state"):
        fields.append("workflow_state")
    rows = frappe.get_all(
        doctype,
        filters=filters,
        fields=fields,
        order_by="modified desc",
        limit=5,
        ignore_permissions=True,
    )
    if not rows:
        return None
    priority = {1: 3, 0: 2, 2: 1}
    best = rows[0]
    best_score = priority.get(int(best.get("docstatus") or 0), 0)
    for r in rows[1:]:
        score = priority.get(int(r.get("docstatus") or 0), 0)
        if score > best_score:
            best = r
            best_score = score
    return best


def _stage_entry(label: str, doctype: str, doc: dict | None, user: str):
    exists = bool(doc)
    name = doc.get("name") if doc else None
    can_read = False
    if name:
        try:
            can_read = bool(frappe.has_permission(doctype, "read", doc=name, user=user))
        except Exception:
            try:
                # fallback without doc arg
                can_read = bool(frappe.has_permission(doctype, "read"))
            except Exception:
                can_read = False
    return {
        "label": label,
        "doctype": doctype,
        "name": name,
        "exists": exists,
        "status": doc.get("status") if doc else None,
        "docstatus": int(doc.get("docstatus") or 0) if doc else None,
        "workflow_state": doc.get("workflow_state") if doc else None,
        "can_read": can_read,
    }


def _hydrate_po_doc(po):
    return {
        "name": po.name,
        "status": po.status,
        "workflow_state": getattr(po, "workflow_state", None),
        "docstatus": po.docstatus,
        "transaction_date": po.transaction_date,
        "schedule_date": getattr(po, "schedule_date", None),
        "company": po.company,
        "supplier": po.supplier,
        "buying_price_list": getattr(po, "buying_price_list", None),
        "grand_total": float(po.grand_total or 0),
        "owner": po.owner,
        "remarks": getattr(po, "remarks", None),
        "tc_name": getattr(po, "tc_name", None),
        "items": [
            {
                "name": row.name,
                "item_code": row.item_code,
                "description": row.description,
                "uom": row.uom,
                "qty": float(row.qty or 0),
                "rate": float(row.rate or 0),
                "amount": float(row.amount or 0),
                "warehouse": getattr(row, "warehouse", None),
                "schedule_date": getattr(row, "schedule_date", None),
            }
            for row in po.items
        ],
        "taxes": [
            {
                "name": tx.name,
                "description": tx.description,
                "rate": float(tx.rate or 0),
                "tax_amount": float(tx.tax_amount or 0),
                "total": float(tx.total or 0),
                "account_head": getattr(tx, "account_head", None),
            }
            for tx in getattr(po, "taxes", [])
        ],
    }

def _hydrate_mr_doc(mr):
    def _resolve_district(doc):
        # Prefer in-memory value, else pull directly from DB across common custom field names.
        candidates = ["district", "district_name", "district_name_cf", "custom_district"]
        for field in candidates:
            if getattr(doc, field, None):
                return getattr(doc, field)
            try:
                if frappe.db.has_column("Material Request", field):
                    val = frappe.db.get_value("Material Request", doc.name, field)
                    if val:
                        return val
            except Exception:
                continue
        return None

    return {
        "name": mr.name,
        "status": mr.status,
        "workflow_state": getattr(mr, "workflow_state", None),
        "docstatus": mr.docstatus,
        "company": mr.company,
        "material_request_type": mr.material_request_type,
        "schedule_date": mr.schedule_date,
        "transaction_date": mr.transaction_date,
        "price_list": getattr(mr, "buying_price_list", None),
        "owner": mr.owner,
        "title": mr.title,
        "district": _resolve_district(mr),
        "purchase_order": getattr(mr, "_linked_po", None),
        "items": [
            {
                "name": row.name,
                "item_code": row.item_code,
                "qty": float(row.qty or 0),
                "warehouse": row.warehouse,
                "uom": row.uom,
                "description": row.description,
                "schedule_date": row.schedule_date,
            }
            for row in mr.items
        ],
    }


def _safe_transitions(doc, user):
    try:
        txns = get_transitions(doc, user)
        if txns:
            return txns, None
    except Exception:
        pass

    # Manual fallback: read active workflow and transitions respecting roles
    wf_row = frappe.get_all(
        "Workflow",
        filters={"document_type": doc.doctype, "is_active": 1},
        fields=["name", "workflow_state_field"],
        order_by="modified desc",
        limit=1,
    )
    if not wf_row:
        return [], None

    wf_name = wf_row[0].name
    state_field = wf_row[0].workflow_state_field or "workflow_state"
    current_state = (
        doc.get(state_field)
        or doc.get("workflow_state")
        or doc.get("status")
        or ("Draft" if doc.docstatus == 0 else "Submitted")
    )
    roles = _user_roles(user)
    rows = frappe.get_all(
        "Workflow Transition",
        filters={"parent": wf_name, "state": current_state},
        fields=["action", "next_state", "allowed", "allow_self_approval", "condition"],
        order_by="idx asc",
    )
    transitions = []
    for row in rows:
        allowed_role = row.get("allowed")
        if allowed_role and allowed_role not in roles:
            continue
        transitions.append(
            {
                "action": row.get("action"),
                "state": current_state,
                "next_state": row.get("next_state"),
                "allow_edit": 1,
            }
        )
    return transitions, None


@frappe.whitelist()
def material_request_detail(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Requisitions.", frappe.PermissionError)
    _assert_dealer_owner(name, user)

    mr = frappe.get_doc("Material Request", name)
    linked_po = frappe.db.get_value(
        "Purchase Order Item",
        {"material_request": name},
        "parent",
        order_by="modified desc",
    )
    mr._linked_po = linked_po
    transitions, wf_warning = _safe_transitions(mr, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    can_create_po = (
        not linked_po
        and mr.docstatus == 1
        and (getattr(mr, "workflow_state", "").lower() == "approved" or (mr.status or "").lower() == "approved")
    )
    return {
        "ok": True,
        "doc": _hydrate_mr_doc(mr),
        "editable": mr.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(mr, "workflow_state", None),
        "can_create_po": can_create_po,
        "purchase_order": linked_po,
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def dm_dashboard(from_date: str | None = None, to_date: str | None = None, dealer: str | None = None, item_group: str | None = None):
    """District-level DM dashboard. Read-only, district-scoped, ERPNext-backed."""
    user = _require_user()
    if "ALIS DM" not in _user_roles(user):
        frappe.throw("Only District Magistrates can access the DM Dashboard.", frappe.PermissionError)

    district = _active_district(user)
    today = getdate()
    start = getdate(from_date) if from_date else getdate(add_days(today, -30))
    end = getdate(to_date) if to_date else today

    def _count(doctype: str, filters: dict) -> int:
        try:
            return int(frappe.db.count(doctype, filters))
        except Exception:
            return 0

    def _sum_sql(query: str, params: tuple) -> float:
        try:
            res = frappe.db.sql(query, params)
            if res and res[0] and res[0][0] is not None:
                return float(res[0][0] or 0)
        except Exception:
            pass
        return 0.0

    # Dealer counts
    dealer_doctype = next((d for d in ["ALIS Dealer", "Dealer", "Arms Dealer"] if _doctype_exists(d)), None)
    dealers_active = dealers_suspended = 0
    if dealer_doctype:
        base = {"disabled": 0} if frappe.db.has_column(dealer_doctype, "disabled") else {}
        filters_active = _maybe_district_filter(base, dealer_doctype, district)
        dealers_active = _count(dealer_doctype, filters_active)
        if frappe.db.has_column(dealer_doctype, "disabled"):
            filters_susp = _maybe_district_filter({"disabled": 1}, dealer_doctype, district)
            dealers_suspended = _count(dealer_doctype, filters_susp)

    # Material Requests scoped to district
    mr_filters = {"docstatus": ["<", 2]}
    if dealer:
        mr_filters["owner"] = dealer
    mr_filters = _maybe_district_filter(mr_filters, "Material Request", district)

    mr_this_month = _count(
        "Material Request",
        {
            **mr_filters,
            "transaction_date": ["between", [getdate(f"{today.year}-{today.month}-01"), end]],
        },
    )
    pending_dm = _count("Material Request", {**mr_filters, "workflow_state": ["in", ["Pending Approval", "Pending DM Approval"]]})
    approved = _count("Material Request", {**mr_filters, "workflow_state": ["in", ["Approved", "Approved by DM"]]})
    rejected = _count("Material Request", {**mr_filters, "workflow_state": ["in", ["Rejected", "Declined"]]})

    # Procurement quantities (Purchase Receipts)
    pr_qty = _sum_sql(
        """
        select sum(coalesce(pri.qty,0))
        from `tabPurchase Receipt Item` pri
        join `tabPurchase Receipt` pr on pr.name = pri.parent
        where pr.docstatus=1
          and pr.posting_date between %s and %s
          {district_clause}
        """.format(district_clause="and pr.district=%s" if district and frappe.db.has_column("Purchase Receipt", "district") else ""),
        (start, end, district) if district and frappe.db.has_column("Purchase Receipt", "district") else (start, end),
    )

    # Stock entry qty (current period movement)
    se_qty = _sum_sql(
        """
        select sum(coalesce(sed.qty,0))
        from `tabStock Entry Detail` sed
        join `tabStock Entry` se on se.name = sed.parent
        where se.docstatus=1
          and se.posting_date between %s and %s
          {district_clause}
        """.format(district_clause="and se.district=%s" if district and frappe.db.has_column("Stock Entry", "district") else ""),
        (start, end, district) if district and frappe.db.has_column("Stock Entry", "district") else (start, end),
    )

    # Payment Entry count as proxy for sales
    pe_count = _count("Payment Entry", _maybe_district_filter({"docstatus": 1, "posting_date": ["between", [start, end]]}, "Payment Entry", district))

    # Approvals aging
    oldest_pending = None
    try:
        oldest_pending = frappe.db.get_all(
            "Material Request",
            filters={**mr_filters, "workflow_state": ["in", ["Pending Approval", "Pending DM Approval"]]},
            fields=["name", "owner", "transaction_date"],
            order_by="transaction_date asc",
            limit_page_length=1,
        )
    except Exception:
        pass
    aging_days = None
    if oldest_pending:
        aging_days = max(0, (getdate() - getdate(oldest_pending[0].transaction_date)).days)

    # Dealer-wise pending counts
    dealer_pending = []
    try:
        dealer_pending = frappe.db.sql(
            """
            select owner as dealer, count(*) as pending
            from `tabMaterial Request`
            where docstatus < 2
              {wf}
              {dist}
            group by owner
            order by pending desc
            limit 10
            """.format(
                wf="and workflow_state in ('Pending Approval','Pending DM Approval')" if True else "",
                dist="and district=%s" if district and frappe.db.has_column("Material Request", "district") else "",
            ),
            (district,) if district and frappe.db.has_column("Material Request", "district") else (),
            as_dict=True,
        )
    except Exception:
        dealer_pending = []

    # Funnel counts
    funnel = {
        "mr": _count("Material Request", mr_filters),
        "po": _count("Purchase Order", _maybe_district_filter({"docstatus": ["<", 2]}, "Purchase Order", district)),
        "pr": _count("Purchase Receipt", _maybe_district_filter({"docstatus": ["<", 2]}, "Purchase Receipt", district)),
        "se": _count("Stock Entry", _maybe_district_filter({"docstatus": ["<", 2]}, "Stock Entry", district)),
        "pi": _count("Purchase Invoice", _maybe_district_filter({"docstatus": ["<", 2]}, "Purchase Invoice", district)),
        "pe": _count("Payment Entry", _maybe_district_filter({"docstatus": ["<", 2]}, "Payment Entry", district)),
    }

    # Alerts
    alerts = []
    if aging_days and aging_days > 7:
        alerts.append({"severity": "high", "text": f"Oldest pending requisition is {aging_days} days old."})
    if pending_dm > 20:
        alerts.append({"severity": "medium", "text": f"{pending_dm} requisitions awaiting DM approval."})

    return {
        "ok": True,
        "district": district,
        "period": {"from": str(start), "to": str(end)},
        "snapshot": {
            "dealers_active": dealers_active,
            "dealers_suspended": dealers_suspended,
            "pr_this_month": mr_this_month,
            "pending_dm": pending_dm,
            "approved": approved,
            "rejected": rejected,
            "procured_qty": pr_qty,
            "stock_movement_qty": se_qty,
            "payments": pe_count,
        },
        "approvals": {
            "pending": pending_dm,
            "approved": approved,
            "rejected": rejected,
            "oldest_pending": oldest_pending[0] if oldest_pending else None,
            "dealer_pending": dealer_pending,
        },
        "funnel": funnel,
        "alerts": alerts,
    }


@frappe.whitelist()
def update_material_request(name: str, payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can update Purchase Requisitions.", frappe.PermissionError)
    _assert_dealer_owner(name, user)

    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    mr = frappe.get_doc("Material Request", name)
    if mr.docstatus != 0:
        frappe.throw("Only Draft Purchase Requisitions can be edited.")

    header_schedule = data.get("schedule_date") or mr.schedule_date or frappe.utils.nowdate()
    if data.get("schedule_date"):
        mr.schedule_date = data.get("schedule_date")

    company_whs = [w.name for w in frappe.get_all("Warehouse", filters={"company": mr.company}, fields=["name"], limit=100, ignore_permissions=True)]
    default_company_wh = company_whs[0] if company_whs else None

    rows = data.get("items") or []
    if not rows:
        frappe.throw("At least one item is required.")

    mr.items = []
    for row in rows:
        item_code = (row.get("item_code") or "").strip()
        if not item_code:
            frappe.throw("Item Code is required for all rows.")
        if not frappe.db.exists("Item", item_code):
            frappe.throw(f"Item Code {item_code} does not exist.")
        try:
            qty = float(row.get("qty") or 0)
        except Exception:
            qty = 0
        if qty <= 0:
            frappe.throw(f"Quantity for {item_code} must be greater than zero.")
        item_uom = row.get("uom") or frappe.get_value("Item", item_code, "stock_uom")
        wh = row.get("warehouse") or default_company_wh
        if wh:
            wh_company = frappe.get_value("Warehouse", wh, "company")
            if wh_company and wh_company != mr.company:
                wh = default_company_wh
        if not wh:
            frappe.throw(f"Warehouse is required for item {item_code}. Please select a warehouse under company {mr.company}.")
        mr.append(
            "items",
            {
                "item_code": item_code,
                "qty": qty,
                "warehouse": wh,
                "description": row.get("description"),
                "schedule_date": row.get("schedule_date") or header_schedule,
                "uom": item_uom,
            },
        )

    mr.save(ignore_permissions=True)
    return {"ok": True, "doc": _hydrate_mr_doc(mr)}


@frappe.whitelist()
def submit_material_request(name: str):
    """Deprecated in favor of material_request_action."""
    return material_request_action(name=name, action="Submit Requisition")


@frappe.whitelist()
def material_request_action(name: str, action: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can perform actions on Purchase Requisitions.", frappe.PermissionError)
    _assert_dealer_owner(name, user)

    mr = frappe.get_doc("Material Request", name)
    transitions, wf_warning = _safe_transitions(mr, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow. Allowed: {', '.join(allowed) if allowed else 'None'}", frappe.PermissionError)

    apply_workflow(mr, action)
    mr.reload()
    transitions, wf_warning = _safe_transitions(mr, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    can_create_po = mr.docstatus == 1 and (getattr(mr, "workflow_state", "").lower() == "approved" or (mr.status or "").lower() == "approved")
    return {
        "ok": True,
        "doc": _hydrate_mr_doc(mr),
        "actions": actions,
        "editable": mr.docstatus == 0,
        "workflow_state": getattr(mr, "workflow_state", None),
        "can_create_po": can_create_po,
        "transitions": transitions,
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def material_request_item_price(
    item_code: str,
    company: str | None = None,
    price_list: str | None = None,
    uom: str | None = None,
    qty: float | int | None = None,
    warehouse: str | None = None,
    transaction_date: str | None = None,
):
    """Fetch buying rate for a Material Request item, mirroring Desk behaviour."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Requisitions.", frappe.PermissionError)

    if not item_code:
        frappe.throw("Item Code is required.")
    if not frappe.db.exists("Item", item_code):
        frappe.throw(f"Item {item_code} does not exist.")

    company = (
        company
        or frappe.defaults.get_user_default("Company")
        or frappe.defaults.get_global_default("company")
    )
    if not company:
        frappe.throw("Company is required to fetch item price.")

    if price_list and not frappe.db.exists("Price List", price_list):
        price_list = None
    if not price_list:
        price_list = (
            frappe.db.get_single_value("Buying Settings", "buying_price_list")
            or frappe.defaults.get_user_default("buying_price_list")
            or frappe.db.get_value("Price List", {"buying": 1}, "name")
        )

    # normalize warehouse (avoid "undefined"/"null" strings from UI)
    warehouse = (
        None
        if warehouse in (None, "", "undefined", "null")
        else warehouse
    )
    if warehouse and not frappe.db.exists("Warehouse", warehouse):
        warehouse = None
    if not warehouse:
        # fallback: first warehouse under company, ignore permissions
        company_wh = frappe.get_all(
            "Warehouse", filters={"company": company}, fields=["name"], limit=1, ignore_permissions=True
        )
        warehouse = company_wh[0].name if company_wh else None

    args = frappe._dict(
        {
            "item_code": item_code,
            "company": company,
            "buying_price_list": price_list,
            "price_list": price_list,
            "doctype": "Material Request",
            "transaction_date": transaction_date or frappe.utils.nowdate(),
            "qty": qty or 1,
            "uom": uom,
            "warehouse": warehouse,
            "conversion_rate": 1.0,
            "plc_conversion_rate": 1.0,
            "material_request_type": "Purchase",
        }
    )

    prev_flag = getattr(frappe.local, "flags", None) and frappe.local.flags.get("ignore_permissions")
    frappe.local.flags.ignore_permissions = True
    try:
        out = get_item_details(args)
    finally:
        frappe.local.flags.ignore_permissions = prev_flag

    rate = flt(out.get("price_list_rate") or out.get("rate") or out.get("last_purchase_rate") or 0)
    if not rate:
        # explicit Item Price fallback
        price_row = frappe.db.get_value(
            "Item Price",
            {
                "item_code": item_code,
                "price_list": price_list,
                "buying": 1,
            },
            ["price_list_rate", "currency"],
            order_by="valid_from desc",
        )
        if price_row:
            rate = flt(price_row[0] or 0)
            out["price_list_currency"] = price_row[1] or out.get("price_list_currency")
    return {
        "ok": True,
        "rate": rate,
        "price_list_rate": flt(out.get("price_list_rate") or 0),
        "currency": out.get("currency") or out.get("price_list_currency") or frappe.get_cached_value("Company", company, "default_currency"),
        "price_list_currency": out.get("price_list_currency") or frappe.get_cached_value("Company", company, "default_currency"),
    }


@frappe.whitelist()
def create_purchase_order_from_mr(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Purchase Orders.", frappe.PermissionError)
    _assert_dealer_owner(name, user)

    mr = frappe.get_doc("Material Request", name)
    prev_flag = getattr(frappe.local, "flags", None) and frappe.local.flags.get("ignore_permissions")
    frappe.local.flags.ignore_permissions = True
    try:
        existing_po = frappe.db.get_value(
            "Purchase Order Item",
            {"material_request": name},
            "parent",
            order_by="modified desc",
        )
    finally:
        frappe.local.flags.ignore_permissions = prev_flag
    if existing_po:
        frappe.throw(f"Purchase Order {existing_po} already exists for this Material Request.")
    if mr.docstatus != 1 or (getattr(mr, "workflow_state", "").lower() != "approved" and (mr.status or "").lower() != "approved"):
        frappe.throw("Purchase Order can only be created from an Approved Material Request.", frappe.PermissionError)

    prev_flag = getattr(frappe.local, "flags", None) and frappe.local.flags.get("ignore_permissions")
    frappe.local.flags.ignore_permissions = True
    try:
        po = make_purchase_order(name)
    finally:
        frappe.local.flags.ignore_permissions = prev_flag

    if not getattr(po, "items", None):
        frappe.throw("No items found to create Purchase Order from this Material Request.")

    # Ensure required dates are populated to satisfy the backend system validation
    default_reqd = mr.schedule_date or mr.transaction_date or frappe.utils.nowdate()
    if not getattr(po, "schedule_date", None):
        po.schedule_date = default_reqd
    for row in po.items:
        if not getattr(row, "schedule_date", None):
            row.schedule_date = getattr(row, "reqd_by", None) or default_reqd

    # Make sure a buying price list is available so ERPNext can fetch item prices.
    if not getattr(po, "buying_price_list", None):
        po.buying_price_list = (
            getattr(mr, "buying_price_list", None)
            or frappe.db.get_value("Supplier", getattr(po, "supplier", None), "default_price_list")
            or frappe.db.get_single_value("Buying Settings", "buying_price_list")
        )

    # Re-run standard hooks to populate rates/totals exactly like Desk.
    po.flags.ignore_permissions = True
    po.set_missing_values()
    po.calculate_taxes_and_totals()

    # Fallbacks for missing pricing (Item Price -> last purchase)
    for row in po.items:
        if not flt(getattr(row, "rate", 0)):
            # Try Item Price on the chosen price list
            ip = frappe.get_all(
                "Item Price",
                filters={
                    "item_code": row.item_code,
                    "price_list": po.buying_price_list,
                    "buying": 1,
                },
                fields=["price_list_rate", "currency"],
                order_by="valid_from desc",
                limit=1,
            )
            if ip:
                row.price_list_rate = flt(ip[0].price_list_rate or 0)
                row.rate = row.price_list_rate
                row.amount = flt(row.qty) * flt(row.rate)
            else:
                last = get_last_purchase_details(row.item_code, po.name, po.conversion_rate or 1)
                if last and last.get("rate"):
                    row.price_list_rate = last.get("price_list_rate") or last.get("rate")
                    row.rate = last.get("rate")
                    row.amount = flt(row.qty) * flt(row.rate)
    po.calculate_taxes_and_totals()

    zero_fields = [
        "grand_total",
        "base_grand_total",
        "rounded_total",
        "base_rounded_total",
        "total",
        "base_total",
        "net_total",
        "base_net_total",
    ]
    for fieldname in zero_fields:
        if getattr(po, fieldname, None) is None:
            setattr(po, fieldname, 0)
    if getattr(po, "payment_schedule", None) is None:
        po.payment_schedule = []
    if getattr(po, "currency", None) is None:
        po.currency = frappe.defaults.get_user_default("currency") or frappe.defaults.get_global_default("currency")
    po.insert(ignore_permissions=True)
    return {"ok": True, "purchase_order": po.name}


@frappe.whitelist()
def material_request_transitions(name: str):
    """Expose workflow transitions directly for UI to consume."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Requisitions.", frappe.PermissionError)
    _assert_dealer_owner(name, user)
    mr = frappe.get_doc("Material Request", name)
    transitions, wf_warning = _safe_transitions(mr, user)
    return {"ok": True, "transitions": transitions or [], "workflow_warning": wf_warning}


# --- Purchase Invoice (slice 3) ---


def _hydrate_pi(doc):
    return {
        "name": doc.name,
        "doctype": doc.doctype,
        "owner": doc.owner,
        "status": doc.status,
        "workflow_state": getattr(doc, "workflow_state", None),
        "docstatus": doc.docstatus,
        "posting_date": getattr(doc, "posting_date", None),
        "posting_time": getattr(doc, "posting_time", None),
        "due_date": getattr(doc, "due_date", None),
        "supplier": getattr(doc, "supplier", None),
        "supplier_name": getattr(doc, "supplier_name", None),
        "company": doc.company,
        "currency": getattr(doc, "currency", None),
        "conversion_rate": float(getattr(doc, "conversion_rate", 0) or 0),
        "purchase_receipt": getattr(doc, "purchase_receipt", None),
        "bill_no": getattr(doc, "bill_no", None),
        "bill_date": getattr(doc, "bill_date", None),
        "is_paid": getattr(doc, "is_paid", None),
        "is_return": getattr(doc, "is_return", None),
        "apply_tds": getattr(doc, "apply_tds", None),
        "cost_center": getattr(doc, "cost_center", None),
        "project": getattr(doc, "project", None),
        "price_list": getattr(doc, "buying_price_list", None) or getattr(doc, "price_list", None),
        "use_transaction_date_exchange_rate": getattr(doc, "use_transaction_date_exchange_rate", None),
        "grand_total": float(getattr(doc, "grand_total", 0) or 0),
        "outstanding_amount": float(getattr(doc, "outstanding_amount", 0) or 0),
        "total_qty": float(getattr(doc, "total_qty", 0) or 0),
        "total_net_weight": float(getattr(doc, "total_net_weight", 0) or 0),
        "taxes_and_charges_added": float(getattr(doc, "taxes_and_charges_added", 0) or 0),
        "taxes_and_charges_deducted": float(getattr(doc, "taxes_and_charges_deducted", 0) or 0),
        "total_taxes_and_charges": float(getattr(doc, "total_taxes_and_charges", 0) or 0),
        "rounding_adjustment": float(getattr(doc, "rounding_adjustment", 0) or 0),
        "rounded_total": float(getattr(doc, "rounded_total", 0) or 0),
        "in_words": getattr(doc, "in_words", None),
        "items": [
            {
                "name": row.name,
                "item_code": row.item_code,
                "item_name": row.item_name,
                "description": row.description,
                "qty": float(row.qty or 0),
                "accepted_qty": float(getattr(row, "accepted_qty", None) or getattr(row, "qty", 0) or 0),
                "received_qty": float(getattr(row, "received_qty", 0) or 0),
                "uom": row.uom,
                "rate": float(row.rate or 0),
                "amount": float(row.amount or 0),
                "net_amount": float(getattr(row, "net_amount", row.amount) or 0),
                "base_rate": float(getattr(row, "base_rate", 0) or 0),
                "base_amount": float(getattr(row, "base_amount", 0) or 0),
                "warehouse": getattr(row, "warehouse", None),
                "schedule_date": getattr(row, "schedule_date", None),
            }
            for row in doc.items
        ],
        "taxes": [
            {
                "name": tx.name,
                "description": tx.description,
                "rate": float(tx.rate or 0),
                "tax_amount": float(tx.tax_amount or 0),
                "total": float(tx.total or 0),
                "account_head": getattr(tx, "account_head", None),
            }
            for tx in getattr(doc, "taxes", [])
        ],
    }


@frappe.whitelist()
def purchase_invoice_meta():
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Invoices.", frappe.PermissionError)
    return {
        "ok": True,
        "meta": _get_meta("Purchase Invoice"),
        "item_meta": _get_meta("Purchase Invoice Item"),
    }


@frappe.whitelist()
def purchase_invoice_list(
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    status: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    debug: int | None = None,
):
    user = _require_user()
    roles = _user_roles(user)
    allow_finance = _outstanding_allowed(roles)
    if "ALIS Dealer" not in roles and not allow_finance:
        frappe.throw("Only dealers can access Purchase Invoices.", frappe.PermissionError)
    start = max(0, (int(page) - 1) * int(page_size))
    filters = {}
    if not allow_finance:
        filters["owner"] = user
    if status and status.lower() != "all":
        filters["status"] = status
    if from_date:
        filters["posting_date"] = [">=", from_date]
    if to_date:
        if "posting_date" in filters and isinstance(filters["posting_date"], list) and filters["posting_date"][0] == ">=":
            filters["posting_date"] = ["between", [filters["posting_date"][1], to_date]]
        else:
            filters["posting_date"] = ["<=", to_date]
    pi_meta = frappe.get_meta("Purchase Invoice")
    fields = ["name", "status", "posting_date", "supplier", "company", "grand_total", "outstanding_amount"]
    if pi_meta.has_field("workflow_state"):
        fields.insert(2, "workflow_state")
    common = dict(filters=filters, fields=fields, start=start, page_length=page_size, order_by="modified desc", ignore_permissions=allow_finance)
    if search:
        common["or_filters"] = [["name", "like", f"%{search}%"], ["supplier", "like", f"%{search}%"]]
    data = frappe.get_list("Purchase Invoice", **common)

    total_rows = frappe.get_all(
        "Purchase Invoice",
        filters=filters,
        fields=["count(*) as total"],
        ignore_permissions=allow_finance,
        limit=1,
    )
    total = int(total_rows[0].get("total") or 0) if total_rows else 0

    status_counts_raw = frappe.get_all(
        "Purchase Invoice",
        filters=filters,
        fields=["status", "count(*) as total"],
        group_by="status",
        order_by="total desc",
        ignore_permissions=allow_finance,
    )
    status_counts = [{"status": s.get("status") or "Unknown", "total": int(s.get("total") or 0)} for s in status_counts_raw]

    monthly = frappe.db.sql(
        """
        select date_format(posting_date, '%%Y-%%m') as ym,
               date_format(posting_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabPurchase Invoice`
        group by ym
        order by ym desc
        limit 6
        """,
        as_dict=True,
    )
    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)
    totals = {
        "total": total,
        "draft": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "draft"),
        "unpaid": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() in {"unpaid", "overdue"}),
        "paid": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "paid"),
        "cancelled": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "cancelled"),
    }
    diag = None
    if debug:
        diag = {
            "filters": filters,
            "page": page,
            "page_size": page_size,
            "names": [d.get("name") for d in data],
            "total_calc": total,
            "fields": fields,
        }
    return {
        "ok": True,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "status_counts": status_counts,
        "monthly": [{"month": m.get("ym"), "month_label": m.get("month_label") or m.get("ym"), "total": int(m.get("total") or 0)} for m in monthly],
        "max_status": max_status,
        "max_monthly": max_monthly,
        "totals": totals,
        **({"debug": diag} if diag else {}),
    }


def _parse_json_payload(payload):
    if isinstance(payload, str):
        try:
            return frappe.parse_json(payload) or {}
        except Exception:
            return {}
    return payload or {}


def _chunked(seq, size=200):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _outstanding_allowed(roles: set[str]) -> bool:
    allowed_roles = {
        "ALIS Dealer",
        "Accounts User",
        "Accounts Manager",
        "Accounts",
        "System Manager",
        "ALIS Finance",
        "Finance Manager",
        "Finance User",
    }
    return bool(roles & allowed_roles)


def _outstanding_base_filters(user: str, roles: set[str]):
    """Base filters for Outstanding Payables constrained by permissions."""
    pi_filters = [["docstatus", "=", 1]]
    qb_conditions = []
    from frappe.query_builder import DocType

    pi = DocType("Purchase Invoice")
    qb_conditions.append(pi.docstatus == 1)
    return pi_filters, qb_conditions, pi


@frappe.whitelist()
def outstanding_payables_report(
    filters_json: dict | str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    export: int | None = None,
):
    """Outstanding Payables & Due Payments sourced from Purchase Invoice."""
    user = _require_user()
    roles = _user_roles(user)
    if not _outstanding_allowed(roles):
        frappe.throw("You are not permitted to access this report.", frappe.PermissionError)

    filters = _parse_json_payload(filters_json)
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 20), 1), 200)
    start = max(0, (page - 1) * page_size)
    sort_field = (sort_by or "due_date").strip()
    sort_dir = (sort_dir or "asc").lower()
    sort_dir = "desc" if sort_dir == "desc" else "asc"
    sortable_fields = {
        "due_date",
        "posting_date",
        "outstanding_amount",
        "grand_total",
        "supplier",
        "name",
    }
    if sort_field not in sortable_fields:
        sort_field = "due_date"

    pi_filters, qb_conditions, pi = _outstanding_base_filters(user, roles)
    or_filters = []
    from frappe.query_builder import Case
    from frappe.query_builder.functions import Count, Sum

    company = (filters.get("company") or "").strip()
    if company:
        pi_filters.append(["company", "=", company])
        qb_conditions.append(pi.company == company)

    supplier = (filters.get("supplier") or "").strip()
    if supplier:
        pi_filters.append(["supplier", "like", f"%{supplier}%"])
        qb_conditions.append(pi.supplier.like(f"%{supplier}%"))

    status_filter = (filters.get("status") or "").lower()
    status_map = {
        "unpaid": ["Unpaid", "Overdue"],
        "partly_paid": ["Partly Paid"],
        "paid": ["Paid"],
    }
    if status_filter in status_map:
        statuses = status_map[status_filter]
        pi_filters.append(["status", "in", statuses])
        qb_conditions.append(pi.status.isin(statuses))

    today = getdate()
    due_filter = (filters.get("due") or "").lower()
    if due_filter == "overdue":
        pi_filters.append(["due_date", "<", today])
        pi_filters.append(["outstanding_amount", ">", 0])
        qb_conditions.append((pi.due_date < today) & (pi.outstanding_amount > 0))
    elif due_filter == "next_7":
        next_7 = add_days(today, 7)
        pi_filters.append(["due_date", "between", [today, next_7]])
        pi_filters.append(["outstanding_amount", ">", 0])
        qb_conditions.append(pi.due_date.between(today, next_7) & (pi.outstanding_amount > 0))
    elif due_filter == "next_30":
        next_30 = add_days(today, 30)
        pi_filters.append(["due_date", "between", [today, next_30]])
        pi_filters.append(["outstanding_amount", ">", 0])
        qb_conditions.append(pi.due_date.between(today, next_30) & (pi.outstanding_amount > 0))
    elif due_filter == "custom":
        due_from = filters.get("due_from")
        due_to = filters.get("due_to")
        if due_from:
            pi_filters.append(["due_date", ">=", due_from])
            qb_conditions.append(pi.due_date >= getdate(due_from))
        if due_to:
            pi_filters.append(["due_date", "<=", due_to])
            qb_conditions.append(pi.due_date <= getdate(due_to))

    posting_from = filters.get("posting_from")
    posting_to = filters.get("posting_to")
    if posting_from:
        pi_filters.append(["posting_date", ">=", posting_from])
        qb_conditions.append(pi.posting_date >= getdate(posting_from))
    if posting_to:
        pi_filters.append(["posting_date", "<=", posting_to])
        qb_conditions.append(pi.posting_date <= getdate(posting_to))

    try:
        min_outstanding = float(filters.get("min_outstanding")) if filters.get("min_outstanding") is not None else None
    except Exception:
        min_outstanding = None
    if min_outstanding is not None:
        pi_filters.append(["outstanding_amount", ">=", min_outstanding])
        qb_conditions.append(pi.outstanding_amount >= min_outstanding)

    search = (filters.get("search") or "").strip()
    or_qb = None
    if search:
        like_term = f"%{search}%"
        or_filters = [["name", "like", like_term], ["supplier", "like", like_term], ["bill_no", "like", like_term]]
        or_qb = pi.name.like(like_term) | pi.supplier.like(like_term) | pi.bill_no.like(like_term)

    from functools import reduce

    def _combine(conds):
        if not conds:
            return None
        return reduce(lambda acc, c: acc & c, conds)

    combined_condition = _combine(qb_conditions)
    if combined_condition is not None and or_qb is not None:
        combined_condition = combined_condition & or_qb
    elif combined_condition is None:
        combined_condition = or_qb

    order_by = f"{sort_field} {sort_dir}"
    fetch_all = bool(export)
    data = frappe.get_all(
        "Purchase Invoice",
        filters=pi_filters,
        or_filters=or_filters,
        fields=[
            "name",
            "supplier",
            "posting_date",
            "due_date",
            "status",
            "grand_total",
            "outstanding_amount",
            "currency",
            "company",
            "cost_center",
            "bill_no",
        ],
        order_by=order_by,
        start=0 if fetch_all else start,
        page_length=5000 if fetch_all else page_size,
    )

    total_rows = frappe.get_all(
        "Purchase Invoice",
        filters=pi_filters,
        or_filters=or_filters,
        fields=["count(*) as total"],
        limit=1,
    )
    total = int(total_rows[0].get("total") or 0) if total_rows else 0

    agg_default = {
        "total_invoices": total,
        "total_outstanding": 0,
        "overdue_outstanding": 0,
        "due_next_7_outstanding": 0,
        "due_next_30_outstanding": 0,
    }
    agg = agg_default
    try:
        base_query = frappe.qb.from_(pi).select(
            Count("*").as_("total_invoices"),
            Sum(pi.outstanding_amount).as_("total_outstanding"),
            Sum(
                Case()
                .when((pi.due_date < today) & (pi.outstanding_amount > 0), pi.outstanding_amount)
                .else_(0)
            ).as_("overdue_outstanding"),
            Sum(
                Case()
                .when((pi.due_date.between(today, add_days(today, 7))) & (pi.outstanding_amount > 0), pi.outstanding_amount)
                .else_(0)
            ).as_("due_next_7_outstanding"),
            Sum(
                Case()
                .when((pi.due_date.between(today, add_days(today, 30))) & (pi.outstanding_amount > 0), pi.outstanding_amount)
                .else_(0)
            ).as_("due_next_30_outstanding"),
        )
        if combined_condition is not None:
            base_query = base_query.where(combined_condition)
        agg_row = base_query.run(as_dict=True)
        if agg_row:
            agg = {
                "total_invoices": int(agg_row[0].get("total_invoices") or 0),
                "total_outstanding": float(agg_row[0].get("total_outstanding") or 0),
                "overdue_outstanding": float(agg_row[0].get("overdue_outstanding") or 0),
                "due_next_7_outstanding": float(agg_row[0].get("due_next_7_outstanding") or 0),
                "due_next_30_outstanding": float(agg_row[0].get("due_next_30_outstanding") or 0),
            }
    except Exception:
        pass

    return {
        "ok": True,
        "rows": data,
        "total": total,
        "page": page,
        "page_size": page_size if not fetch_all else len(data),
        "totals": agg,
        "last_refreshed": frappe.utils.now(),
        "filters": filters,
    }


@frappe.whitelist()
def outstanding_payables_options():
    """Option lists for the Outstanding Payables report, scoped by user permissions."""
    user = _require_user()
    roles = _user_roles(user)
    if not _outstanding_allowed(roles):
        frappe.throw("You are not permitted to access this report.", frappe.PermissionError)

    pi_filters, _, _ = _outstanding_base_filters(user, roles)
    companies = frappe.get_all(
        "Purchase Invoice",
        filters=pi_filters,
        fields=["company"],
        group_by="company",
        order_by="company asc",
        limit_page_length=200,
    )
    suppliers = frappe.get_all(
        "Purchase Invoice",
        filters=pi_filters,
        fields=["supplier"],
        group_by="supplier",
        order_by="supplier asc",
        limit_page_length=500,
    )
    return {
        "ok": True,
        "companies": [c.get("company") for c in companies if c.get("company")],
        "suppliers": [s.get("supplier") for s in suppliers if s.get("supplier")],
    }


@frappe.whitelist()
def procure_to_pay_tracker(
    filters_json: dict | str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str | None = None,
    sort_dir: str | None = None,
):
    """
    Purchase Order anchored procure-to-pay tracker with the backend system linkages only.
    """
    user = _require_user()
    roles = _user_roles(user)
    if not _outstanding_allowed(roles):
        frappe.throw("You are not permitted to access this report.", frappe.PermissionError)

    filters = _parse_json_payload(filters_json)
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 20), 1), 200)
    sort_field = (sort_by or "transaction_date").strip().lower()
    sort_dir = "desc" if str(sort_dir or "desc").lower() == "desc" else "asc"
    finance_roles = {
        "Accounts User",
        "Accounts Manager",
        "Accounts",
        "System Manager",
        "ALIS Finance",
        "Finance Manager",
        "Finance User",
    }
    ignore_perms = "ALIS Dealer" in roles and not bool(roles & finance_roles)

    base_filters: dict[str, object] = {}
    or_filters: list[list[object]] = []
    if ignore_perms:
        base_filters["owner"] = user

    company = (filters.get("company") or "").strip()
    if company:
        base_filters["company"] = company

    supplier = (filters.get("supplier") or "").strip()
    if supplier:
        base_filters["supplier"] = ["like", f"%{supplier}%"]

    status_filter = (filters.get("po_status") or filters.get("status") or "").lower()
    if status_filter == "draft":
        base_filters["docstatus"] = 0
    elif status_filter == "submitted":
        base_filters["docstatus"] = 1
    elif status_filter == "cancelled":
        base_filters["docstatus"] = 2
    elif status_filter == "to receive":
        base_filters["status"] = ["in", ["To Receive", "To Receive and Bill", "Purchase Requisition"]]
    elif status_filter == "completed":
        base_filters["status"] = ["in", ["Completed", "Closed"]]

    date_from = filters.get("from_date")
    date_to = filters.get("to_date")
    aging_bucket = (filters.get("aging_bucket") or "").lower()
    today = getdate()
    bucket_map = {
        "0-7": (0, 7),
        "8-15": (8, 15),
        "16-30": (16, 30),
        "31-60": (31, 60),
        "60+": (60, 10000),
        "60_plus": (60, 10000),
    }
    lower_bound = getdate(date_from) if date_from else None
    upper_bound = getdate(date_to) if date_to else None
    if aging_bucket in bucket_map:
        start_age, end_age = bucket_map[aging_bucket]
        bucket_lower = add_days(today, -end_age)
        bucket_upper = add_days(today, -start_age)
        lower_bound = max(lower_bound, bucket_lower) if lower_bound else bucket_lower
        upper_bound = min(upper_bound, bucket_upper) if upper_bound else bucket_upper
    if lower_bound and upper_bound:
        base_filters["transaction_date"] = ["between", [lower_bound, upper_bound]]
    elif lower_bound:
        base_filters["transaction_date"] = [">=", lower_bound]
    elif upper_bound:
        base_filters["transaction_date"] = ["<=", upper_bound]

    search = (filters.get("search") or "").strip()
    related_po_names: set[str] = set()
    if search:
        like_term = f"%{search}%"
        or_filters.append(["name", "like", like_term])
        or_filters.append(["supplier", "like", like_term])
        mr_po_rows = frappe.get_all(
            "Purchase Order Item",
            filters={"material_request": ["like", like_term]},
            fields=["parent"],
            group_by="parent",
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        )
        related_po_names.update({r.parent for r in mr_po_rows if getattr(r, "parent", None)})
        pr_po_rows = frappe.get_all(
            "Purchase Receipt Item",
            filters={"parent": ["like", like_term]},
            fields=["purchase_order"],
            group_by="purchase_order",
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        )
        related_po_names.update({r.purchase_order for r in pr_po_rows if getattr(r, "purchase_order", None)})
        pi_po_rows = frappe.get_all(
            "Purchase Invoice Item",
            filters={"parent": ["like", like_term]},
            fields=["purchase_order"],
            group_by="purchase_order",
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        )
        related_po_names.update({r.purchase_order for r in pi_po_rows if getattr(r, "purchase_order", None)})
    if related_po_names:
        or_filters.append(["name", "in", list(related_po_names)])

    total_rows = frappe.get_all(
        "Purchase Order",
        filters=base_filters,
        or_filters=or_filters,
        fields=["count(*) as total"],
        limit_page_length=1,
        ignore_permissions=ignore_perms,
    )
    total_candidates = int(total_rows[0].get("total") or 0) if total_rows else 0
    if total_candidates == 0:
        return {
            "ok": True,
            "rows": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
            "kpis": {
                "total_pos": 0,
                "pending_receipt": 0,
                "pending_invoice": 0,
                "pending_payment": 0,
                "overdue_payment": 0,
                "oldest_pending_age": None,
            },
            "last_refreshed": frappe.utils.now(),
            "options": {"companies": [], "suppliers": []},
            "filters": filters,
        }

    po_fields = ["name", "status", "docstatus", "transaction_date", "supplier", "company", "grand_total"]
    if frappe.db.has_column("Purchase Order", "workflow_state"):
        po_fields.append("workflow_state")
    po_rows: list[dict] = []
    start = 0
    batch = 200
    while start < total_candidates:
        batch_rows = frappe.get_all(
            "Purchase Order",
            filters=base_filters,
            or_filters=or_filters,
            fields=po_fields,
            order_by="transaction_date desc, modified desc",
            start=start,
            page_length=batch,
            ignore_permissions=ignore_perms,
        )
        po_rows.extend(batch_rows)
        start += batch

    po_names = [row.get("name") for row in po_rows if row.get("name")]
    if not po_names:
        return {
            "ok": True,
            "rows": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
            "kpis": {
                "total_pos": 0,
                "pending_receipt": 0,
                "pending_invoice": 0,
                "pending_payment": 0,
                "overdue_payment": 0,
                "oldest_pending_age": None,
            },
            "last_refreshed": frappe.utils.now(),
            "options": {"companies": [], "suppliers": []},
            "filters": filters,
        }

    options = {
        "companies": sorted({row.get("company") for row in po_rows if row.get("company")}),
        "suppliers": sorted({row.get("supplier") for row in po_rows if row.get("supplier")}),
    }

    def _safe_float(value):
        try:
            return float(value or 0)
        except Exception:
            return 0.0

    # Material Requests
    mr_links = []
    for chunk in _chunked(po_names, 200):
        mr_links.extend(
            frappe.get_all(
                "Purchase Order Item",
                filters={"parent": ["in", chunk], "material_request": ["is", "set"]},
                fields=["parent", "material_request"],
                limit_page_length=100000,
                ignore_permissions=ignore_perms,
            )
        )
    mr_names = {link.material_request for link in mr_links if getattr(link, "material_request", None)}
    mr_details = {}
    mr_fields = ["name", "status", "docstatus", "transaction_date"]
    if frappe.db.has_column("Material Request", "workflow_state"):
        mr_fields.append("workflow_state")
    for chunk in _chunked(list(mr_names), 200):
        for row in frappe.get_all(
            "Material Request",
            filters={"name": ["in", chunk]},
            fields=mr_fields,
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        ):
            mr_details[row.name] = row

    po_to_mr: dict[str, set[str]] = {}
    for link in mr_links:
        if not getattr(link, "parent", None) or not getattr(link, "material_request", None):
            continue
        po_to_mr.setdefault(link.parent, set()).add(link.material_request)

    # Purchase Receipts
    pr_item_rows = []
    for chunk in _chunked(po_names, 200):
        pr_item_rows.extend(
            frappe.get_all(
                "Purchase Receipt Item",
                filters={"purchase_order": ["in", chunk]},
                fields=["parent", "purchase_order"],
                limit_page_length=100000,
                ignore_permissions=ignore_perms,
            )
        )
    pr_names = {row.parent for row in pr_item_rows if getattr(row, "parent", None)}
    pr_details = {}
    pr_fields = ["name", "status", "docstatus", "posting_date"]
    if frappe.db.has_column("Purchase Receipt", "workflow_state"):
        pr_fields.append("workflow_state")
    for chunk in _chunked(list(pr_names), 200):
        for row in frappe.get_all(
            "Purchase Receipt",
            filters={"name": ["in", chunk]},
            fields=pr_fields,
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        ):
            pr_details[row.name] = row

    po_to_pr: dict[str, set[str]] = {}
    pr_to_po: dict[str, set[str]] = {}
    for row in pr_item_rows:
        if not getattr(row, "purchase_order", None) or not getattr(row, "parent", None):
            continue
        po_to_pr.setdefault(row.purchase_order, set()).add(row.parent)
        pr_to_po.setdefault(row.parent, set()).add(row.purchase_order)

    # Stock Entries linked to Purchase Receipt (if link fields exist)
    se_tracking_enabled = frappe.db.has_column("Stock Entry", "purchase_receipt") or frappe.db.has_column(
        "Stock Entry Detail", "purchase_receipt"
    )
    se_links = []
    se_names: set[str] = set()
    if se_tracking_enabled and pr_names:
        if frappe.db.has_column("Stock Entry", "purchase_receipt"):
            for chunk in _chunked(list(pr_names), 200):
                se_links.extend(
                    frappe.get_all(
                        "Stock Entry",
                        filters={"purchase_receipt": ["in", chunk]},
                        fields=["name", "purchase_receipt"],
                        limit_page_length=100000,
                        ignore_permissions=ignore_perms,
                    )
                )
        elif frappe.db.has_column("Stock Entry Detail", "purchase_receipt"):
            for chunk in _chunked(list(pr_names), 200):
                se_links.extend(
                    frappe.get_all(
                        "Stock Entry Detail",
                        filters={"purchase_receipt": ["in", chunk]},
                        fields=["parent", "purchase_receipt"],
                        limit_page_length=100000,
                        ignore_permissions=ignore_perms,
                    )
                )
        se_names = {
            getattr(row, "name", None) or getattr(row, "parent", None)
            for row in se_links
            if getattr(row, "name", None) or getattr(row, "parent", None)
        }
    se_details = {}
    se_fields = ["name", "status", "docstatus", "posting_date"]
    if frappe.db.has_column("Stock Entry", "workflow_state"):
        se_fields.append("workflow_state")
    for chunk in _chunked(list(se_names), 200):
        for row in frappe.get_all(
            "Stock Entry",
            filters={"name": ["in", chunk]},
            fields=se_fields,
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        ):
            se_details[row.name] = row

    pr_to_se: dict[str, set[str]] = {}
    for row in se_links:
        pr_name = getattr(row, "purchase_receipt", None)
        se_name = getattr(row, "name", None) or getattr(row, "parent", None)
        if pr_name and se_name:
            pr_to_se.setdefault(pr_name, set()).add(se_name)

    # Purchase Invoices via Purchase Order or Purchase Receipt link fields
    pi_item_rows = []
    for chunk in _chunked(po_names, 200):
        pi_item_rows.extend(
            frappe.get_all(
                "Purchase Invoice Item",
                filters={"purchase_order": ["in", chunk]},
                fields=["parent", "purchase_order", "purchase_receipt"],
                limit_page_length=100000,
                ignore_permissions=ignore_perms,
            )
        )
    if pr_names:
        for chunk in _chunked(list(pr_names), 200):
            pi_item_rows.extend(
                frappe.get_all(
                    "Purchase Invoice Item",
                    filters={"purchase_receipt": ["in", chunk]},
                    fields=["parent", "purchase_order", "purchase_receipt"],
                    limit_page_length=100000,
                    ignore_permissions=ignore_perms,
                )
            )
    pi_names = {row.parent for row in pi_item_rows if getattr(row, "parent", None)}
    pi_details = {}
    pi_fields = [
        "name",
        "status",
        "docstatus",
        "posting_date",
        "due_date",
        "outstanding_amount",
        "grand_total",
    ]
    if frappe.db.has_column("Purchase Invoice", "workflow_state"):
        pi_fields.append("workflow_state")
    for chunk in _chunked(list(pi_names), 200):
        for row in frappe.get_all(
            "Purchase Invoice",
            filters={"name": ["in", chunk]},
            fields=pi_fields,
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        ):
            pi_details[row.name] = row

    pi_to_po: dict[str, set[str]] = {}
    po_to_pi: dict[str, set[str]] = {}
    for row in pi_item_rows:
        pi_name = getattr(row, "parent", None)
        if not pi_name:
            continue
        mapped = False
        if getattr(row, "purchase_order", None):
            po_to_pi.setdefault(row.purchase_order, set()).add(pi_name)
            pi_to_po.setdefault(pi_name, set()).add(row.purchase_order)
            mapped = True
        if not mapped and getattr(row, "purchase_receipt", None):
            for linked_po in pr_to_po.get(row.purchase_receipt, []):
                po_to_pi.setdefault(linked_po, set()).add(pi_name)
                pi_to_po.setdefault(pi_name, set()).add(linked_po)

    # Payment Entries (linked via Payment Entry Reference to Purchase Invoice)
    pe_ref_rows = []
    if pi_names:
        for chunk in _chunked(list(pi_names), 200):
            pe_ref_rows.extend(
                frappe.get_all(
                    "Payment Entry Reference",
                    filters={"reference_doctype": "Purchase Invoice", "reference_name": ["in", chunk]},
                    fields=["parent", "reference_name"],
                    limit_page_length=100000,
                    ignore_permissions=ignore_perms,
                )
            )
    pe_names = {row.parent for row in pe_ref_rows if getattr(row, "parent", None)}
    pe_details = {}
    pe_fields = ["name", "status", "docstatus", "posting_date", "paid_amount", "received_amount"]
    if frappe.db.has_column("Payment Entry", "workflow_state"):
        pe_fields.append("workflow_state")
    for chunk in _chunked(list(pe_names), 200):
        for row in frappe.get_all(
            "Payment Entry",
            filters={"name": ["in", chunk]},
            fields=pe_fields,
            limit_page_length=200,
            ignore_permissions=ignore_perms,
        ):
            pe_details[row.name] = row

    pi_to_pe: dict[str, set[str]] = {}
    for row in pe_ref_rows:
        if getattr(row, "parent", None) and getattr(row, "reference_name", None):
            pi_to_pe.setdefault(row.reference_name, set()).add(row.parent)

    def _latest_entry(names: list[str], detail_map: dict[str, dict], date_field: str):
        if not names:
            return None
        entries = [detail_map.get(n) for n in names if n in detail_map]
        entries = [e for e in entries if e]
        if not entries:
            return None
        try:
            return sorted(
                entries,
                key=lambda e: getdate(e.get(date_field)) if e.get(date_field) else today,
                reverse=True,
            )[0]
        except Exception:
            return entries[0]

    def _stage_key(label: str | None):
        key = (label or "").strip().lower().replace(" ", "_")
        alias = {
            "waiting_pr": "waiting_receipt",
            "waiting_receipt": "waiting_receipt",
            "waiting_se": "waiting_stock_entry",
            "waiting_pi": "waiting_invoice",
            "waiting_invoice": "waiting_invoice",
            "waiting_payment": "waiting_payment",
            "completed": "completed",
            "draft": "draft",
            "cancelled": "cancelled",
        }
        return alias.get(key, key)

    rows: list[dict] = []
    for po in po_rows:
        po_name = po.get("name")
        pr_names_for_po = sorted(po_to_pr.get(po_name, []))
        pr_submitted = [
            pr_name for pr_name in pr_names_for_po if pr_name in pr_details and int(pr_details[pr_name].get("docstatus") or 0) == 1
        ]
        pr_for_display = _latest_entry(pr_submitted or pr_names_for_po, pr_details, "posting_date")
        se_names_for_po: set[str] = set()
        for prn in pr_names_for_po:
            se_names_for_po.update(pr_to_se.get(prn, set()))
        se_submitted = [
            se_name for se_name in se_names_for_po if se_name in se_details and int(se_details[se_name].get("docstatus") or 0) == 1
        ]
        se_for_display = _latest_entry(list(se_submitted or se_names_for_po), se_details, "posting_date")

        pi_names_for_po = sorted(po_to_pi.get(po_name, []))
        pi_submitted = [
            pin for pin in pi_names_for_po if pin in pi_details and int(pi_details[pin].get("docstatus") or 0) == 1
        ]
        pi_for_display = _latest_entry(pi_submitted or pi_names_for_po, pi_details, "posting_date")
        outstanding_sum = sum(_safe_float(pi_details[pin].get("outstanding_amount")) for pin in pi_submitted)
        overdue_payment = any(
            pi_details[pin].get("due_date")
            and getdate(pi_details[pin].get("due_date")) < today
            and _safe_float(pi_details[pin].get("outstanding_amount")) > 0
            for pin in pi_submitted
        )

        pe_names_for_po: set[str] = set()
        for pin in pi_submitted:
            pe_names_for_po.update(pi_to_pe.get(pin, set()))
        pe_submitted = [
            pen for pen in pe_names_for_po if pen in pe_details and int(pe_details[pen].get("docstatus") or 0) == 1
        ]
        pe_for_display = _latest_entry(list(pe_submitted or pe_names_for_po), pe_details, "posting_date")
        paid_amount = sum(
            _safe_float(pe_details[pen].get("paid_amount") or pe_details[pen].get("received_amount")) for pen in pe_submitted
        )

        age_since_po = (today - getdate(po.get("transaction_date"))).days if po.get("transaction_date") else None
        pr_age = getdate(pr_for_display.get("posting_date")) if pr_for_display and pr_for_display.get("posting_date") else None
        age_since_pr = (today - pr_age).days if pr_age else None
        pi_age = getdate(pi_for_display.get("posting_date")) if pi_for_display and pi_for_display.get("posting_date") else None
        age_since_pi = (today - pi_age).days if pi_age else None

        stage_label = "Waiting Receipt"
        po_docstatus = int(po.get("docstatus") or 0)
        po_status = (po.get("status") or "").lower()
        if po_docstatus == 0:
            stage_label = "Draft"
        elif po_docstatus == 2 or po_status == "cancelled":
            stage_label = "Cancelled"
        elif pr_submitted:
            if se_tracking_enabled and not se_submitted:
                stage_label = "Waiting Stock Entry"
            elif not pi_submitted:
                stage_label = "Waiting Invoice"
            elif outstanding_sum > 0 and not pe_submitted:
                stage_label = "Waiting Payment"
            elif outstanding_sum > 0 and pe_submitted:
                stage_label = "Waiting Payment"
            else:
                stage_label = "Completed"

        journey = [
            _stage_entry("Material Request", "Material Request", mr_details.get(next(iter(po_to_mr.get(po_name, [])), None), None), user),
            {
                "label": "Purchase Order",
                "doctype": "Purchase Order",
                "name": po_name,
                "exists": True,
                "status": po.get("status"),
                "docstatus": po_docstatus,
                "workflow_state": po.get("workflow_state"),
                "can_read": True,
            },
            _stage_entry("Purchase Receipt", "Purchase Receipt", pr_for_display, user),
            _stage_entry("Stock Entry", "Stock Entry", se_for_display if se_tracking_enabled else None, user),
            _stage_entry("Purchase Invoice", "Purchase Invoice", pi_for_display, user),
            _stage_entry("Payment Entry", "Payment Entry", pe_for_display, user),
        ]

        rows.append(
            {
                "po": {
                    "name": po_name,
                    "status": po.get("status"),
                    "workflow_state": po.get("workflow_state"),
                    "docstatus": po_docstatus,
                    "transaction_date": po.get("transaction_date"),
                    "supplier": po.get("supplier"),
                    "company": po.get("company"),
                },
                "material_request": mr_details.get(next(iter(po_to_mr.get(po_name, [])), None), None),
                "purchase_receipt": pr_for_display,
                "stock_entry": se_for_display if se_tracking_enabled else None,
                "purchase_invoice": pi_for_display,
                "payment": pe_for_display,
                "stage": stage_label,
                "age_since_po": age_since_po,
                "age_since_pr": age_since_pr,
                "age_since_pi": age_since_pi,
                "overdue_payment": overdue_payment,
                "outstanding_amount": outstanding_sum,
                "paid_amount": paid_amount,
                "journey": journey,
            }
        )

    stage_filter = _stage_key(filters.get("stage") if filters else None)
    filtered_rows = [r for r in rows if not stage_filter or _stage_key(r.get("stage")) == stage_filter]

    sort_map = {
        "transaction_date": lambda r: r.get("po", {}).get("transaction_date"),
        "po_date": lambda r: r.get("po", {}).get("transaction_date"),
        "name": lambda r: r.get("po", {}).get("name"),
        "supplier": lambda r: r.get("po", {}).get("supplier"),
        "status": lambda r: r.get("po", {}).get("status"),
        "stage": lambda r: r.get("stage"),
        "age_since_po": lambda r: r.get("age_since_po", 0) if r.get("age_since_po") is not None else 0,
        "age_since_pr": lambda r: r.get("age_since_pr", 0) if r.get("age_since_pr") is not None else 0,
        "age_since_pi": lambda r: r.get("age_since_pi", 0) if r.get("age_since_pi") is not None else 0,
    }
    key_func = sort_map.get(sort_field, sort_map["transaction_date"])
    filtered_rows = sorted(filtered_rows, key=key_func, reverse=(sort_dir == "desc"))

    total_filtered = len(filtered_rows)
    max_page = max(1, (total_filtered + page_size - 1) // page_size)
    if page > max_page:
        page = max_page
    start_idx = (page - 1) * page_size
    end_idx = start_idx + page_size
    page_rows = filtered_rows[start_idx:end_idx]

    kpis = {
        "total_pos": total_filtered,
        "pending_receipt": sum(1 for r in filtered_rows if _stage_key(r.get("stage")) == "waiting_receipt"),
        "pending_invoice": sum(1 for r in filtered_rows if _stage_key(r.get("stage")) == "waiting_invoice"),
        "pending_payment": sum(1 for r in filtered_rows if _stage_key(r.get("stage")) == "waiting_payment"),
        "overdue_payment": sum(1 for r in filtered_rows if r.get("overdue_payment")),
        "oldest_pending_age": None,
    }
    pending_ages = [r.get("age_since_po") for r in filtered_rows if _stage_key(r.get("stage")) not in {"completed", "cancelled"} and r.get("age_since_po") is not None]
    if pending_ages:
        kpis["oldest_pending_age"] = max(pending_ages)

    return {
        "ok": True,
        "rows": page_rows,
        "total": total_filtered,
        "page": page,
        "page_size": page_size,
        "kpis": kpis,
        "last_refreshed": frappe.utils.now(),
        "filters": filters,
        "options": options,
    }


@frappe.whitelist()
def purchase_invoice_detail(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Invoices.", frappe.PermissionError)
    _assert_pi_owner(name, user)
    doc = frappe.get_doc("Purchase Invoice", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pi(doc),
        "editable": doc.docstatus == 0,
        "meta": _get_meta("Purchase Invoice"),
        "item_meta": _get_meta("Purchase Invoice Item"),
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def purchase_invoice_save(payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can save Purchase Invoices.", frappe.PermissionError)
    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    name = data.get("name")
    if name:
        _assert_pi_owner(name, user)
        doc = frappe.get_doc("Purchase Invoice", name)
        if doc.docstatus != 0:
            frappe.throw("Only Draft Purchase Invoices can be edited.")
    else:
        doc = frappe.new_doc("Purchase Invoice")
        doc.owner = user

    for key, value in data.items():
        if key in {"items", "taxes", "name"}:
            continue
        try:
            doc.set(key, value)
        except Exception:
            continue

    doc.items = []
    for row in data.get("items") or []:
        doc.append("items", row)
    if "taxes" in data:
        doc.taxes = []
        for tx in data.get("taxes") or []:
            doc.append("taxes", tx)

    if name:
        doc.save(ignore_permissions=True)
    else:
        doc.insert(ignore_permissions=True)

    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pi(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def purchase_invoice_submit(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can submit Purchase Invoices.", frappe.PermissionError)
    _assert_pi_owner(name, user)
    doc = frappe.get_doc("Purchase Invoice", name)
    if doc.docstatus != 0:
        frappe.throw("Only Draft Purchase Invoices can be submitted.")
    doc.submit()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pi(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def purchase_invoice_cancel(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can cancel Purchase Invoices.", frappe.PermissionError)
    _assert_pi_owner(name, user)
    doc = frappe.get_doc("Purchase Invoice", name)
    if doc.docstatus != 1:
        frappe.throw("Only Submitted Purchase Invoices can be cancelled.")
    doc.cancel()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pi(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def purchase_invoice_transitions(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Purchase Invoices.", frappe.PermissionError)
    _assert_pi_owner(name, user)
    doc = frappe.get_doc("Purchase Invoice", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    return {"ok": True, "transitions": transitions or [], "workflow_warning": wf_warning}


@frappe.whitelist()
def purchase_invoice_action(name: str, action: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can perform actions on Purchase Invoices.", frappe.PermissionError)
    _assert_pi_owner(name, user)
    doc = frappe.get_doc("Purchase Invoice", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow. Allowed: {', '.join(allowed) if allowed else 'None'}", frappe.PermissionError)
    apply_workflow(doc, action)
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pi(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


# --- Sales Invoice (Dealer) ---


def _hydrate_si(doc):
    return {
        "name": doc.name,
        "doctype": doc.doctype,
        "owner": doc.owner,
        "status": getattr(doc, "status", None),
        "workflow_state": getattr(doc, "workflow_state", None),
        "docstatus": doc.docstatus,
        "company": doc.company,
        "customer": getattr(doc, "customer", None),
        "posting_date": getattr(doc, "posting_date", None),
        "due_date": getattr(doc, "due_date", None),
        "selling_price_list": getattr(doc, "selling_price_list", None),
        "currency": getattr(doc, "currency", None),
        "conversion_rate": float(getattr(doc, "conversion_rate", 1) or 1),
        "tax_category": getattr(doc, "tax_category", None),
        "taxes_and_charges": getattr(doc, "taxes_and_charges", None),
        "update_stock": int(getattr(doc, "update_stock", 0) or 0),
        "set_warehouse": getattr(doc, "set_warehouse", None),
        "customer_address": getattr(doc, "customer_address", None),
        "shipping_address_name": getattr(doc, "shipping_address_name", None),
        "total_qty": float(getattr(doc, "total_qty", 0) or 0),
        "total_net_weight": float(getattr(doc, "total_net_weight", 0) or 0),
        "total": float(getattr(doc, "total", 0) or 0),
        "total_taxes_and_charges": float(getattr(doc, "total_taxes_and_charges", 0) or 0),
        "grand_total": float(getattr(doc, "grand_total", 0) or 0),
        "rounded_total": float(getattr(doc, "rounded_total", 0) or 0),
        "rounding_adjustment": float(getattr(doc, "rounding_adjustment", 0) or 0),
        "outstanding_amount": float(getattr(doc, "outstanding_amount", 0) or 0),
        "in_words": getattr(doc, "in_words", None),
        "items": [
            {
                "name": row.name,
                "item_code": row.item_code,
                "item_name": row.item_name,
                "description": row.description,
                "qty": float(row.qty or 0),
                "uom": row.uom,
                "rate": float(row.rate or 0),
                "amount": float(row.amount or 0),
                "net_amount": float(getattr(row, "net_amount", row.amount) or 0),
                "warehouse": getattr(row, "warehouse", None),
                "price_list_rate": float(getattr(row, "price_list_rate", 0) or 0),
                "weight_per_unit": float(getattr(row, "weight_per_unit", 0) or 0),
                "net_weight": float(getattr(row, "net_weight", 0) or 0),
            }
            for row in doc.items
        ],
        "taxes": [
            {
                "name": tx.name,
                "description": tx.description,
                "rate": float(tx.rate or 0),
                "tax_amount": float(tx.tax_amount or 0),
                "total": float(tx.total or 0),
                "account_head": getattr(tx, "account_head", None),
            }
            for tx in getattr(doc, "taxes", [])
        ],
    }


@frappe.whitelist()
def sales_invoice_context():
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Sales Invoices.", frappe.PermissionError)

    profile = _dealer_profile_for_user(user)
    if not profile:
        frappe.throw("Dealer Profile not found for logged-in user. Map the user in ALIS Dealer Profile.", frappe.PermissionError)

    company = profile.get("company") or frappe.defaults.get_user_default("Company")
    if not company:
        frappe.throw("Company is required on Dealer Profile.", frappe.ValidationError)

    currency = frappe.get_cached_value("Company", company, "default_currency") if company else frappe.defaults.get_global_default("currency")
    selling_price_list = (
        frappe.defaults.get_user_default("selling_price_list")
        or frappe.db.get_single_value("Selling Settings", "selling_price_list")
        or frappe.defaults.get_global_default("selling_price_list")
    )
    tax_category = _default_tax_category(company)
    tax_template = _default_sales_tax_template(company, tax_category)

    tax_templates = [
        {"name": t.name, "tax_category": t.tax_category}
        for t in frappe.get_all(
            "Sales Taxes and Charges Template",
            fields=["name", "tax_category"],
            filters={"company": company, "disabled": 0},
            limit=100,
            ignore_permissions=True,
        )
    ]
    tax_categories = list({t.get("tax_category") for t in tax_templates if t.get("tax_category")})

    warehouses = profile.get("allowed_warehouses") or []
    if profile.get("primary_warehouse") and profile.get("primary_warehouse") not in warehouses:
        warehouses.insert(0, profile.get("primary_warehouse"))

    mop = [
        m.name
        for m in frappe.get_all("Mode of Payment", filters={"enabled": 1}, fields=["name"], limit=50, ignore_permissions=True)
    ]
    sales_persons = [
        sp.name for sp in frappe.get_all("Sales Person", filters={"enabled": 1}, fields=["name"], limit=50, ignore_permissions=True)
    ]

    return {
        "ok": True,
        "dealer": {
            "name": profile.get("name"),
            "dealer_name": profile.get("dealer_name"),
            "company": company,
            "primary_warehouse": profile.get("primary_warehouse"),
        },
        "defaults": {
            "posting_date": today(),
            "due_date": today(),
            "currency": currency,
            "selling_price_list": selling_price_list,
            "tax_category": tax_category,
            "tax_template": tax_template,
            "update_stock": 1,
            "set_warehouse": profile.get("primary_warehouse"),
        },
        "options": {
            "tax_categories": tax_categories,
            "tax_templates": tax_templates,
            "warehouses": warehouses,
            "mode_of_payment": mop,
            "sales_persons": sales_persons,
        },
        "meta": _get_meta("Sales Invoice"),
        "item_meta": _get_meta("Sales Invoice Item"),
    }


@frappe.whitelist()
def sales_invoice_search_license_profiles(query: str | None = None, limit: int = 20):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can search citizens.", frappe.PermissionError)
    if not _doctype_exists("ALIS Citizen License Profile"):
        frappe.throw("ALIS Citizen License Profile is not installed.")

    search = (query or "").strip()
    filters = {}
    or_filters = []
    if search:
        or_filters = [
            ["ndal_citizen_id", "like", f"%{search}%"],
            ["name", "like", f"%{search}%"],
            ["customer", "like", f"%{search}%"],
        ]
    rows = frappe.get_all(
        "ALIS Citizen License Profile",
        filters=filters,
        or_filters=or_filters,
        fields=["name", "ndal_citizen_id", "customer"],
        order_by="modified desc",
        limit=min(int(limit or 20), 50),
        ignore_permissions=True,
    )
    results = []
    for row in rows:
        cust = frappe.db.get_value("Customer", row.customer, ["customer_name"], as_dict=True) if row.customer else {}
        license_no = frappe.db.get_value("ALIS Citizen License", {"parent": row.name}, "license_no", order_by="creation desc")
        address_name = None
        address_display = None
        try:
            address_name = get_default_address("Customer", row.customer) if row.customer else None
            if address_name:
                address_display = get_address_display(address_name)
        except Exception:
            address_name = None
            address_display = None
        results.append(
            {
                "profile": row.name,
                "ndal_id": row.ndal_citizen_id,
                "customer": row.customer,
                "customer_name": cust.get("customer_name") if cust else None,
                "license_no": license_no,
                "address_name": address_name,
                "address_display": address_display,
            }
        )
    return {"ok": True, "results": results}


@frappe.whitelist()
def sales_invoice_customer_addresses(customer: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can fetch customer addresses.", frappe.PermissionError)
    if not customer:
        return {"ok": True, "addresses": []}

    links = frappe.get_all(
        "Dynamic Link",
        filters={"parenttype": "Address", "link_doctype": "Customer", "link_name": customer},
        fields=["parent"],
        limit=50,
        ignore_permissions=True,
    )
    addresses = []
    seen = set()
    for link in links:
        addr_name = link.get("parent")
        if not addr_name or addr_name in seen:
            continue
        seen.add(addr_name)
        try:
            display = get_address_display(addr_name)
        except Exception:
            display = None
        addr_doc = frappe.get_doc("Address", addr_name)
        addresses.append(
            {
                "name": addr_name,
                "display": display,
                "is_primary_address": int(getattr(addr_doc, "is_primary_address", 0) or 0),
                "is_shipping_address": int(getattr(addr_doc, "is_shipping_address", 0) or 0),
            }
        )

    return {"ok": True, "addresses": addresses}


@frappe.whitelist()
def sales_invoice_search_items(query: str | None = None, company: str | None = None, limit: int = 20):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can search sale items.", frappe.PermissionError)
    filters = _arms_item_filters(company)
    search = (query or "").strip()
    or_filters = []
    if search:
        or_filters = [
            ["name", "like", f"%{search}%"],
            ["item_name", "like", f"%{search}%"],
            ["item_group", "like", f"%{search}%"],
        ]
    rows = frappe.get_all(
        "Item",
        filters=filters,
        or_filters=or_filters,
        fields=["name", "item_name", "stock_uom", "description", "item_group", "weight_per_unit", "weight_uom"],
        order_by="modified desc",
        limit=min(int(limit or 20), 50),
        ignore_permissions=True,
    )
    return {
        "ok": True,
        "results": [
            {
                "item_code": r.name,
                "item_name": r.item_name,
                "stock_uom": r.stock_uom,
                "description": r.description,
                "item_group": r.item_group,
                "weight_per_unit": float(r.weight_per_unit or 0),
                "weight_uom": r.weight_uom,
            }
            for r in rows
        ],
        "filters": filters,
    }


@frappe.whitelist()
def sales_invoice_item_details(
    item_code: str,
    customer: str | None = None,
    company: str | None = None,
    price_list: str | None = None,
    warehouse: str | None = None,
    qty: float | None = None,
    posting_date: str | None = None,
    currency: str | None = None,
):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can fetch item details.", frappe.PermissionError)
    profile = _dealer_profile_for_user(user)
    if not company:
        company = profile.get("company") if profile else None
    if not warehouse:
        warehouse = profile.get("primary_warehouse") if profile else None
    selling_price_list = price_list or frappe.defaults.get_user_default("selling_price_list") or frappe.db.get_single_value("Selling Settings", "selling_price_list")
    args = {
        "doctype": "Sales Invoice",
        "item_code": item_code,
        "customer": customer,
        "company": company,
        "price_list": selling_price_list,
        "selling_price_list": selling_price_list,
        "transaction_date": posting_date or today(),
        "qty": qty or 1,
        "warehouse": warehouse,
        "conversion_rate": 1,
        "currency": currency or (frappe.get_cached_value("Company", company, "default_currency") if company else None),
    }
    try:
        details = get_item_details(args, for_validate=True, overwrite_warehouse=True)
    except Exception as exc:
        frappe.throw(str(exc))
    item_meta = frappe.db.get_value("Item", item_code, ["weight_per_unit", "weight_uom"], as_dict=True) if frappe.db.exists("Item", item_code) else {}
    return {
        "ok": True,
        "details": {
            "item_code": item_code,
            "description": details.get("description") or item_code,
            "uom": details.get("uom") or details.get("stock_uom"),
            "stock_uom": details.get("stock_uom"),
            "rate": float(details.get("price_list_rate") or details.get("rate") or 0),
            "price_list_rate": float(details.get("price_list_rate") or details.get("rate") or 0),
            "actual_qty": float(details.get("actual_qty") or 0),
            "warehouse": details.get("warehouse") or warehouse,
            "weight_per_unit": float(item_meta.get("weight_per_unit") or 0) if item_meta else 0,
            "weight_uom": item_meta.get("weight_uom") if item_meta else None,
        },
    }


@frappe.whitelist()
def sales_invoice_dashboard_list(
    search: str | None = None,
    status: str | None = None,
    customer: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    outstanding_only=None,
    page: int = 1,
    page_size: int = 20,
    order_by: str | None = None,
):
    """Paginated Sales Invoice list scoped to dealer."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can view Sales Invoices.", frappe.PermissionError)

    dealer = _dealer_profile_for_user(user)
    if not dealer or not dealer.get("company"):
        frappe.throw("No dealer profile/company mapped to user.", frappe.PermissionError)

    page = cint(page) or 1
    page_size = min(cint(page_size) or 20, 200)
    start = max((page - 1) * page_size, 0)

    outstanding_only = cint(outstanding_only or 0)

    conds = [["company", "=", dealer.get("company")]]
    if status and status.lower() != "all":
        conds.append(["status", "=", status])
    if customer:
        conds.append(["customer", "=", customer])
    if outstanding_only:
        conds.append(["outstanding_amount", ">", 0])
    if from_date:
        conds.append(["posting_date", ">=", from_date])
    if to_date:
        conds.append(["posting_date", "<=", to_date])
    if amount_min:
        conds.append(["grand_total", ">=", amount_min])
    if amount_max:
        conds.append(["grand_total", "<=", amount_max])

    or_filters = []
    if search:
        like = f"%{search.strip()}%"
        or_filters = [
            ["name", "like", like],
            ["customer_name", "like", like],
            ["customer", "like", like],
        ]

    allowed_order_by = {
        "posting_date": "posting_date",
        "grand_total": "grand_total",
        "outstanding_amount": "outstanding_amount",
        "due_date": "due_date",
        "modified": "modified",
    }
    direction = "desc"
    chosen = "posting_date"
    if order_by:
        parts = order_by.split()
        if parts and parts[0] in allowed_order_by:
            chosen = allowed_order_by[parts[0]]
        if len(parts) > 1 and parts[1].lower() in {"asc", "desc"}:
            direction = parts[1].lower()
    order_by_sql = f"{chosen} {direction}"

    base_fields = [
        "name",
        "posting_date",
        "due_date",
        "customer",
        "customer_name",
        "company",
        "currency",
        "grand_total",
        "rounded_total",
        "outstanding_amount",
        "status",
        "owner",
    ]

    rows = frappe.get_all(
        "Sales Invoice",
        filters=conds,
        or_filters=or_filters,
        fields=base_fields,
        order_by=order_by_sql,
        limit_start=start,
        limit_page_length=page_size,
        ignore_permissions=True,
    )
    total = frappe.db.count("Sales Invoice", filters=conds) if not or_filters else len(
        frappe.get_all(
            "Sales Invoice",
            filters=conds,
            or_filters=or_filters,
            fields=["name"],
            limit_start=0,
            limit_page_length=0,
            ignore_permissions=True,
        )
    )

    return {
        "ok": True,
        "page": page,
        "page_size": page_size,
        "total": total,
        "data": rows,
    }


def _dealer_company_filter(user: str):
    dealer = _dealer_profile_for_user(user)
    if not dealer or not dealer.get("company"):
        frappe.throw("Dealer profile not found for user.", frappe.PermissionError)
    return dealer.get("company")


@frappe.whitelist()
def sales_invoice_dashboard_kpis(from_date: str | None = None, to_date: str | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can view Sales Invoices.", frappe.PermissionError)
    company = _dealer_company_filter(user)

    date_clause = ""
    params = {"company": company}
    if from_date:
        date_clause += " and posting_date >= %(from_date)s"
        params["from_date"] = from_date
    if to_date:
        date_clause += " and posting_date <= %(to_date)s"
        params["to_date"] = to_date

    totals = frappe.db.sql(
        """
        select
            count(*) as total_invoices,
            coalesce(sum(grand_total),0) as total_sales,
            coalesce(sum(outstanding_amount),0) as total_outstanding,
            sum(case when status='Paid' then 1 else 0 end) as paid_count,
            sum(case when status='Overdue' then 1 else 0 end) as overdue_count
        from `tabSales Invoice`
        where company=%(company)s {date_clause}
        """.format(
            date_clause=date_clause
        ),
        params,
        as_dict=True,
    )[0]

    return {"ok": True, "kpis": totals}


@frappe.whitelist()
def sales_invoice_dashboard_status_breakdown(from_date: str | None = None, to_date: str | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can view Sales Invoices.", frappe.PermissionError)
    company = _dealer_company_filter(user)
    params = {"company": company}
    date_clause = ""
    if from_date:
        date_clause += " and posting_date >= %(from_date)s"
        params["from_date"] = from_date
    if to_date:
        date_clause += " and posting_date <= %(to_date)s"
        params["to_date"] = to_date
    rows = frappe.db.sql(
        """
        select status, count(*) as total
        from `tabSales Invoice`
        where company=%(company)s {date_clause}
        group by status
        order by total desc
        """.format(
            date_clause=date_clause
        ),
        params,
        as_dict=True,
    )
    return {"ok": True, "breakdown": rows}


@frappe.whitelist()
def sales_invoice_dashboard_trends(granularity: str = "month", months: int = 6, from_date: str | None = None, to_date: str | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can view Sales Invoices.", frappe.PermissionError)
    company = _dealer_company_filter(user)
    params = {"company": company, "months": months}
    date_clause = ""
    if from_date:
        date_clause += " and posting_date >= %(from_date)s"
        params["from_date"] = from_date
    if to_date:
        date_clause += " and posting_date <= %(to_date)s"
        params["to_date"] = to_date

    if granularity == "day":
        group_expr = "date(posting_date)"
        limit_clause = "order by date(posting_date) desc limit 90"
    else:
        group_expr = "date_format(posting_date, '%%Y-%%m-01')"
        limit_clause = "order by date_format(posting_date, '%%Y-%%m-01') desc limit %(months)s"

    rows = frappe.db.sql(
        f"""
        select {group_expr} as period, coalesce(sum(grand_total),0) as total
        from `tabSales Invoice`
        where company=%(company)s {date_clause}
        group by {group_expr}
        {limit_clause}
        """,
        params,
        as_dict=True,
    )
    return {"ok": True, "trends": rows}


@frappe.whitelist()
def sales_invoice_dashboard_top_customers(limit: int = 5, from_date: str | None = None, to_date: str | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can view Sales Invoices.", frappe.PermissionError)
    company = _dealer_company_filter(user)
    params = {"company": company, "limit": cint(limit) or 5}
    date_clause = ""
    if from_date:
        date_clause += " and posting_date >= %(from_date)s"
        params["from_date"] = from_date
    if to_date:
        date_clause += " and posting_date <= %(to_date)s"
        params["to_date"] = to_date

    rows = frappe.db.sql(
        """
        select customer, coalesce(sum(grand_total),0) as total, count(*) as invoices
        from `tabSales Invoice`
        where company=%(company)s {date_clause}
        group by customer
        order by total desc
        limit %(limit)s
        """.format(
            date_clause=date_clause
        ),
        params,
        as_dict=True,
    )
    return {"ok": True, "customers": rows}


@frappe.whitelist()
def sales_invoice_get(name: str):
    """Fetch a Sales Invoice for the dealer if it belongs to their company."""
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can view Sales Invoices.", frappe.PermissionError)
    company = _dealer_company_filter(user)
    if not name:
        frappe.throw("Sales Invoice name required")
    doc = frappe.get_doc("Sales Invoice", name)
    if doc.company != company:
        frappe.throw("Not permitted to view this Sales Invoice", frappe.PermissionError)
    return {"ok": True, "doc": doc.as_dict()}

@frappe.whitelist()
def sales_invoice_save(payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can save Sales Invoices.", frappe.PermissionError)
    data = _parse_json_payload(payload)
    if kwargs:
        data.update(kwargs)

    profile = _dealer_profile_for_user(user)
    if not profile:
        frappe.throw("Dealer Profile not found for logged-in user.", frappe.PermissionError)

    company = profile.get("company") or data.get("company")
    if not company:
        frappe.throw("Company is required.", frappe.ValidationError)
    default_wh = profile.get("primary_warehouse") or data.get("set_warehouse")
    if not default_wh:
        frappe.throw("Primary Warehouse is required on Dealer Profile.", frappe.ValidationError)

    name = data.get("name")
    if name:
        _assert_si_owner(name, user)
        doc = frappe.get_doc("Sales Invoice", name)
        if doc.docstatus != 0:
            frappe.throw("Only Draft Sales Invoices can be edited.")
    else:
        doc = frappe.new_doc("Sales Invoice")
        doc.owner = user

    doc.company = company
    doc.customer = data.get("customer")
    if not doc.customer:
        frappe.throw("Customer is required to create Sales Invoice.")

    doc.posting_date = data.get("posting_date") or today()
    doc.due_date = data.get("due_date") or doc.posting_date
    doc.currency = data.get("currency") or frappe.get_cached_value("Company", company, "default_currency")
    selling_price_list = data.get("selling_price_list") or frappe.defaults.get_user_default("selling_price_list") or frappe.db.get_single_value("Selling Settings", "selling_price_list")
    doc.selling_price_list = selling_price_list
    doc.update_stock = 1
    doc.set_warehouse = data.get("set_warehouse") or default_wh
    doc.customer_address = data.get("customer_address") or getattr(doc, "customer_address", None)
    doc.shipping_address_name = data.get("shipping_address_name") or getattr(doc, "shipping_address_name", None)
    doc.sales_person = data.get("sales_person") or getattr(doc, "sales_person", None)
    doc.tax_category = data.get("tax_category") or _default_tax_category(company)
    doc.taxes_and_charges = (
        data.get("taxes_and_charges")
        or data.get("taxes_and_charges_template")
        or _default_sales_tax_template(company, doc.tax_category)
    )

    doc.items = []
    items = data.get("items") or []
    if not items:
        frappe.throw("Add at least one item.", frappe.ValidationError)
    for row in items:
        item_code = row.get("item_code")
        qty = flt(row.get("qty") or 0)
        if not item_code:
            frappe.throw("Item Code is mandatory for each row.", frappe.ValidationError)
        if qty <= 0:
            frappe.throw(f"Quantity for item {item_code} must be greater than zero.", frappe.ValidationError)
        wh = row.get("warehouse") or doc.set_warehouse or default_wh
        doc.append(
            "items",
            {
                "item_code": item_code,
                "qty": qty,
                "uom": row.get("uom"),
                "rate": row.get("rate"),
                "price_list_rate": row.get("price_list_rate"),
                "warehouse": wh,
                "description": row.get("description"),
            },
        )

    if "taxes" in data:
        doc.taxes = []
        for tx in data.get("taxes") or []:
            doc.append("taxes", tx)

    try:
        doc.set_price_list_and_item_details()
    except Exception:
        # fall back to manual calculation in case method is unavailable
        pass

    doc.set_missing_values()
    doc.calculate_taxes_and_totals()

    if name:
        doc.save(ignore_permissions=True)
    else:
        doc.insert(ignore_permissions=True)
    doc.reload()

    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_si(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def sales_invoice_submit(name: str, advance_amount: float | None = None, mode_of_payment: str | None = None, payment_date: str | None = None):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can submit Sales Invoices.", frappe.PermissionError)
    _assert_si_owner(name, user)
    doc = frappe.get_doc("Sales Invoice", name)
    if doc.docstatus != 0:
        frappe.throw("Only Draft Sales Invoices can be submitted.")

    doc.submit()
    doc.reload()

    payment_entry = None
    advance = flt(advance_amount or 0)
    if advance > 0:
        pe = get_payment_entry("Sales Invoice", name)
        if mode_of_payment:
            pe.mode_of_payment = mode_of_payment
        if payment_date:
            pe.posting_date = payment_date
        pe.paid_amount = advance
        pe.received_amount = advance
        if pe.references:
            for ref in pe.references:
                ref.allocated_amount = min(advance, flt(ref.get("outstanding_amount") or ref.get("total_amount") or advance))
        pe.insert(ignore_permissions=True)
        pe.submit()
        payment_entry = pe.name

    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_si(doc),
        "editable": False,
        "payment_entry": payment_entry,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def payment_entry_from_pi(pi_name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can create Payments from Purchase Invoices.", frappe.PermissionError)
    _assert_pi_owner(pi_name, user)
    pe = get_payment_entry("Purchase Invoice", pi_name)
    pe.insert(ignore_permissions=True)
    return {"ok": True, "name": pe.name}


# --- Payment Entry (slice 4) ---


def _hydrate_pe(doc):
    return {
        "name": doc.name,
        "doctype": doc.doctype,
        "owner": doc.owner,
        "status": doc.status,
        "workflow_state": getattr(doc, "workflow_state", None),
        "docstatus": doc.docstatus,
        "posting_date": getattr(doc, "posting_date", None),
        "party_type": getattr(doc, "party_type", None),
        "party": getattr(doc, "party", None),
        "payment_type": getattr(doc, "payment_type", None),
        "paid_amount": float(getattr(doc, "paid_amount", 0) or 0),
        "received_amount": float(getattr(doc, "received_amount", 0) or 0),
        "company": doc.company,
        "mode_of_payment": getattr(doc, "mode_of_payment", None),
        "reference_no": getattr(doc, "reference_no", None),
        "reference_date": getattr(doc, "reference_date", None),
        "references": [
            {
                "name": ref.name,
                "reference_doctype": ref.reference_doctype,
                "reference_name": ref.reference_name,
                "due_date": getattr(ref, "due_date", None),
                "total_amount": float(getattr(ref, "total_amount", 0) or 0),
                "outstanding_amount": float(getattr(ref, "outstanding_amount", 0) or 0),
                "allocated_amount": float(getattr(ref, "allocated_amount", 0) or 0),
            }
            for ref in getattr(doc, "references", [])
        ],
    }


@frappe.whitelist()
def payment_entry_meta():
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Payments.", frappe.PermissionError)
    return {
        "ok": True,
        "meta": _get_meta("Payment Entry"),
        "ref_meta": _get_meta("Payment Entry Reference"),
    }


@frappe.whitelist()
def payment_entry_list(
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    status: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Payments.", frappe.PermissionError)
    start = max(0, (int(page) - 1) * int(page_size))
    filters = {}
    if status and status.lower() != "all":
        filters["status"] = status
    if from_date:
        filters["posting_date"] = [">=", from_date]
    if to_date:
        if "posting_date" in filters and isinstance(filters["posting_date"], list) and filters["posting_date"][0] == ">=":
            filters["posting_date"] = ["between", [filters["posting_date"][1], to_date]]
        else:
            filters["posting_date"] = ["<=", to_date]
    pe_meta = frappe.get_meta("Payment Entry")
    fields = ["name", "status", "posting_date", "party", "payment_type", "paid_amount", "company"]
    if pe_meta.has_field("workflow_state"):
        fields.insert(2, "workflow_state")
    common = dict(filters=filters, fields=fields, start=start, page_length=page_size, ignore_permissions=True, order_by="modified desc")
    if search:
        common["or_filters"] = [["name", "like", f"%{search}%"], ["party", "like", f"%{search}%"]]
    data = frappe.get_list("Payment Entry", **common)
    total_rows = frappe.get_all(
        "Payment Entry",
        filters=filters,
        fields=["count(*) as total"],
        ignore_permissions=True,
        limit=1,
    )
    total = int(total_rows[0].get("total") or 0) if total_rows else 0
    status_counts_raw = frappe.get_all(
        "Payment Entry",
        filters=filters,
        fields=["status", "count(*) as total"],
        group_by="status",
        order_by="total desc",
        ignore_permissions=True,
    )
    status_counts = [{"status": s.get("status") or "Unknown", "total": int(s.get("total") or 0)} for s in status_counts_raw]
    monthly = frappe.db.sql(
        """
        select date_format(posting_date, '%%Y-%%m') as ym,
               date_format(posting_date, '%%b %%Y') as month_label,
               count(*) as total
        from `tabPayment Entry`
        group by ym
        order by ym desc
        limit 6
        """,
        as_dict=True,
    )
    max_status = max([c.get("total") or 0 for c in status_counts], default=0)
    max_monthly = max([m.get("total") or 0 for m in monthly], default=0)
    totals = {
        "total": total,
        "draft": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "draft"),
        "submitted": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "submitted"),
        "cancelled": sum((c.get("total") or 0) for c in status_counts if str(c.get("status", "")).lower() == "cancelled"),
    }
    return {
        "ok": True,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "status_counts": status_counts,
        "monthly": [{"month": m.get("ym"), "month_label": m.get("month_label") or m.get("ym"), "total": int(m.get("total") or 0)} for m in monthly],
        "max_status": max_status,
        "max_monthly": max_monthly,
        "totals": totals,
    }


@frappe.whitelist()
def payment_entry_detail(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Payments.", frappe.PermissionError)
    _assert_pe_owner(name, user)
    doc = frappe.get_doc("Payment Entry", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pe(doc),
        "editable": doc.docstatus == 0,
        "meta": _get_meta("Payment Entry"),
        "ref_meta": _get_meta("Payment Entry Reference"),
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def payment_entry_save(payload: dict | str | None = None, **kwargs):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can save Payments.", frappe.PermissionError)
    if isinstance(payload, str):
        data = frappe.parse_json(payload) or {}
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        data = {}
    if kwargs:
        data.update(kwargs)

    name = data.get("name")
    if name:
        _assert_pe_owner(name, user)
        doc = frappe.get_doc("Payment Entry", name)
        if doc.docstatus != 0:
            frappe.throw("Only Draft Payments can be edited.")
    else:
        doc = frappe.new_doc("Payment Entry")
        doc.owner = user

    for key, value in data.items():
        if key in {"references", "name"}:
            continue
        try:
            doc.set(key, value)
        except Exception:
            continue

    doc.references = []
    for ref in data.get("references") or []:
        doc.append("references", ref)

    if name:
        doc.save(ignore_permissions=True)
    else:
        doc.insert(ignore_permissions=True)

    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pe(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def payment_entry_submit(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can submit Payments.", frappe.PermissionError)
    _assert_pe_owner(name, user)
    doc = frappe.get_doc("Payment Entry", name)
    if doc.docstatus != 0:
        frappe.throw("Only Draft Payments can be submitted.")
    doc.submit()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pe(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def payment_entry_cancel(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can cancel Payments.", frappe.PermissionError)
    _assert_pe_owner(name, user)
    doc = frappe.get_doc("Payment Entry", name)
    if doc.docstatus != 1:
        frappe.throw("Only Submitted Payments can be cancelled.")
    doc.cancel()
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pe(doc),
        "editable": False,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }


@frappe.whitelist()
def payment_entry_transitions(name: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can access Payments.", frappe.PermissionError)
    _assert_pe_owner(name, user)
    doc = frappe.get_doc("Payment Entry", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    return {"ok": True, "transitions": transitions or [], "workflow_warning": wf_warning}


@frappe.whitelist()
def payment_entry_action(name: str, action: str):
    user = _require_user()
    if "ALIS Dealer" not in _user_roles(user):
        frappe.throw("Only dealers can perform actions on Payments.", frappe.PermissionError)
    _assert_pe_owner(name, user)
    doc = frappe.get_doc("Payment Entry", name)
    transitions, wf_warning = _safe_transitions(doc, user)
    allowed = [t.get("action") for t in transitions] if transitions else []
    if not allowed or action not in allowed:
        frappe.throw(f"Action '{action}' is not permitted by workflow. Allowed: {', '.join(allowed) if allowed else 'None'}", frappe.PermissionError)
    apply_workflow(doc, action)
    doc.reload()
    transitions, wf_warning = _safe_transitions(doc, user)
    actions = [t.get("action") for t in transitions] if transitions else []
    return {
        "ok": True,
        "doc": _hydrate_pe(doc),
        "editable": doc.docstatus == 0,
        "actions": actions,
        "transitions": transitions,
        "workflow_state": getattr(doc, "workflow_state", None),
        "workflow_warning": wf_warning,
    }
