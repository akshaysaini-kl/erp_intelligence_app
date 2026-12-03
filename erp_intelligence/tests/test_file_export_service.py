"""Unit tests for the file export service: table building, validation and rendering.

CSV, XLSX and DOCX rendering and every validation step run without a Frappe site, so
this module needs no site and touches no data:

    python -m unittest erp_intelligence.tests.test_file_export_service

The PDF renderer, File storage, permissions and the MCP tool need a site; they are
covered by ``test_export_data_to_file_tool``.
"""

import csv
import datetime
import decimal
import io
import json
import unittest
import zipfile

import docx
import openpyxl

from erp_intelligence.services import file_export_service as svc
from erp_intelligence.services.file_export_service import ExportError, Table
from erp_intelligence.utils.constants import EXPORT_LIMIT_NAMES, LIMIT_DEFINITIONS, QUERY_LIMIT_NAMES

LIMITS = {"max_records": 1_000, "max_columns": 50, "max_cell_characters": 32_767}

SAMPLE = [
    {"sales_order": "SO-0001", "customer": "Myntra", "amount": 25000},
    {"sales_order": "SO-0002", "customer": "Zepto", "amount": 35000},
]


def tabulate(data, columns=None, **overrides):
    return svc.tabulate(data, columns, **{**LIMITS, **overrides})


def read_csv(content: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))


def read_xlsx(content: bytes):
    return openpyxl.load_workbook(io.BytesIO(content)).active


def docx_rows(content: bytes) -> list[list[str]]:
    table = docx.Document(io.BytesIO(content)).tables[0]
    return [[cell.text for cell in row.cells] for row in table.rows]


class TestTabulate(unittest.TestCase):
    def test_headers_come_from_keys_in_first_seen_order(self):
        table = tabulate([{"a": 1, "b": 2}, {"c": 3, "a": 4}])
        self.assertEqual(table.columns, ("a", "b", "c"))
        self.assertEqual(table.rows, ((1, 2, None), (4, None, 3)))

    def test_nested_objects_become_dotted_columns(self):
        table = tabulate([{"so": "SO-1", "customer": {"name": "Myntra", "address": {"city": "Pune"}}}])
        self.assertEqual(table.columns, ("so", "customer.name", "customer.address.city"))
        self.assertEqual(table.rows[0], ("SO-1", "Myntra", "Pune"))

    def test_objects_deeper_than_the_limit_and_lists_become_json_text(self):
        table = tabulate([{"a": {"b": {"c": {"d": 1}}}, "items": [{"x": 1}, "y"], "empty": {}}])
        self.assertEqual(table.columns, ("a.b.c", "items", "empty"))
        self.assertEqual(json.loads(table.rows[0][0]), {"d": 1})
        self.assertEqual(json.loads(table.rows[0][1]), [{"x": 1}, "y"])
        self.assertEqual(table.rows[0][2], "{}")

    def test_dotted_key_clashing_with_nested_key_is_rejected(self):
        with self.assertRaisesRegex(ExportError, "two values for column a.b"):
            tabulate([{"a.b": 1, "a": {"b": 2}}])

    def test_values_keep_their_types(self):
        row = tabulate([{"n": None, "t": True, "i": 7, "f": 1.5, "d": decimal.Decimal("2.10"), "s": "x"}]).rows[0]
        self.assertEqual(row, (None, True, 7, 1.5, decimal.Decimal("2.10"), "x"))
        self.assertIs(row[1], True)

    def test_non_finite_numbers_are_rejected(self):
        for value in (float("nan"), float("inf"), decimal.Decimal("NaN")):
            with self.assertRaisesRegex(ExportError, "not a finite number"):
                tabulate([{"v": value}])

    def test_control_characters_are_dropped_and_unicode_is_kept(self):
        row = tabulate([{"s": "a\x00b\x1fc\td\ne", "u": "बेंगलुरु 中文 ₹ é \ud800"}]).rows[0]
        self.assertEqual(row[0], "abc\td\ne")
        self.assertEqual(row[1], "बेंगलुरु 中文 ₹ é \ufffd")

    def test_columns_select_and_order(self):
        table = tabulate(SAMPLE, ["amount", "sales_order"])
        self.assertEqual(table.columns, ("amount", "sales_order"))
        self.assertEqual(table.rows[1], (35000, "SO-0002"))

    def test_unknown_columns_are_rejected(self):
        with self.assertRaisesRegex(ExportError, "columns not found in data: total"):
            tabulate(SAMPLE, ["sales_order", "total"])

    def test_invalid_columns_are_rejected(self):
        for columns, message in (
            ("amount", "list of column names"),
            ([], "must not be empty"),
            (["a", "a"], "duplicates"),
            (["a", 1], "non-empty text"),
            ([""], "non-empty text"),
        ):
            with self.subTest(columns=columns), self.assertRaisesRegex(ExportError, message):
                tabulate(SAMPLE, columns)

    def test_empty_data_without_columns_is_rejected(self):
        with self.assertRaisesRegex(ExportError, "no records"):
            tabulate([])

    def test_empty_data_with_columns_gives_header_only(self):
        table = tabulate([], ["sales_order", "amount"])
        self.assertEqual(table, Table(columns=("sales_order", "amount"), rows=()))

    def test_data_must_be_a_list_of_objects(self):
        for data in ({"a": 1}, "rows", None, 5):
            with self.subTest(data=data), self.assertRaisesRegex(ExportError, "list of objects"):
                tabulate(data)
        with self.assertRaisesRegex(ExportError, r"data\[1\] must be an object"):
            tabulate([{"a": 1}, ["a"]])

    def test_record_limit(self):
        with self.assertRaisesRegex(ExportError, "3 records; at most 2"):
            tabulate([{"a": 1}] * 3, max_records=2)
        self.assertEqual(len(tabulate([{"a": 1}] * 2, max_records=2).rows), 2)

    def test_column_limit(self):
        record = {f"c{i}": i for i in range(4)}
        with self.assertRaisesRegex(ExportError, "more than 3 columns"):
            tabulate([record], max_columns=3)
        # Choosing columns brings the export back under the limit.
        self.assertEqual(tabulate([record], ["c0", "c1"], max_columns=3).columns, ("c0", "c1"))

    def test_cell_length_limit(self):
        with self.assertRaisesRegex(ExportError, r"data\[0\].note has 6 characters; a cell may hold at most 5"):
            tabulate([{"note": "abcdef"}], max_cell_characters=5)


class TestValidation(unittest.TestCase):
    def test_supported_formats(self):
        for file_format in ("csv", "xlsx", "docx", "pdf"):
            self.assertEqual(svc.normalize_file_format(file_format), file_format)
        for file_format in ("xls", "CSV", "", None, "json", "html"):
            with self.subTest(file_format=file_format), self.assertRaisesRegex(ExportError, "file_format must be one of"):
                svc.normalize_file_format(file_format)

    def test_valid_file_names(self):
        cases = {
            "pending_sales_orders": "pending_sales_orders.csv",
            "  pending sales  orders ": "pending_sales_orders.csv",
            "report.csv": "report.csv",
            "Report.CSV": "Report.csv",
            "बिक्री-2025": "बिक्री-2025.csv",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(svc.build_file_name(name, "csv"), expected)

    def test_invalid_file_names(self):
        for name in ("../etc/passwd", "a/b", "a\\b", ".hidden", "report.xlsx", "_x", "-x", "a;b", "a\x00b", "", "   ", "x" * 101, 5, None):
            with self.subTest(name=name), self.assertRaises(ExportError):
                svc.build_file_name(name, "csv")

    def test_title(self):
        self.assertEqual(svc.normalize_title(None, "pending_sales_orders.pdf"), "pending sales orders")
        self.assertEqual(svc.normalize_title("  Pending\x00 Orders ", "x.pdf"), "Pending Orders")
        for title in ("", "  ", 5, "x" * 201):
            with self.subTest(title=title), self.assertRaises(ExportError):
                svc.normalize_title(title, "x.pdf")

    def test_payload_size_is_utf8_json_length(self):
        self.assertEqual(svc.payload_size([{"a": "é"}]), len('[{"a":"é"}]'.encode()))

    def test_export_limits_are_registered_and_kept_out_of_query_limits(self):
        for name in EXPORT_LIMIT_NAMES:
            definition = LIMIT_DEFINITIONS[name]
            self.assertLessEqual(definition.minimum, definition.default)
            self.assertLessEqual(definition.default, definition.ceiling)
            self.assertNotIn(name, QUERY_LIMIT_NAMES)
        self.assertEqual(LIMIT_DEFINITIONS["export_cell_characters"].ceiling, 32_767)


class TestFormulaInjection(unittest.TestCase):
    PAYLOADS = ['=HYPERLINK("http://evil","x")', "+1+1", "-2+3", "@SUM(A1)", "\t=1", "\r=1"]

    def test_guard_prefixes_formula_text_only(self):
        for payload in self.PAYLOADS:
            self.assertEqual(svc.guard_formula(payload), "'" + payload)
        for safe in ("SO-0001", "a=b", "", "1-2"):
            self.assertEqual(svc.guard_formula(safe), safe)

    def test_csv_cells_and_headers_are_guarded(self):
        data = [{"=cmd": payload} for payload in self.PAYLOADS]
        rows = read_csv(svc.render_csv(tabulate(data)))
        self.assertEqual(rows[0], ["'=cmd"])
        self.assertEqual([row[0] for row in rows[1:]], ["'" + p for p in self.PAYLOADS])

    def test_csv_numbers_are_not_prefixed(self):
        rows = read_csv(svc.render_csv(tabulate([{"amount": -25000}])))
        self.assertEqual(rows[1], ["-25000"])

    def test_xlsx_never_stores_a_formula(self):
        content = svc.render_xlsx(tabulate([{"=cmd": p} for p in self.PAYLOADS]), "T")
        sheet_xml = zipfile.ZipFile(io.BytesIO(content)).read("xl/worksheets/sheet1.xml").decode()
        self.assertNotIn("<f>", sheet_xml)
        sheet = read_xlsx(content)
        values = [cell.value for cell in sheet["A"]]
        self.assertEqual(values, ["=cmd", *self.PAYLOADS])
        self.assertTrue(all(cell.data_type == "s" for cell in sheet["A"]))


class TestCsv(unittest.TestCase):
    def test_sample(self):
        content = svc.render_csv(tabulate(SAMPLE))
        self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(
            read_csv(content),
            [["sales_order", "customer", "amount"], ["SO-0001", "Myntra", "25000"], ["SO-0002", "Zepto", "35000"]],
        )

    def test_values_quoting_and_unicode(self):
        data = [
            {
                "text": 'He said "hi", then left\nline 2',
                "none": None,
                "flag": False,
                "float": 0.1,
                "date": "2025-01-31",
                "unicode": "बेंगलुरु 中文 ₹",
                "code": "00123",
            }
        ]
        rows = read_csv(svc.render_csv(tabulate(data)))
        self.assertEqual(rows[1], ['He said "hi", then left\nline 2', "", "false", "0.1", "2025-01-31", "बेंगलुरु 中文 ₹", "00123"])

    def test_header_only(self):
        self.assertEqual(read_csv(svc.render_csv(tabulate([], ["a", "b"]))), [["a", "b"]])


class TestXlsx(unittest.TestCase):
    def test_sample_layout(self):
        sheet = read_xlsx(svc.render_xlsx(tabulate(SAMPLE), "Pending Sales Orders"))
        self.assertEqual(sheet.title, "Pending Sales Orders")
        self.assertEqual([[c.value for c in row] for row in sheet.iter_rows()], [
            ["sales_order", "customer", "amount"],
            ["SO-0001", "Myntra", 25000],
            ["SO-0002", "Zepto", 35000],
        ])
        self.assertTrue(sheet["A1"].font.bold)
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(sheet.auto_filter.ref, "A1:C3")

    def test_types(self):
        data = [
            {
                "int": 25000,
                "float": 1.25,
                "decimal": decimal.Decimal("3.50"),
                "big": 12345678901234567,
                "flag": True,
                "none": None,
                "date": "2025-01-31",
                "datetime": "2025-01-31 10:20:30",
                "iso": "2025-01-31T10:20:30.5",
                "tz": "2025-01-31T10:20:30+05:30",
                "bad_date": "2025-02-30",
                "py_date": datetime.date(2025, 3, 1),
                "code": "00123",
                "unicode": "中文 ₹",
            }
        ]
        sheet = read_xlsx(svc.render_xlsx(tabulate(data), "T"))
        values = {sheet.cell(1, i).value: sheet.cell(2, i) for i in range(1, sheet.max_column + 1)}
        self.assertEqual(values["int"].value, 25000)
        self.assertEqual(values["float"].value, 1.25)
        self.assertEqual(values["decimal"].value, 3.5)
        self.assertEqual(values["big"].value, "12345678901234567")
        self.assertIs(values["flag"].value, True)
        self.assertIsNone(values["none"].value)
        self.assertEqual(values["date"].value, datetime.datetime(2025, 1, 31))
        self.assertEqual(values["date"].number_format, "yyyy-mm-dd")
        self.assertEqual(values["datetime"].value, datetime.datetime(2025, 1, 31, 10, 20, 30))
        self.assertEqual(values["iso"].value, datetime.datetime(2025, 1, 31, 10, 20, 30, 500000))
        # Time-zone aware and invalid dates stay as the given text.
        self.assertEqual(values["tz"].value, "2025-01-31T10:20:30+05:30")
        self.assertEqual(values["bad_date"].value, "2025-02-30")
        self.assertEqual(values["py_date"].value, datetime.datetime(2025, 3, 1))
        self.assertEqual(values["code"].value, "00123")
        self.assertEqual(values["unicode"].value, "中文 ₹")

    def test_sheet_title_is_made_valid(self):
        sheet = read_xlsx(svc.render_xlsx(tabulate(SAMPLE), "Q1: Sales/Returns [draft] * 2025 and much more text"))
        self.assertEqual(sheet.title, "Q1 Sales Returns draft 2025 and")
        self.assertEqual(read_xlsx(svc.render_xlsx(tabulate(SAMPLE), "[]:*")).title, "Data")

    def test_header_only(self):
        sheet = read_xlsx(svc.render_xlsx(tabulate([], ["a", "b"]), "T"))
        self.assertEqual([[c.value for c in row] for row in sheet.iter_rows()], [["a", "b"]])


class TestDocx(unittest.TestCase):
    def test_sample(self):
        content = svc.render_docx(tabulate(SAMPLE), "Pending Sales Orders", "2 records")
        document = docx.Document(io.BytesIO(content))
        self.assertEqual(document.paragraphs[0].text, "Pending Sales Orders")
        self.assertEqual(document.paragraphs[0].style.name, "Heading 1")
        self.assertEqual(document.paragraphs[1].text, "2 records")
        self.assertEqual(
            docx_rows(content),
            [["sales_order", "customer", "amount"], ["SO-0001", "Myntra", "25000"], ["SO-0002", "Zepto", "35000"]],
        )
        table = document.tables[0]
        self.assertTrue(table.rows[0].cells[0].paragraphs[0].runs[0].bold)
        self.assertIn("w:tblHeader", table.rows[0]._tr.xml)
        self.assertEqual(table.rows[1].cells[2].paragraphs[0].alignment, 2)  # right

    def test_nested_unicode_and_empty_values(self):
        data = [{"customer": {"name": "Zepto 中文"}, "city": "बेंगलुरु", "note": None, "ok": True, "tags": ["a"]}]
        self.assertEqual(
            docx_rows(svc.render_docx(tabulate(data), "Ünïcode", "1 record")),
            [["customer.name", "city", "note", "ok", "tags"], ["Zepto 中文", "बेंगलुरु", "", "true", '["a"]']],
        )

    def test_wide_tables_use_landscape(self):
        wide = [{f"c{i}": i for i in range(svc.LANDSCAPE_FROM_COLUMNS)}]
        section = docx.Document(io.BytesIO(svc.render_docx(tabulate(wide), "T", "s"))).sections[0]
        self.assertGreater(section.page_width, section.page_height)
        narrow = docx.Document(io.BytesIO(svc.render_docx(tabulate(SAMPLE), "T", "s"))).sections[0]
        self.assertLess(narrow.page_width, narrow.page_height)

    def test_too_many_columns_for_word(self):
        table = tabulate([{f"c{i}": i for i in range(svc.MAX_DOCX_COLUMNS + 1)}], max_columns=100)
        with self.assertRaisesRegex(ExportError, "docx supports at most 63 columns"):
            svc.render_docx(table, "T", "s")

    def test_empty_table(self):
        content = svc.render_docx(tabulate([], ["a", "b"]), "T", "0 records")
        document = docx.Document(io.BytesIO(content))
        self.assertIn("No records.", [p.text for p in document.paragraphs])
        self.assertEqual(docx_rows(content), [["a", "b"]])


class TestPdfHtml(unittest.TestCase):
    """The HTML given to wkhtmltopdf. The PDF itself is tested with a site."""

    def test_values_are_escaped(self):
        page = svc.build_pdf_html(tabulate([{"<b>": "<script>alert(1)</script>", "n": 5}]), "A & B", "<i>")
        self.assertIn("<th>&lt;b&gt;</th>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertIn("<h1>A &amp; B</h1>", page)
        self.assertIn('<td class="num">5</td>', page)

    def test_empty_table(self):
        page = svc.build_pdf_html(tabulate([], ["a", "b"]), "T", "s")
        self.assertIn('colspan="2"', page)
        self.assertIn("No records.", page)


class TestLargePayload(unittest.TestCase):
    def test_ten_thousand_records_render_in_every_site_free_format(self):
        data = [{"name": f"SO-{i:05d}", "customer": {"name": f"Customer {i % 97}"}, "amount": i * 1.5} for i in range(10_000)]
        table = tabulate(data, max_records=10_000)
        self.assertEqual(len(read_csv(svc.render_csv(table))), 10_001)
        self.assertEqual(read_xlsx(svc.render_xlsx(table, "T")).max_row, 10_001)

    def test_docx_at_its_default_row_limit(self):
        limit = LIMIT_DEFINITIONS["export_document_records"].default
        data = [{f"c{c}": f"r{r}c{c}" for c in range(6)} for r in range(limit)]
        self.assertEqual(len(docx_rows(svc.render_docx(tabulate(data, max_records=limit), "T", "s"))), limit + 1)


if __name__ == "__main__":
    unittest.main()
