"""Keep ``evaluate_business_rules``, ``fulfilment_gap`` and ``export_data_to_file`` disabled in FAC until an administrator enables them.

FAC (Frappe Assistant Core) treats a tool with no ``FAC Tool Configuration`` row as
enabled for every user, and its own migrate hook creates a missing row with
``enabled = 1``. This module creates the row first, with ``enabled = 0``, so the tool
is hidden from ``tools/list`` and refused by ``tools/call``.

It only writes a data row through FAC's own DocType, as FAC's admin tools do. FAC code
is not changed. It never edits an existing row, so an administrator's later choice
(enable, role restrictions) survives every migrate.

It runs from ``before_migrate`` (before FAC's ``after_migrate`` sync, on every migrate)
and ``after_install``. A one-time patch is not enough: ``bench install-app`` marks all
patches as already run, so a patch would not run on a fresh install, and the next
migrate would then let FAC create an enabled row.

This is the second of two layers. The tool also refuses to run unless the site enables
it (see ``EvaluateBusinessRules._is_enabled``), because FAC fails open when its
configuration cannot be read: a missing table or a failed query leaves every tool
enabled.
"""

import frappe

from erp_intelligence.services.business_rules import constants as c

# Defined here, not imported from the tool: the tool module imports FAC, and a migrate
# hook must not fail on import when FAC is absent. A test keeps the two names equal.
TOOL_NAME = "evaluate_business_rules"
FAC_DOCTYPE = "FAC Tool Configuration"
TOOL_MODULE_PATH = "erp_intelligence.tools.evaluate_business_rules.EvaluateBusinessRules"
DESCRIPTION = (
    "Evaluate Business Rules for a DocType and operation. Read-only. "
    "Disabled until an administrator enables it."
)
# Further tools that ship disabled. A test keeps these names equal to the tools' own.
GAP_TOOL_NAME = "fulfilment_gap"
GAP_TOOL_MODULE_PATH = "erp_intelligence.tools.fulfilment_gap.FulfilmentGap"
GAP_DESCRIPTION = (
    "Net requirement of open Sales Orders against stock. Read-only. "
    "Disabled until an administrator enables it."
)
EXPORT_TOOL_NAME = "export_data_to_file"
EXPORT_TOOL_MODULE_PATH = "erp_intelligence.tools.export_data_to_file.ExportDataToFile"
EXPORT_DESCRIPTION = (
    "Save supplied records as a private CSV, XLSX, DOCX or PDF file and return its "
    "download link. Creates only a File record. Disabled until an administrator enables it."
)
RECORDS_EXPORT_TOOL_NAME = "export_records"
RECORDS_EXPORT_TOOL_MODULE_PATH = "erp_intelligence.tools.export_records.ExportRecords"
RECORDS_EXPORT_DESCRIPTION = (
    "Count, sample or export records on the server to a private CSV or XLSX file. "
    "Creates only File records. Disabled until an administrator enables it."
)

CREATED = "created"
EXISTS = "exists"
SKIPPED = "skipped"
FAILED = "failed"


def ensure_disabled_tool_configuration(tool_name: str = TOOL_NAME) -> str:
    """Create a disabled FAC Tool Configuration for ``tool_name`` if none exists.

    Written for ``evaluate_business_rules``; ``ensure_disabled_gap_tool_configuration``
    does the same for ``fulfilment_gap``.

    Returns ``created``, ``exists`` (left untouched), ``skipped`` (FAC is not
    installed on the site) or ``failed``. It never raises, so it cannot abort a
    migrate; the tool's own switch keeps it off in every case.
    """
    return _ensure_disabled_row(tool_name, TOOL_MODULE_PATH, DESCRIPTION)


def _ensure_disabled_row(
    tool_name: str, module_path: str, description: str, category: str = "read_only"
) -> str:
    try:
        if not frappe.db.table_exists(FAC_DOCTYPE):
            return SKIPPED
        if frappe.db.exists(FAC_DOCTYPE, tool_name):
            return EXISTS

        config = frappe.new_doc(FAC_DOCTYPE)
        config.tool_name = tool_name
        config.plugin_name = "custom_tools"
        config.description = description
        config.enabled = 0
        # FAC's detector cannot tell what these tools do, so the category is set by hand.
        config.tool_category = category
        config.auto_detected_category = category
        config.category_override = 1
        config.role_access_mode = "Allow All"
        config.source_app = "erp_intelligence"
        config.module_path = module_path
        config.flags.ignore_permissions = True
        config.insert()
        return CREATED
    except Exception:  # noqa: BLE001 - never abort a migrate or an install
        frappe.logger(c.LOGGER_NAME).error(
            "Could not create the disabled %s row for %s", FAC_DOCTYPE, tool_name, exc_info=True
        )
        return FAILED


def ensure_disabled_gap_tool_configuration() -> str:
    """Same as ``ensure_disabled_tool_configuration`` for the ``fulfilment_gap`` tool."""
    return _ensure_disabled_row(GAP_TOOL_NAME, GAP_TOOL_MODULE_PATH, GAP_DESCRIPTION)


def ensure_disabled_export_tool_configuration() -> str:
    """Same for ``export_data_to_file``. It creates File records, so its category is write."""
    return _ensure_disabled_row(
        EXPORT_TOOL_NAME, EXPORT_TOOL_MODULE_PATH, EXPORT_DESCRIPTION, category="write"
    )


def ensure_disabled_records_export_tool_configuration() -> str:
    """Same for ``export_records``. It creates File records, so its category is write."""
    return _ensure_disabled_row(
        RECORDS_EXPORT_TOOL_NAME,
        RECORDS_EXPORT_TOOL_MODULE_PATH,
        RECORDS_EXPORT_DESCRIPTION,
        category="write",
    )


def before_migrate() -> None:
    """Hook: runs before patches and before every app's ``after_migrate`` hooks."""
    ensure_disabled_tool_configuration()
    ensure_disabled_gap_tool_configuration()
    ensure_disabled_export_tool_configuration()
    ensure_disabled_records_export_tool_configuration()


def after_install() -> None:
    """Hook: runs after ``bench install-app erp_intelligence``."""
    ensure_disabled_tool_configuration()
    ensure_disabled_gap_tool_configuration()
    ensure_disabled_export_tool_configuration()
    ensure_disabled_records_export_tool_configuration()
