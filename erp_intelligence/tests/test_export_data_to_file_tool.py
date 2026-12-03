"""Site tests for the ``export_data_to_file`` MCP tool.

They cover what needs a Frappe site: File storage, private-file permissions, the download
URL, PDF rendering, limits read from the site configuration and FAC registration.

* The tool is called through ``execute()`` as real, non-admin session users;
  ``_safe_execute`` is not used because it writes audit rows.
* ``frappe.log_error`` is replaced for every test, so no Error Log row is created.
* Configuration overrides are in memory only (``mock.patch.dict``).
* Two throwaway users and every File are created inside the test transaction, which is
  rolled back at the end. Frappe deletes a new file from disk when its insert is rolled
  back; the class also removes any file it created that is still on disk.

Run with:  bench --site <site> run-tests --module erp_intelligence.tests.test_export_data_to_file_tool
"""

import csv
import io
import os
from unittest import mock
from urllib.parse import unquote, urlsplit

import docx
import frappe
import openpyxl
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.tests.utils import FrappeTestCase
from pypdf import PdfReader

from erp_intelligence.services import file_export_service as svc
from erp_intelligence.services.file_export_service import ExportError
from erp_intelligence.tools.export_data_to_file import TOOL_NAME, ExportDataToFile
from erp_intelligence.utils import fac_tool_configuration as fac_config

OWNER = "export-owner@example.com"
OTHER = "export-other@example.com"
ENABLED = {"assistant_tools": {TOOL_NAME: {"enabled": True}}}

SAMPLE = [
    {"sales_order": "SO-0001", "customer": "Myntra", "amount": 25000},
    {"sales_order": "SO-0002", "customer": "Zepto", "amount": 35000},
]


class TestExportDataToFileTool(FrappeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._paths: list[str] = []
        for email in (OWNER, OTHER):
            if not frappe.db.exists("User", email):
                user = frappe.get_doc(
                    {
                        "doctype": "User",
                        "email": email,
                        "first_name": email.split("@")[0],
                        "send_welcome_email": 0,
                        "roles": [{"role": "Sales User"}],
                    }
                )
                user.flags.no_welcome_mail = True
                user.insert(ignore_permissions=True)

    @classmethod
    def tearDownClass(cls):
        frappe.set_user("Administrator")
        super().tearDownClass()
        frappe.db.rollback()
        for path in cls._paths:
            if os.path.exists(path):
                os.remove(path)

    def setUp(self):
        log_error = mock.patch.object(frappe, "log_error")
        self.log_error = log_error.start()
        self.addCleanup(log_error.stop)
        self.addCleanup(frappe.set_user, "Administrator")

    # ----------------------------------------------------------------- helpers

    def export(self, arguments, *, user=OWNER, config=None):
        frappe.set_user(user)
        with mock.patch.dict(frappe.conf, {**ENABLED, **(config or {})}):
            result = ExportDataToFile().execute(arguments)
        file_doc = frappe.get_doc("File", result["file_id"])
        self._paths.append(file_doc.get_full_path())
        return result, file_doc

    def content(self, file_doc) -> bytes:
        with open(file_doc.get_full_path(), "rb") as handle:
            return handle.read()

    def args(self, file_format, **extra):
        return {"file_name": "pending_sales_orders", "file_format": file_format, "data": SAMPLE, **extra}

    # ------------------------------------------------------------------ formats

    def test_every_format_creates_a_private_file_owned_by_the_user(self):
        for file_format in svc.SUPPORTED_FORMATS:
            with self.subTest(file_format=file_format):
                result, file_doc = self.export(self.args(file_format, title="Pending Sales Orders"))
                self.assertTrue(result["success"])
                self.assertEqual(result["file_format"], file_format)
                self.assertEqual(result["total_records"], 2)
                self.assertEqual(result["total_columns"], 3)
                self.assertTrue(result["is_private"])
                self.assertTrue(result["file_name"].startswith("pending_sales_orders"))
                self.assertTrue(result["file_name"].endswith(f".{file_format}"))
                self.assertEqual(file_doc.is_private, 1)
                self.assertEqual(file_doc.owner, OWNER)
                self.assertFalse(file_doc.attached_to_doctype)
                self.assertTrue(file_doc.file_url.startswith("/private/files/"))
                self.assertEqual(result["file_size"], len(self.content(file_doc)))

    def test_csv_content(self):
        _, file_doc = self.export(self.args("csv"))
        rows = list(csv.reader(io.StringIO(self.content(file_doc).decode("utf-8-sig"))))
        self.assertEqual(rows, [["sales_order", "customer", "amount"], ["SO-0001", "Myntra", "25000"], ["SO-0002", "Zepto", "35000"]])

    def test_xlsx_content(self):
        _, file_doc = self.export(self.args("xlsx", title="Pending Sales Orders"))
        sheet = openpyxl.load_workbook(io.BytesIO(self.content(file_doc))).active
        self.assertEqual(sheet.title, "Pending Sales Orders")
        self.assertEqual([c.value for c in sheet[2]], ["SO-0001", "Myntra", 25000])

    def test_docx_content(self):
        _, file_doc = self.export(self.args("docx", title="Pending Sales Orders"))
        document = docx.Document(io.BytesIO(self.content(file_doc)))
        self.assertEqual(document.paragraphs[0].text, "Pending Sales Orders")
        self.assertIn("2 records", document.paragraphs[1].text)
        self.assertEqual([c.text for c in document.tables[0].rows[2].cells], ["SO-0002", "Zepto", "35000"])

    def test_pdf_content_nested_and_unicode(self):
        data = [
            {"sales_order": "SO-0001", "customer": {"name": "Myntra", "city": "बेंगलुरु"}, "amount": 25000, "note": "<b>&</b>"},
            {"sales_order": "SO-0002", "customer": {"name": "Zepto 中文"}, "amount": 35000.5, "note": None},
        ]
        result, file_doc = self.export({"file_name": "pending", "file_format": "pdf", "title": "Pending Sales Orders", "data": data})
        content = self.content(file_doc)
        self.assertTrue(content.startswith(b"%PDF"))
        text = " ".join(" ".join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages).split())
        # Devanagari is drawn as shaped glyphs that pypdf cannot turn back into text, so
        # only Latin and CJK text is compared.
        for expected in ("Pending Sales Orders", "2 records", "customer.name", "customer.city", "SO-0002", "Myntra", "Zepto", "35000.5", "<b>&</b>"):
            self.assertIn(expected, text)
        self.assertTrue("中文" in text or "中⽂" in text)
        self.assertEqual(result["total_columns"], 5)

    def test_large_xlsx_and_csv_payloads(self):
        data = [{"name": f"SO-{i:05d}", "customer": {"name": f"Customer {i % 97}"}, "amount": i * 1.5} for i in range(10_000)]
        for file_format in ("csv", "xlsx"):
            with self.subTest(file_format=file_format):
                result, _ = self.export({"file_name": "large", "file_format": file_format, "data": data})
                self.assertEqual(result["total_records"], 10_000)

    def test_empty_dataset(self):
        frappe.set_user(OWNER)
        with mock.patch.dict(frappe.conf, ENABLED), self.assertRaisesRegex(ExportError, "no records"):
            ExportDataToFile().execute({"file_name": "empty", "file_format": "csv", "data": []})
        result, file_doc = self.export({"file_name": "empty", "file_format": "pdf", "data": [], "columns": ["sales_order", "amount"]})
        self.assertEqual(result["total_records"], 0)
        self.assertIn("No records.", PdfReader(io.BytesIO(self.content(file_doc))).pages[0].extract_text())

    # ------------------------------------------------------ permissions and URL

    def test_only_the_owner_can_download(self):
        _, file_doc = self.export(self.args("csv"))
        # find_file_by_url is the check Frappe's /private/files handler runs.
        frappe.set_user(OWNER)
        self.assertEqual(find_file_by_url(file_doc.file_url).name, file_doc.name)
        frappe.set_user(OTHER)
        self.assertIsNone(find_file_by_url(file_doc.file_url))
        self.assertFalse(frappe.get_list("File", filters={"name": file_doc.name}))
        frappe.set_user("Guest")
        self.assertIsNone(find_file_by_url(file_doc.file_url))
        self.assertTrue(frappe.get_doc("File", file_doc.name).has_permission("read", user="Administrator"))

    def test_download_url_uses_the_site_host(self):
        # restart_supervisor_on_update marks a production bench. Without it Frappe's
        # get_url appends the local web server port.
        production = {"host_name": "https://erp.example.com", "restart_supervisor_on_update": 1}
        result, file_doc = self.export(self.args("csv"), config=production)
        self.assertEqual(result["download_url"], f"https://erp.example.com{file_doc.file_url}")
        self.assertEqual(result["file_url"], file_doc.file_url)

    def test_download_url_percent_encodes_unicode_names(self):
        result, file_doc = self.export(
            {"file_name": "बिक्री रिपोर्ट", "file_format": "csv", "data": SAMPLE},
            config={"host_name": "https://erp.example.com", "restart_supervisor_on_update": 1},
        )
        self.assertEqual(result["file_name"], "बिक्री_रिपोर्ट.csv")
        path = urlsplit(result["download_url"]).path
        self.assertTrue(path.isascii())
        self.assertEqual(unquote(path), file_doc.file_url)

    def test_same_name_never_overwrites_an_earlier_file(self):
        first, first_doc = self.export(self.args("csv"))
        second, second_doc = self.export({**self.args("csv"), "data": SAMPLE[:1]})
        self.assertNotEqual(first["file_url"], second["file_url"])
        self.assertNotEqual(first["file_name"], second["file_name"])
        self.assertIn(b"SO-0002", self.content(first_doc))
        self.assertNotIn(b"SO-0002", self.content(second_doc))

    def test_guest_cannot_export(self):
        frappe.set_user("Guest")
        with mock.patch.dict(frappe.conf, ENABLED), self.assertRaises(frappe.PermissionError):
            ExportDataToFile().execute(self.args("csv"))

    def test_user_assertion_must_match_the_session(self):
        frappe.set_user(OWNER)
        with mock.patch.dict(frappe.conf, ENABLED), self.assertRaises(frappe.PermissionError):
            ExportDataToFile().execute(self.args("csv", user=OTHER))
        result, _ = self.export(self.args("csv", user=OWNER))
        self.assertTrue(result["success"])

    # ------------------------------------------------------- gating and input

    def test_disabled_unless_the_site_enables_it(self):
        frappe.set_user(OWNER)
        for config in ({}, {"assistant_tools": {TOOL_NAME: {"enabled": "true"}}}, {"assistant_tools": {TOOL_NAME: {"enabled": False}}}):
            with self.subTest(config=config), mock.patch.dict(frappe.conf, {"assistant_tools": {}, **config}):
                with self.assertRaisesRegex(frappe.PermissionError, "not enabled"):
                    ExportDataToFile().execute(self.args("csv"))

    def test_invalid_arguments_create_no_file(self):
        before = frappe.db.count("File", {"owner": OWNER})
        frappe.set_user(OWNER)
        cases = [
            ({**self.args("csv"), "extra": 1}, "Unsupported arguments: extra"),
            ({"file_name": "x", "file_format": "csv"}, "Missing required argument: data"),
            (self.args("xls"), "file_format must be one of"),
            ({**self.args("csv"), "file_name": "../../secret"}, "file_name may only contain"),
            ({**self.args("csv"), "data": {"a": 1}}, "list of objects"),
            ({**self.args("csv"), "data": [1, 2]}, r"data\[0\] must be an object"),
            ({**self.args("csv"), "columns": ["missing"]}, "columns not found"),
            ({**self.args("pdf"), "title": ""}, "title must not be empty"),
        ]
        with mock.patch.dict(frappe.conf, ENABLED):
            for arguments, message in cases:
                with self.subTest(message=message), self.assertRaisesRegex(frappe.ValidationError, message):
                    ExportDataToFile().execute(arguments)
        self.assertEqual(frappe.db.count("File", {"owner": OWNER}), before)

    def test_limits_come_from_site_configuration(self):
        frappe.set_user(OWNER)
        three = [{"a": i} for i in range(3)]
        cases = [
            ({"erp_intelligence_export_max_records": 2}, "csv", three, "3 records; at most 2"),
            ({"erp_intelligence_export_max_document_records": 2}, "docx", three, "3 records; at most 2"),
            ({"erp_intelligence_export_max_columns": 2}, "csv", [{"a": 1, "b": 2, "c": 3}], "more than 2 columns"),
            ({"erp_intelligence_export_max_payload_bytes": 1024}, "csv", [{"a": "x" * 2000}], "at most 1024 bytes"),
            ({"erp_intelligence_export_max_cell_characters": 5}, "csv", [{"a": "x" * 6}], "at most 5"),
            # A setting above the ceiling is rejected, never clamped.
            ({"erp_intelligence_export_max_records": 1_000_000}, "csv", three, "must not exceed 100000"),
        ]
        for config, file_format, data, message in cases:
            with self.subTest(config=config), mock.patch.dict(frappe.conf, {**ENABLED, **config}):
                with self.assertRaisesRegex(frappe.ValidationError, message):
                    ExportDataToFile().execute({"file_name": "limits", "file_format": file_format, "data": data})
        # The document row limit does not apply to csv.
        result, _ = self.export({"file_name": "limits", "file_format": "csv", "data": three}, config={"erp_intelligence_export_max_document_records": 2})
        self.assertEqual(result["total_records"], 3)

    def test_generation_failure_is_reported_and_creates_no_file(self):
        before = frappe.db.count("File", {"owner": OWNER})
        frappe.set_user(OWNER)
        with mock.patch.dict(frappe.conf, ENABLED), mock.patch.object(svc, "render_pdf", side_effect=OSError("wkhtmltopdf not found")):
            with self.assertRaisesRegex(ExportError, "Could not generate the PDF file: wkhtmltopdf not found"):
                ExportDataToFile().execute(self.args("pdf"))
        self.log_error.assert_called_once()
        self.assertNotIn("message", self.log_error.call_args.kwargs)
        self.assertEqual(frappe.db.count("File", {"owner": OWNER}), before)

    def test_file_size_limit_of_the_site_applies(self):
        frappe.set_user(OWNER)
        with mock.patch.dict(frappe.conf, ENABLED), mock.patch("frappe.core.api.file.get_max_file_size", return_value=10):
            with self.assertRaisesRegex(frappe.ValidationError, "File size exceeded"):
                ExportDataToFile().execute(self.args("csv"))

    # ----------------------------------------------------- audit and registration

    def test_audit_log_arguments_leave_out_the_records(self):
        logged = ExportDataToFile()._sanitize_arguments({**self.args("csv"), "columns": ["a"], "title": "T"})
        self.assertEqual(
            logged,
            {"file_name": "pending_sales_orders", "file_format": "csv", "title": "T", "data": "[2 records]", "columns": "[1 columns]"},
        )
        self.assertNotIn("Myntra", str(logged))

    def test_registered_with_fac(self):
        self.assertIn("erp_intelligence.tools.export_data_to_file.ExportDataToFile", frappe.get_hooks("assistant_tools"))
        self.assertEqual(fac_config.EXPORT_TOOL_NAME, TOOL_NAME)
        self.assertEqual(fac_config.EXPORT_TOOL_MODULE_PATH, f"{ExportDataToFile.__module__}.{ExportDataToFile.__name__}")
        schema = ExportDataToFile().to_mcp_format()
        self.assertEqual(schema["name"], TOOL_NAME)
        self.assertEqual(schema["inputSchema"]["required"], ["file_name", "file_format", "data"])
        self.assertEqual(schema["inputSchema"]["properties"]["file_format"]["enum"], ["csv", "xlsx", "docx", "pdf"])

    def test_migrate_hook_creates_a_disabled_write_row(self):
        for tool_name in (TOOL_NAME, fac_config.GAP_TOOL_NAME):
            if frappe.db.exists(fac_config.FAC_DOCTYPE, tool_name):
                frappe.delete_doc(fac_config.FAC_DOCTYPE, tool_name, ignore_permissions=True, force=True)
        self.assertEqual(fac_config.ensure_disabled_export_tool_configuration(), fac_config.CREATED)
        row = frappe.get_doc(fac_config.FAC_DOCTYPE, TOOL_NAME)
        self.assertEqual((row.enabled, row.tool_category, row.source_app), (0, "write", "erp_intelligence"))
        self.assertEqual(fac_config.ensure_disabled_export_tool_configuration(), fac_config.EXISTS)
        # The rows of the existing tools keep their read_only category.
        self.assertEqual(fac_config.ensure_disabled_gap_tool_configuration(), fac_config.CREATED)
        self.assertEqual(
            frappe.db.get_value(fac_config.FAC_DOCTYPE, fac_config.GAP_TOOL_NAME, "tool_category"), "read_only"
        )
