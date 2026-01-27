app_name = "alisapp"
app_title = "Alisapp"
app_publisher = "inx"
app_description = "inx"
app_email = "inx@inxeoz.com"
app_license = "mit"

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "alisapp",
# 		"logo": "/assets/alisapp/logo.png",
# 		"title": "Alisapp",
# 		"route": "/alisapp",
# 		"has_permission": "alisapp.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/alisapp/css/alisapp.css"
# app_include_js = "/assets/alisapp/js/alisapp.js"

# include js, css files in header of web template
# web_include_css = "/assets/alisapp/css/alisapp.css"
# web_include_js = "/assets/alisapp/js/alisapp.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "alisapp/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "alisapp/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "alisapp.utils.jinja_methods",
# 	"filters": "alisapp.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "alisapp.install.before_install"
# after_install = "alisapp.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "alisapp.uninstall.before_uninstall"
# after_uninstall = "alisapp.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "alisapp.utils.before_app_install"
# after_app_install = "alisapp.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "alisapp.utils.before_app_uninstall"
# after_app_uninstall = "alisapp.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "alisapp.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"alisapp.tasks.all"
# 	],
# 	"daily": [
# 		"alisapp.tasks.daily"
# 	],
# 	"hourly": [
# 		"alisapp.tasks.hourly"
# 	],
# 	"weekly": [
# 		"alisapp.tasks.weekly"
# 	],
# 	"monthly": [
# 		"alisapp.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "alisapp.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "alisapp.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "alisapp.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["alisapp.utils.before_request"]
# after_request = ["alisapp.utils.after_request"]

# Job Events
# ----------
# before_job = ["alisapp.utils.before_job"]
# after_job = ["alisapp.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"alisapp.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }


# ==========================================================
# FIXTURES — EXPORT EVERYTHING FOR ALIS-APP
# ==========================================================

fixtures = [
	# ------------------------------------------------------
	# CUSTOMIZATION
	# ------------------------------------------------------
	{
		"dt": "Custom Field",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Property Setter",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	# ------------------------------------------------------
	# SCRIPTS
	# ------------------------------------------------------
	{
		"dt": "Client Script",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Server Script",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	# ------------------------------------------------------
	# WORKFLOW
	# ------------------------------------------------------
	# ------------------------------------------------------
	# WORKFLOW (NO module FIELD!)
	# ------------------------------------------------------
	{
		"dt": "Workflow",
		"filters": [
			[
				"document_type",
				"in",
				[
					"Weapon Type Master",
					"District",
					"ALIS Citizen",
					"Tehsil",
					"Police Station",
					"Purpose Master",
					"Officer Posting",
					"ALIS Document",
					"Licence Conditions Master",
					"ALIS Checklist",
					"ALIS Timeline",
					"Arms Licence Application",
				],
			]
		],
	},
	{
		"dt": "Workflow State",
	},
	{
		"dt": "Workflow Action Master",
	},
	# ------------------------------------------------------
	# ROLES & PERMISSIONS
	# ------------------------------------------------------
	{
		"dt": "Role",
		"filters": [["name", "like", "ALIS%"]],
	},
	{
		"dt": "Custom DocPerm",
		"filters": [
			[
				"parent",
				"in",
				[
					"Weapon Type Master",
					"District",
					"ALIS Citizen",
					"Tehsil",
					"Police Station",
					"Purpose Master",
					"Officer Posting",
					"ALIS Document",
					"Licence Conditions Master",
					"ALIS Checklist",
					"ALIS Timeline",
					"Arms Licence Application",
				],
			]
		],
	},
	# ------------------------------------------------------
	# DASHBOARDS & UI
	# ------------------------------------------------------
	{
		"dt": "Dashboard",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Dashboard Chart",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Dashboard Chart Source",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Number Card",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	# ------------------------------------------------------
	# NOTIFICATIONS / AUTOMATION
	# ------------------------------------------------------
	{
		"dt": "Notification",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	# ------------------------------------------------------
	# MASTER DATA (EXPORT ALL RECORDS)
	# ------------------------------------------------------
	{"dt": "Weapon Type Master"},
	{"dt": "District"},
	{"dt": "Tehsil"},
	{"dt": "Police Station"},
	{"dt": "Purpose Master"},
	{"dt": "Licence Conditions Master"},
	{"dt": "ALIS Checklist"},
	# ------------------------------------------------------
	# BUSINESS / TRANSACTION DATA
	# ------------------------------------------------------
	{
		"dt": "ALIS Citizen",
		"filters": [["is_active", "=", 1]],
	},
	{
		"dt": "Arms Licence Application",
		"filters": [["docstatus", "<", 2]],
	},
	{"dt": "Officer Posting"},
	{"dt": "ALIS Document"},
	{"dt": "ALIS Timeline"},
	{
		"dt": "Web Page",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Workspace",
		"filters": [["module", "=", "ALIS-APP"]],
	},
	{
		"dt": "Print Format",
		"filters": [["module", "=", "ALIS-APP"]],
	},
]
