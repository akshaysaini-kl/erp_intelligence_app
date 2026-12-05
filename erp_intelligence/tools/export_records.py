"""MCP tool: count, sample and export ERP records on the server.

The rows never pass through the agent: ``count`` returns numbers only, ``sample`` a few
rows, and ``export`` reads every matching row on the server, writes a private CSV or
XLSX File and returns its link. See ``services.record_export_service``.

It is off by default, with the same two layers as ``export_data_to_file`` (see
``_is_enabled`` and ``utils.fac_tool_configuration``).
"""

from collections.abc import Mapping
from typing import Any

import frappe
from frappe import _
from frappe_assistant_core.core.base_tool import BaseTool

from erp_intelligence.services.file_export_service import MAX_FILE_NAME_LENGTH, MAX_TITLE_LENGTH
from erp_intelligence.services.record_export_service import (
    AGGREGATE_OPERATIONS,
    DEFAULT_SAMPLE_SIZE,
    FILE_FORMATS,
    MAX_AGGREGATIONS,
    MAX_COMPUTED_COLUMNS,
    MAX_GROUP_BY,
    MAX_ROW_CONDITIONS,
    MAX_SAMPLE_SIZE,
    MAX_SORT_COLUMNS,
    MODES,
    RecordExportService,
)
from erp_intelligence.services.record_query_service import (
    COMPUTED_OPERATIONS,
    JOIN_TYPES,
    MAX_HAVING,
    MAX_JOIN_ON,
    MAX_JOINS,
    PERIODS,
)
from erp_intelligence.utils.constants import LIMIT_DEFINITIONS

TOOL_NAME = "export_records"

_ROWS = LIMIT_DEFINITIONS["records_export_rows"].default
_SYNC_ROWS = LIMIT_DEFINITIONS["records_export_sync_rows"].default
_RETENTION = LIMIT_DEFINITIONS["records_export_retention_days"].default

_DESCRIPTION = f"""Count, sample or export ERP records on the server. Rows are read and written on the server and never pass through the conversation, so this is the tool for large lists and for files.

DEFAULT ORDER FOR EVERY LIST REQUEST
1. mode "count": returns document_count and row_count only, no rows.
2. Small result: read the rows with the normal read tools and answer in chat.
3. Large result, or the user asks for a file: mode "sample" (5 rows, exactly the columns of the file), check the columns, then mode "export" with the same arguments plus file_name and file_format. Give the user download_url and total_records.
Use aggregation tools instead when only totals are needed.

WHAT TO SEND
- doctype: a top-level DocType, for example Sales Order. filters: list of {{field, operator, value}} on it.
- fields: its fields to output, for example ["name", "customer_name", "po_no"].
- child_table (optional): fieldname of one of its tables, for example "items". One output row is then one child row; the document fields are repeated on each row. child_fields: fields of that table. child_filters: filters on it.
- row_conditions (optional): compare two fields of the same row, for example {{"field": "qty", "operator": ">", "compare_to": "delivered_qty"}} for lines still pending. Empty numbers count as 0.
- computed_columns (optional): {{"name": "pending_qty", "operation": "subtract", "fields": ["qty", "delivered_qty"], "header": "Pending Qty"}}.
- columns (optional): output columns to keep, in order. A child field whose name is also a document field is named <child_table>.<field>. sort: list of {{column, direction}}, applied to the file.
- group_by and aggregations (optional): one output row per group instead of one per record, for rankings and totals of any length. group_by: columns from fields/child_fields. aggregations: {{"name", "operation" (sum, count, count_distinct, avg, min, max), "field" (a column from fields, child_fields or computed_columns; not needed for count), "header"}}. Output columns are then group_by plus the aggregation names; sort and columns use those names. limit: keep only the first N rows after sort (top N). Example, quantity sold per item in November: doctype "Sales Invoice", filters docstatus = 1, is_return = 0, posting_date between, fields ["name"], child_table "items", child_fields ["item_code", "item_name", "stock_qty", "base_net_amount"], group_by ["item_code", "item_name"], aggregations [{{"name": "qty", "operation": "sum", "field": "stock_qty"}}, {{"name": "amount", "operation": "sum", "field": "base_net_amount"}}, {{"name": "invoices", "operation": "count_distinct", "field": "name"}}], sort [{{"column": "qty", "direction": "desc"}}], limit 500. With grouping, sample returns the first rows of the sorted result and group_count; count returns group_count.

ACROSS DOCTYPES: joins (one SQL query on the server; any size)
Add "joins" (a list, may be empty) to query several DocTypes at once. Then refer to fields as "alias.field" everywhere (fields, filters, group_by, aggregations, computed_columns, row_conditions); base DocType fields need no alias. child_table/child_fields/child_filters are not used: join the child table instead.
- {{"alias": "items", "child_table": "items"}}: rows of a child table of the base (or of "from": another alias). Inner join by default.
- {{"alias": "item", "from": "items", "link_field": "item_code"}}: the DocType a Link field points to (Item). Left join by default.
- {{"alias": "price", "doctype": "Item Price", "on": [{{"field": "item_code", "equals": "items.item_code"}}], "filters": [{{"field": "price_list", "operator": "=", "value": "Myntra"}}]}}: any DocType matched on fields (up to {MAX_JOIN_ON} pairs), with its own filters. Left join by default; "type": "inner" keeps only matched rows. A lookup with several matching rows repeats the row; filter it to one (for example price_list and selling).
- Each DocType can appear once per query; at most {MAX_JOINS} joins. Permissions of every DocType apply; rows the user may not read are never joined.
- fields entries: "items.item_code" or {{"field": "items.item_code", "as": "code", "header": "Code"}}. group_by entries also take "period": day, week, month, quarter or year for a Date field. computed_columns: add, subtract, multiply, divide. having: [{{"column": "qty", "operator": ">", "value": 100}}] filters groups. With grouping leave out fields: the output is group_by + aggregations.
- Example, top items sold in November with Myntra price: doctype "Sales Invoice", filters docstatus = 1, is_return = 0, posting_date between; joins [items child_table, price doctype join above]; group_by ["items.item_code", "items.item_name", "price.price_list_rate"]; aggregations [{{"name": "qty", "operation": "sum", "field": "items.stock_qty"}}, {{"name": "amount", "operation": "sum", "field": "items.base_net_amount"}}]; sort qty desc; limit 500.
- sample returns the first rows of the file in sort order plus row_count or group_count, so no separate count call is needed.

LIMITS
At most {_ROWS:,} rows per file by default. Above {_SYNC_ROWS:,} rows the export runs in the background: the result has status "queued" and a job_id; call mode "status" with job_id until status is "completed", then give download_url.

RESULT
The file is a private xlsx or csv owned by the signed-in user: it opens only for that user while logged in to the ERP. It is deleted after {_RETENTION} days. Report total_records so the user can check the file. On an error, tell the user the reason; do not repeat the same request unchanged."""

_FILTER = {
    "type": "object",
    "properties": {
        "field": {"type": "string"},
        "operator": {
            "type": "string",
            "enum": ["=", "!=", ">", ">=", "<", "<=", "in", "not in", "between", "like", "not like", "is"],
        },
        "value": {},
    },
    "required": ["field", "operator", "value"],
    "additionalProperties": False,
}
_NAMES = {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "minLength": 1}}
_COLUMN = {
    "anyOf": [
        {"type": "string", "minLength": 1},
        {
            "type": "object",
            "properties": {"field": {"type": "string"}, "as": {"type": "string"}, "header": {"type": "string"}},
            "required": ["field"],
            "additionalProperties": False,
        },
    ]
}


class ExportRecords(BaseTool):
    """Count, sample or export records, with an optional child table, on the server."""

    _ARGUMENTS = frozenset(
        {
            "mode",
            "doctype",
            "filters",
            "fields",
            "child_table",
            "child_fields",
            "child_filters",
            "row_conditions",
            "computed_columns",
            "columns",
            "sort",
            "joins",
            "having",
            "group_by",
            "aggregations",
            "limit",
            "sample_size",
            "file_name",
            "file_format",
            "title",
            "job_id",
            "user",
        }
    )

    def __init__(self) -> None:
        super().__init__()
        self.name = TOOL_NAME
        self.description = _DESCRIPTION
        self.category = "ERP Intelligence"
        self.source_app = "erp_intelligence"
        # Read permissions are checked per DocType and field by the service.
        self.requires_permission = None
        self.dependencies = ["openpyxl"]
        self.default_config = {"enabled": False}
        self.inputSchema = {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": list(MODES),
                    "description": "count: numbers only. sample: a few rows. export: write the file. status: state of a background export.",
                },
                "doctype": {"type": "string", "minLength": 1, "description": "Top-level DocType, for example Sales Order."},
                "filters": {"type": "array", "items": _FILTER, "description": "Filters on the DocType."},
                "fields": {
                    "type": "array",
                    "minItems": 1,
                    "items": _COLUMN,
                    "description": "Fields to output. With joins: alias.field, or {field, as, header}.",
                },
                "child_table": {"type": "string", "minLength": 1, "description": "Fieldname of a table of the DocType, for example items."},
                "child_fields": {**_NAMES, "description": "Fields of the child table to output."},
                "child_filters": {"type": "array", "items": _FILTER, "description": "Filters on the child table."},
                "row_conditions": {
                    "type": "array",
                    "maxItems": MAX_ROW_CONDITIONS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "operator": {"type": "string", "enum": ["=", "!=", ">", ">=", "<", "<="]},
                            "compare_to": {"type": "string"},
                        },
                        "required": ["field", "operator", "compare_to"],
                        "additionalProperties": False,
                    },
                    "description": "Keep rows where one field compares to another field of the same row.",
                },
                "computed_columns": {
                    "type": "array",
                    "maxItems": MAX_COMPUTED_COLUMNS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "operation": {"type": "string", "enum": list(COMPUTED_OPERATIONS)},
                            "fields": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "string"}},
                            "header": {"type": "string"},
                        },
                        "required": ["name", "operation", "fields"],
                        "additionalProperties": False,
                    },
                    "description": "Number columns calculated from two number fields of the row.",
                },
                "columns": {**_NAMES, "description": "Output columns to keep, in this order."},
                "sort": {
                    "type": "array",
                    "maxItems": MAX_SORT_COLUMNS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "direction": {"type": "string", "enum": ["asc", "desc"]},
                        },
                        "required": ["column", "direction"],
                        "additionalProperties": False,
                    },
                    "description": "Sort of the exported file, by output column.",
                },
                "joins": {
                    "type": "array",
                    "maxItems": MAX_JOINS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "alias": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,29}$"},
                            "from": {"type": "string"},
                            "child_table": {"type": "string"},
                            "link_field": {"type": "string"},
                            "doctype": {"type": "string"},
                            "on": {
                                "type": "array",
                                "maxItems": MAX_JOIN_ON,
                                "items": {
                                    "type": "object",
                                    "properties": {"field": {"type": "string"}, "equals": {"type": "string"}},
                                    "required": ["field", "equals"],
                                    "additionalProperties": False,
                                },
                            },
                            "filters": {"type": "array", "items": _FILTER},
                            "type": {"type": "string", "enum": list(JOIN_TYPES)},
                        },
                        "required": ["alias"],
                        "additionalProperties": False,
                    },
                    "description": "Other DocTypes in the same query: child_table, link_field, or doctype with on. Fields are then alias.field.",
                },
                "having": {
                    "type": "array",
                    "maxItems": MAX_HAVING,
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "operator": {"type": "string", "enum": ["=", "!=", ">", ">=", "<", "<="]},
                            "value": {},
                        },
                        "required": ["column", "operator", "value"],
                        "additionalProperties": False,
                    },
                    "description": "With joins and grouping: keep groups where an output column compares to a value.",
                },
                "group_by": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_GROUP_BY,
                    "items": {
                        "anyOf": [
                            {"type": "string", "minLength": 1},
                            {
                                "type": "object",
                                "properties": {
                                    "field": {"type": "string"},
                                    "as": {"type": "string"},
                                    "header": {"type": "string"},
                                    "period": {"type": "string", "enum": list(PERIODS)},
                                },
                                "required": ["field"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                    "description": "One output row per distinct value of these columns. With joins: alias.field, optionally with period.",
                },
                "aggregations": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_AGGREGATIONS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "operation": {"type": "string", "enum": list(AGGREGATE_OPERATIONS)},
                            "field": {"type": "string"},
                            "header": {"type": "string"},
                        },
                        "required": ["name", "operation"],
                        "additionalProperties": False,
                    },
                    "description": "Values per group. field is a column from fields, child_fields or computed_columns; count needs none.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Keep only the first N output rows after sort (top N).",
                },
                "sample_size": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_SAMPLE_SIZE,
                    "description": f"Rows returned by mode sample. Default {DEFAULT_SAMPLE_SIZE}.",
                },
                "file_name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_FILE_NAME_LENGTH,
                    "description": "Export only. Letters, digits, _ and -, no extension.",
                },
                "file_format": {"type": "string", "enum": list(FILE_FORMATS), "description": "Export only. Default xlsx."},
                "title": {"type": "string", "minLength": 1, "maxLength": MAX_TITLE_LENGTH, "description": "Sheet name."},
                "job_id": {"type": "string", "minLength": 1, "description": "Status only: the job_id of a queued export."},
                "user": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional assertion of the authenticated Frappe user. It must match the current session user.",
                },
            },
            "required": ["mode"],
            "additionalProperties": False,
        }

    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._is_enabled():
            frappe.throw(_("This tool is not enabled on this site."), frappe.PermissionError)
        if not isinstance(arguments, Mapping):
            frappe.throw(_("Tool arguments must be an object"), frappe.ValidationError)
        unknown = set(arguments) - self._ARGUMENTS
        if unknown:
            frappe.throw(
                _("Unsupported arguments: {0}").format(", ".join(sorted(str(k) for k in unknown))),
                frappe.ValidationError,
            )
        if "mode" not in arguments:
            frappe.throw(_("Missing required argument: mode"), frappe.ValidationError)
        if arguments.get("mode") != "status" and "doctype" not in arguments:
            frappe.throw(_("Missing required argument: doctype"), frappe.ValidationError)
        asserted = arguments.get("user")
        if asserted is not None and asserted != frappe.session.user:
            frappe.throw(
                _("The user can only be asserted as the authenticated session user."),
                frappe.PermissionError,
            )
        if frappe.session.user == "Guest":
            frappe.throw(_("An authenticated user is required."), frappe.PermissionError)
        request = {key: value for key, value in arguments.items() if key != "user"}
        return RecordExportService.run(request)

    def _is_enabled(self) -> bool:
        """True only when ``"assistant_tools": {"export_records": {"enabled": true}}`` is set."""
        try:
            self.clear_config_cache()
            return self.get_config().get("enabled") is True
        except Exception:  # noqa: BLE001
            return False
