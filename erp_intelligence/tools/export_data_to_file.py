"""MCP tool that turns data the agent already has into a downloadable file.

The agent passes the records it received from other tools. The tool writes them as CSV,
XLSX, DOCX or PDF, saves the result as a private File owned by the current user and
returns the download link. It never reads ERP data and never changes business data; the
only thing it creates is that File record.

It is off by default, with the same two layers as ``fulfilment_gap`` (see ``_is_enabled``
and ``utils.fac_tool_configuration``).
"""

from collections.abc import Mapping
from typing import Any

import frappe
from frappe import _
from frappe_assistant_core.core.base_tool import BaseTool

from erp_intelligence.services.file_export_service import (
    MAX_FILE_NAME_LENGTH,
    MAX_TITLE_LENGTH,
    SUPPORTED_FORMATS,
    FileExportService,
)
from erp_intelligence.utils.constants import LIMIT_DEFINITIONS

TOOL_NAME = "export_data_to_file"

# Default limits, quoted in the description. A site can change them within the ceilings.
_RECORDS = LIMIT_DEFINITIONS["export_records"].default
_DOCUMENT_RECORDS = LIMIT_DEFINITIONS["export_document_records"].default
_COLUMNS = LIMIT_DEFINITIONS["export_columns"].default
_PAYLOAD_MB = LIMIT_DEFINITIONS["export_payload_bytes"].default // (1024 * 1024)

_DESCRIPTION = f"""Save records as a downloadable file (csv, xlsx, docx or pdf) and return its download link. Use it instead of pasting a large table into the conversation.

WHEN TO CALL
- The user asks for a file, download, export, spreadsheet, Excel, CSV, Word document or PDF.
- A result has more rows than are readable in chat (roughly more than 20). Offer a file, or create one if the user asked for the full list.

HOW TO CALL
1. Get the records with the other tools first. This tool does not read ERP data.
2. Pass them in data exactly as those tools returned them: one object per record, all records, unchanged. Do not retype, round, summarise, translate or invent values. If a tool paginates, collect every page first.
3. Choose file_format: xlsx for spreadsheets and further work in Excel, csv for raw data or imports, docx for an editable Word report, pdf for a read-only report to share or print.
4. Give a short file_name (letters, digits, _ or -, no extension) and, for docx and pdf, a title for the heading.
5. Optionally give columns to choose and order the columns. Nested objects are exported as parent.child columns; lists are written as JSON text.

LIMITS
By default at most {_RECORDS:,} records for csv and xlsx and {_DOCUMENT_RECORDS:,} for docx and pdf, {_COLUMNS} columns and {_PAYLOAD_MB} MB of data per call; the site may change these. The error message states the limit that was hit. For more, split the data into several files. An empty data list is rejected unless columns is given; then the file has only the header.

RESULT
file_name, file_format, total_records, total_columns, file_size (bytes) and download_url. Give the user the download_url. The file is private: it opens only for the user who created it, while logged in to the ERP. Report total_records so the user can check the file is complete. If the call fails, tell the user the reason; do not retry the same request unchanged."""


class ExportDataToFile(BaseTool):
    """Write supplied records to a private CSV, XLSX, DOCX or PDF File."""

    _ARGUMENTS = frozenset({"file_name", "file_format", "title", "columns", "data", "user"})

    def __init__(self) -> None:
        super().__init__()
        self.name = TOOL_NAME
        self.description = _DESCRIPTION
        self.category = "ERP Intelligence"
        self.source_app = "erp_intelligence"
        # File create permission is checked by the service.
        self.requires_permission = None
        self.dependencies = ["openpyxl", "docx"]
        # Off unless the site turns it on. See _is_enabled.
        self.default_config = {"enabled": False}
        self.inputSchema = {
            "type": "object",
            "properties": {
                "file_name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_FILE_NAME_LENGTH,
                    "description": (
                        "File name without extension, for example pending_sales_orders. "
                        "Letters, digits, underscores and hyphens; spaces become underscores. "
                        "If the name is taken, a short suffix is added."
                    ),
                },
                "file_format": {
                    "type": "string",
                    "enum": list(SUPPORTED_FORMATS),
                    "description": (
                        "xlsx: Excel spreadsheet. csv: raw data. docx: Word report with a "
                        "heading and a table. pdf: printable report with a heading and a table."
                    ),
                },
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_TITLE_LENGTH,
                    "description": (
                        "Heading of the docx or pdf report and name of the xlsx sheet. "
                        "Defaults to the file name."
                    ),
                },
                "columns": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                    "description": (
                        "Optional. Columns to export, in this order. Use parent.child for "
                        "fields of nested objects. Default: every column, in the order it "
                        "first appears in data."
                    ),
                },
                "data": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "The records to export: one object per record, keys are column "
                        "names. Pass the records exactly as the other tools returned them."
                    ),
                },
                "user": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Optional assertion of the authenticated Frappe user. "
                        "It must match the current session user."
                    ),
                },
            },
            "required": ["file_name", "file_format", "data"],
            "additionalProperties": False,
        }

    # ---------------------------------------------------------------- execution

    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Build and save the file, then return its download information."""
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
        for required in ("file_name", "file_format", "data"):
            if required not in arguments:
                frappe.throw(_("Missing required argument: {0}").format(required), frappe.ValidationError)
        asserted = arguments.get("user")
        if asserted is not None and asserted != frappe.session.user:
            frappe.throw(
                _("The user can only be asserted as the authenticated session user."),
                frappe.PermissionError,
            )
        return FileExportService.export(
            data=arguments["data"],
            file_format=arguments["file_format"],
            file_name=arguments["file_name"],
            title=arguments.get("title"),
            columns=arguments.get("columns"),
        )

    # ------------------------------------------------------------------ gating

    def _is_enabled(self) -> bool:
        """True only when the site explicitly enables the tool.

        The switch is ``"assistant_tools": {"export_data_to_file": {"enabled": true}}``
        in the site configuration. Default off. Only the JSON value true enables it.
        Any problem reading the configuration leaves the tool off.
        """
        try:
            self.clear_config_cache()
            return self.get_config().get("enabled") is True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------- audit trail

    def _sanitize_arguments(self, arguments: Any) -> dict[str, Any]:
        """Log the request without the records, which can be large and sensitive."""
        try:
            summary = {
                key: arguments.get(key)
                for key in ("file_name", "file_format", "title", "user")
                if isinstance(arguments.get(key), str)
            }
            data = arguments.get("data")
            summary["data"] = f"[{len(data)} records]" if isinstance(data, list) else "[not a list]"
            columns = arguments.get("columns")
            if isinstance(columns, list):
                summary["columns"] = f"[{len(columns)} columns]"
            return summary
        except Exception:  # noqa: BLE001
            return {"arguments": "[not logged]"}
