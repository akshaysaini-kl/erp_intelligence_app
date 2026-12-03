"""Turn rows of JSON data into a CSV, XLSX, DOCX or PDF file and save it as a private File.

The service never reads ERP data. It formats what the caller supplies, stores the result
through Frappe's own File DocType as a private file owned by the session user, and returns
a download link. Frappe's file permissions then decide who may download it: the owner and
Administrator, since the file is not attached to any document.

The work is split in three steps so each can be reused and tested on its own:

* ``tabulate`` checks the data and turns it into a ``Table``: one ordered list of column
  names and one tuple of cell values per record. Nested objects become ``parent.child``
  columns, lists become JSON text.
* ``render`` turns a ``Table`` into file bytes. CSV, XLSX and DOCX need no Frappe site;
  PDF uses Frappe's wkhtmltopdf wrapper (``frappe.utils.pdf.get_pdf``).
* ``FileExportService.export`` validates the request, applies the configured limits, runs
  both steps and saves the File.

Every input problem raises ``ExportError``, a ``frappe.ValidationError``, so FAC returns
the message to the agent unchanged.
"""

import csv
import datetime
import decimal
import html
import io
import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import frappe
from frappe import _

from erp_intelligence.utils.constants import EXPORT_LIMIT_NAMES

SUPPORTED_FORMATS = ("csv", "xlsx", "docx", "pdf")
# Formats that lay the rows out as a formatted table and use the lower row limit.
DOCUMENT_FORMATS = frozenset({"docx", "pdf"})

MAX_FILE_NAME_LENGTH = 100
MAX_TITLE_LENGTH = 200
# Nested objects are expanded into columns up to this depth; deeper ones become JSON text.
MAX_FLATTEN_DEPTH = 3
# Microsoft Word cannot open a table with more than 63 columns.
MAX_DOCX_COLUMNS = 63
# Documents with at least this many columns are laid out in landscape.
LANDSCAPE_FROM_COLUMNS = 7
# Excel keeps 15 significant digits. Larger integers are written as text so that IDs
# and long codes keep every digit.
MAX_EXACT_EXCEL_INTEGER = 10**15 - 1
# Column widths are estimated from the header and the first rows only.
_WIDTH_SAMPLE_ROWS = 200
_MIN_COLUMN_WIDTH = 8
_MAX_COLUMN_WIDTH = 60

_WHITESPACE = re.compile(r"\s+")
# Control characters that XML (XLSX, DOCX) cannot hold. Tab, line feed and carriage
# return are kept.
_ILLEGAL_XML_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SURROGATES = re.compile(r"[\ud800-\udfff]")
# A spreadsheet treats a cell that starts with one of these as a formula.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SHEET_TITLE_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?$")

_LOG_TITLE = "export_data_to_file"


class ExportError(frappe.ValidationError):
    """The data cannot be exported as requested, or the file could not be built."""


@dataclass(frozen=True)
class Table:
    """Data ready to render: column names and one tuple of cell values per record.

    A cell is ``None``, ``bool``, ``int``, ``float``, ``decimal.Decimal``,
    ``datetime.date``, ``datetime.datetime`` or ``str``.
    """

    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]


# --------------------------------------------------------------------- validation


def normalize_file_format(file_format: Any) -> str:
    if not isinstance(file_format, str) or file_format not in SUPPORTED_FORMATS:
        raise ExportError(
            _("file_format must be one of: {0}").format(", ".join(SUPPORTED_FORMATS))
        )
    return file_format


def build_file_name(file_name: Any, file_format: str) -> str:
    """Return ``<name>.<format>`` after checking the name.

    Surrounding whitespace is removed, inner whitespace becomes ``_`` and an extension
    equal to ``file_format`` is dropped. Anything else that is not a letter, digit,
    ``_`` or ``-`` is rejected rather than silently rewritten.
    """
    if not isinstance(file_name, str):
        raise ExportError(_("file_name must be text"))
    name = _WHITESPACE.sub("_", file_name.strip())
    suffix = f".{file_format}"
    if name.lower().endswith(suffix):
        name = name[: -len(suffix)]
    if not name:
        raise ExportError(_("file_name must not be empty"))
    if len(name) > MAX_FILE_NAME_LENGTH:
        raise ExportError(
            _("file_name must be at most {0} characters").format(MAX_FILE_NAME_LENGTH)
        )
    if not _is_safe_name(name):
        raise ExportError(
            _(
                "file_name may only contain letters, digits, underscores and hyphens, "
                "must start with a letter or digit and must not include an extension "
                "other than .{0}"
            ).format(file_format)
        )
    return name + suffix


def _is_safe_name(name: str) -> bool:
    """Letters and digits of any script (with their combining marks), ``_`` and ``-``.

    The first character must be a letter or digit. Dots, slashes and every other
    character are refused, so a name can never be a path, a hidden file or carry a
    second extension.
    """
    if not name[0].isalnum():
        return False
    return all(
        char.isalnum() or char in "_-" or unicodedata.category(char).startswith("M")
        for char in name
    )


def normalize_title(title: Any, file_name: str) -> str:
    """Return the document title, defaulting to the file name without extension."""
    if title is None:
        return file_name.rsplit(".", 1)[0].replace("_", " ")
    if not isinstance(title, str):
        raise ExportError(_("title must be text"))
    title = clean_text(title).strip()
    if not title:
        raise ExportError(_("title must not be empty"))
    if len(title) > MAX_TITLE_LENGTH:
        raise ExportError(_("title must be at most {0} characters").format(MAX_TITLE_LENGTH))
    return title


def payload_size(data: Any) -> int:
    """Size of ``data`` as compact UTF-8 JSON, the form in which it arrived."""
    try:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError) as exc:
        raise ExportError(_("data cannot be read as JSON: {0}").format(str(exc))) from None
    return len(encoded.encode("utf-8", errors="replace"))


# ---------------------------------------------------------------------- tabulate


def tabulate(
    data: Any,
    columns: Any = None,
    *,
    max_records: int,
    max_columns: int,
    max_cell_characters: int,
) -> Table:
    """Check ``data`` and turn it into a ``Table``.

    ``data`` is a list of objects, one per record. Columns are taken in the order they
    first appear across the records, unless ``columns`` lists them (that also selects
    and orders them). A record that lacks a column gets an empty cell.
    """
    check_records(data, max_records)
    selected = _normalize_columns(columns, max_columns)
    if not data and selected is None:
        raise ExportError(
            _(
                "data contains no records, so there is nothing to export. Tell the user "
                "that no records matched, or give columns to export an empty table."
            )
        )

    flat_rows: list[dict[str, Any]] = []
    seen: dict[str, None] = {}
    for index, record in enumerate(data):
        if not isinstance(record, Mapping):
            raise ExportError(_("data[{0}] must be an object").format(index))
        flat: dict[str, Any] = {}
        _flatten(record, "", 1, flat, index, max_cell_characters)
        flat_rows.append(flat)
        for name in flat:
            seen.setdefault(name, None)
            if selected is None and len(seen) > max_columns:
                raise ExportError(
                    _(
                        "data has more than {0} columns. Give columns to choose the ones "
                        "to export."
                    ).format(max_columns)
                )

    if selected is None:
        column_names = tuple(seen)
    else:
        missing = [name for name in selected if name not in seen]
        if data and missing:
            raise ExportError(
                _("columns not found in data: {0}. Nested fields are named parent.child.").format(
                    ", ".join(missing[:10])
                )
            )
        column_names = selected

    rows = tuple(tuple(flat.get(name) for name in column_names) for flat in flat_rows)
    return Table(columns=column_names, rows=rows)


def check_records(data: Any, max_records: int) -> None:
    """``data`` must be a list of at most ``max_records`` entries."""
    if not isinstance(data, Sequence) or isinstance(data, (str, bytes, bytearray)):
        raise ExportError(_("data must be a list of objects, one object per record"))
    if len(data) > max_records:
        raise ExportError(
            _(
                "data has {0} records; at most {1} can be exported to this format in one "
                "file. Split the data into several files, or use csv or xlsx, which allow more."
            ).format(len(data), max_records)
        )


def _normalize_columns(columns: Any, max_columns: int) -> tuple[str, ...] | None:
    if columns is None:
        return None
    if not isinstance(columns, Sequence) or isinstance(columns, (str, bytes, bytearray)):
        raise ExportError(_("columns must be a list of column names"))
    if not columns:
        raise ExportError(_("columns must not be empty; leave it out to export every column"))
    if len(columns) > max_columns:
        raise ExportError(_("columns may list at most {0} names").format(max_columns))
    if not all(isinstance(name, str) and name for name in columns):
        raise ExportError(_("columns must contain non-empty text names"))
    if len(set(columns)) != len(columns):
        raise ExportError(_("columns must not contain duplicates"))
    return tuple(columns)


def _flatten(
    value: Mapping,
    prefix: str,
    depth: int,
    out: dict[str, Any],
    index: int,
    max_cell_characters: int,
) -> None:
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(item, Mapping) and item and depth < MAX_FLATTEN_DEPTH:
            _flatten(item, name, depth + 1, out, index, max_cell_characters)
            continue
        if name in out:
            raise ExportError(
                _("data[{0}] has two values for column {1}").format(index, name)
            )
        cell = _to_cell(item, index, name)
        if isinstance(cell, str) and len(cell) > max_cell_characters:
            raise ExportError(
                _("data[{0}].{1} has {2} characters; a cell may hold at most {3}").format(
                    index, name, len(cell), max_cell_characters
                )
            )
        out[name] = cell


def _to_cell(value: Any, index: int, name: str) -> Any:
    if value is None or isinstance(value, (bool, int, datetime.date)):
        # datetime.datetime is a datetime.date subclass.
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ExportError(_("data[{0}].{1} is not a finite number").format(index, name))
        return value
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            raise ExportError(_("data[{0}].{1} is not a finite number").format(index, name))
        return value
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, (Mapping, list, tuple)):
        # Lists, empty objects and objects nested deeper than MAX_FLATTEN_DEPTH.
        return clean_text(json.dumps(value, ensure_ascii=False, default=str))
    return clean_text(str(value))


def clean_text(value: str) -> str:
    """Drop characters that XML cannot store and replace unpaired surrogates."""
    return _ILLEGAL_XML_CHARACTERS.sub("", _SURROGATES.sub("\ufffd", value))


# ------------------------------------------------------------------------ render


def render(table: Table, file_format: str, title: str, subtitle: str) -> bytes:
    """Return the file content for ``table`` in ``file_format``."""
    if file_format == "csv":
        return render_csv(table)
    if file_format == "xlsx":
        return render_xlsx(table, title)
    if file_format == "docx":
        return render_docx(table, title, subtitle)
    if file_format == "pdf":
        return render_pdf(table, title, subtitle)
    raise ExportError(_("Unsupported file format: {0}").format(file_format))


def guard_formula(value: str) -> str:
    """Prefix text that a spreadsheet would run as a formula with an apostrophe."""
    return "'" + value if value.startswith(_FORMULA_PREFIXES) else value


def display_text(value: Any) -> str:
    """Text shown for a cell in CSV, DOCX and PDF."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool)


def render_csv(table: Table) -> bytes:
    """UTF-8 CSV with a byte order mark, so Excel reads non-ASCII text correctly."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([guard_formula(name) for name in table.columns])
    for row in table.rows:
        writer.writerow(
            [guard_formula(value) if isinstance(value, str) else display_text(value) for value in row]
        )
    return buffer.getvalue().encode("utf-8-sig")


def render_xlsx(table: Table, title: str) -> bytes:
    """One worksheet: a bold, frozen, filterable header row, then one row per record."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook(write_only=True)
    workbook.properties.title = title
    workbook.properties.creator = "ERP Intelligence"
    sheet = workbook.create_sheet(title=_sheet_title(title))

    for position, width in enumerate(_column_widths(table), start=1):
        sheet.column_dimensions[get_column_letter(position)].width = width
    sheet.freeze_panes = "A2"
    last_column = get_column_letter(len(table.columns))
    sheet.auto_filter.ref = f"A1:{last_column}{len(table.rows) + 1}"

    header_font = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="DDE4EE")
    header = []
    for name in table.columns:
        cell = _xlsx_text_cell(WriteOnlyCell(sheet), name)
        cell.font = header_font
        cell.fill = header_fill
        header.append(cell)
    sheet.append(header)

    for row in table.rows:
        sheet.append([_xlsx_cell(sheet, value, WriteOnlyCell) for value in row])

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _xlsx_cell(sheet, value: Any, cell_type) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if _is_number(value):
        if isinstance(value, int) and abs(value) > MAX_EXACT_EXCEL_INTEGER:
            return _xlsx_text_cell(cell_type(sheet), str(value))
        return value
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            return _xlsx_text_cell(cell_type(sheet), value.isoformat(sep=" "))
        return _xlsx_dated_cell(cell_type(sheet), value, "yyyy-mm-dd hh:mm:ss")
    if isinstance(value, datetime.date):
        return _xlsx_dated_cell(cell_type(sheet), value, "yyyy-mm-dd")
    parsed = _parse_iso(value)
    if isinstance(parsed, datetime.datetime):
        return _xlsx_dated_cell(cell_type(sheet), parsed, "yyyy-mm-dd hh:mm:ss")
    if isinstance(parsed, datetime.date):
        return _xlsx_dated_cell(cell_type(sheet), parsed, "yyyy-mm-dd")
    return _xlsx_text_cell(cell_type(sheet), value)


def _xlsx_text_cell(cell, value: str):
    # Assigning a string that starts with "=" makes openpyxl store a formula. Forcing the
    # type back to text stores it as plain text, which Excel shows but never runs.
    cell.value = value
    cell.data_type = "s"
    return cell


def _xlsx_dated_cell(cell, value: datetime.date, number_format: str):
    cell.value = value
    cell.number_format = number_format
    return cell


def _parse_iso(value: str) -> datetime.date | datetime.datetime | None:
    """A date or naive datetime written in ISO 8601, else ``None``."""
    try:
        if _ISO_DATE.fullmatch(value):
            return datetime.date.fromisoformat(value)
        if _ISO_DATETIME.fullmatch(value):
            return datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return None


def _sheet_title(title: str) -> str:
    sheet_title = _WHITESPACE.sub(" ", _SHEET_TITLE_FORBIDDEN.sub(" ", title)).strip().strip("'")
    sheet_title = sheet_title[:31].strip()
    return sheet_title or "Data"


def _column_widths(table: Table) -> list[float]:
    widths = []
    sample = table.rows[:_WIDTH_SAMPLE_ROWS]
    for position, name in enumerate(table.columns):
        longest = max(
            [len(name)]
            + [
                max((len(line) for line in display_text(row[position]).splitlines()), default=0)
                for row in sample
            ]
        )
        widths.append(float(min(max(longest + 2, _MIN_COLUMN_WIDTH), _MAX_COLUMN_WIDTH)))
    return widths


def render_docx(table: Table, title: str, subtitle: str) -> bytes:
    """Word document: heading, one summary line, then the data as a table."""
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt

    if len(table.columns) > MAX_DOCX_COLUMNS:
        raise ExportError(
            _("docx supports at most {0} columns; use xlsx or csv, or choose fewer columns").format(
                MAX_DOCX_COLUMNS
            )
        )

    document = Document()
    document.core_properties.title = title
    document.core_properties.author = "ERP Intelligence"
    section = document.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    if len(table.columns) >= LANDSCAPE_FROM_COLUMNS:
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width, section.page_height = section.page_height, section.page_width
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, side, Mm(12))
    document.styles["Normal"].font.size = Pt(8 if len(table.columns) >= LANDSCAPE_FROM_COLUMNS else 10)

    document.add_heading(clean_text(title), level=1)
    document.add_paragraph(clean_text(subtitle))
    if not table.rows:
        document.add_paragraph(_("No records."))

    grid = document.add_table(rows=1, cols=len(table.columns))
    grid.style = "Table Grid"
    header_row = grid.rows[0]
    # Repeat the header row at the top of every page.
    header_properties = header_row._tr.get_or_add_trPr()
    repeat = OxmlElement("w:tblHeader")
    repeat.set(qn("w:val"), "true")
    header_properties.append(repeat)
    for cell, name in zip(header_row.cells, table.columns):
        run = cell.paragraphs[0].add_run(name)
        run.bold = True

    for row in table.rows:
        for cell, value in zip(grid.add_row().cells, row):
            paragraph = cell.paragraphs[0]
            paragraph.add_run(display_text(value))
            if _is_number(value):
                paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def render_pdf(table: Table, title: str, subtitle: str) -> bytes:
    """PDF built from an HTML table by Frappe's wkhtmltopdf wrapper. Needs a site."""
    from frappe.utils.pdf import get_pdf

    landscape = len(table.columns) >= LANDSCAPE_FROM_COLUMNS
    options = {
        "page-size": "A4",
        "orientation": "Landscape" if landscape else "Portrait",
        "margin-top": "12mm",
        "margin-bottom": "15mm",
        "margin-left": "10mm",
        "margin-right": "10mm",
        "footer-right": "[page] / [topage]",
        "footer-font-size": "7",
    }
    return get_pdf(build_pdf_html(table, title, subtitle, landscape), options)


def build_pdf_html(table: Table, title: str, subtitle: str, landscape: bool = False) -> str:
    font_size = "7.5pt" if landscape else "9pt"
    header = "".join(f"<th>{html.escape(name)}</th>" for name in table.columns)
    body = []
    for row in table.rows:
        cells = "".join(
            f'<td class="num">{html.escape(display_text(value))}</td>'
            if _is_number(value)
            else f"<td>{html.escape(display_text(value))}</td>"
            for value in row
        )
        body.append(f"<tr>{cells}</tr>")
    if not table.rows:
        body.append(
            f'<tr><td colspan="{len(table.columns)}" class="empty">{html.escape(_("No records."))}</td></tr>'
        )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
body {{ font-family: "Noto Sans", "DejaVu Sans", "Helvetica Neue", Arial, sans-serif; font-size: {font_size}; color: #222; }}
h1 {{ font-size: 15pt; margin: 0 0 4px 0; }}
p.meta {{ color: #555; margin: 0 0 10px 0; }}
table {{ border-collapse: collapse; width: 100%; }}
thead {{ display: table-header-group; }}
tr {{ page-break-inside: avoid; }}
th, td {{ border: 1px solid #bbb; padding: 3px 5px; text-align: left; vertical-align: top; }}
th {{ background: #dde4ee; }}
td.num {{ text-align: right; white-space: nowrap; }}
td.empty {{ text-align: center; color: #777; }}
</style></head><body>
<h1>{html.escape(title)}</h1>
<p class="meta">{html.escape(subtitle)}</p>
<table><thead><tr>{header}</tr></thead><tbody>{"".join(body)}</tbody></table>
</body></html>"""


# ------------------------------------------------------------------------ service


class FileExportService:
    """Validate an export request, build the file and save it as a private File."""

    @classmethod
    def export(
        cls,
        *,
        data: Any,
        file_format: Any,
        file_name: Any,
        title: Any = None,
        columns: Any = None,
    ) -> dict[str, Any]:
        from erp_intelligence.services.config_service import ConfigService

        if not frappe.has_permission("File", "create"):
            frappe.throw(_("You do not have permission to create files."), frappe.PermissionError)

        file_format = normalize_file_format(file_format)
        full_name = build_file_name(file_name, file_format)
        title = normalize_title(title, full_name)
        limits = ConfigService.get_limits(*EXPORT_LIMIT_NAMES)
        max_records = (
            min(limits["export_records"], limits["export_document_records"])
            if file_format in DOCUMENT_FORMATS
            else limits["export_records"]
        )
        # Checked before measuring the payload, so an oversized list fails fast.
        check_records(data, max_records)
        size = payload_size(data)
        if size > limits["export_payload_bytes"]:
            raise ExportError(
                _("data is {0} bytes; at most {1} bytes can be exported in one call. Split it into several files.").format(
                    size, limits["export_payload_bytes"]
                )
            )

        table = tabulate(
            data,
            columns,
            max_records=max_records,
            max_columns=limits["export_columns"],
            max_cell_characters=limits["export_cell_characters"],
        )
        subtitle = cls._subtitle(len(table.rows))
        content = cls._build(table, file_format, title, subtitle)
        file_doc = cls._save(full_name, content)
        return {
            "success": True,
            "file_name": file_doc.file_name,
            "file_format": file_format,
            "total_records": len(table.rows),
            "total_columns": len(table.columns),
            "file_size": file_doc.file_size,
            "file_id": file_doc.name,
            "file_url": file_doc.file_url,
            "is_private": True,
            "download_url": download_url(file_doc.file_url),
        }

    @staticmethod
    def _subtitle(record_count: int) -> str:
        from frappe.utils import get_fullname, now_datetime

        records = _("1 record") if record_count == 1 else _("{0} records").format(record_count)
        return _("{0} · Generated {1} by {2}").format(
            records,
            now_datetime().strftime("%Y-%m-%d %H:%M"),
            get_fullname(frappe.session.user),
        )

    @staticmethod
    def _build(table: Table, file_format: str, title: str, subtitle: str) -> bytes:
        try:
            return render(table, file_format, title, subtitle)
        except ExportError:
            raise
        except Exception as exc:  # noqa: BLE001 - any library failure becomes a clear error
            # The traceback is logged without the data, which can be large and sensitive.
            frappe.log_error(title=_LOG_TITLE)
            raise ExportError(
                _("Could not generate the {0} file: {1}").format(file_format.upper(), _describe(exc))
            ) from None

    @staticmethod
    def _save(file_name: str, content: bytes, folder: str | None = None):
        """Store the content as a private File owned by the session user.

        Frappe's own File logic writes the file: it rejects files above the site's
        maximum size and adds a suffix when a file of the same name already exists, so
        an earlier export is never overwritten. ``folder`` (a File folder name such as
        ``Home/ERP Exports``) is optional; Frappe uses ``Home`` without it.
        """
        try:
            values = {
                "doctype": "File",
                "file_name": file_name,
                "is_private": 1,
                "content": content,
            }
            if folder:
                values["folder"] = folder
            file_doc = frappe.get_doc(values)
            file_doc.insert()
        except (frappe.ValidationError, frappe.PermissionError):
            raise
        except Exception as exc:  # noqa: BLE001
            frappe.log_error(title=_LOG_TITLE)
            raise ExportError(_("Could not save the file: {0}").format(_describe(exc))) from None
        return file_doc


def download_url(file_url: str) -> str:
    """Absolute URL of a stored file, with the path percent-encoded."""
    from frappe.utils import get_url

    return get_url(quote(file_url, safe="/"))


def _describe(exc: Exception) -> str:
    message = str(exc).strip()
    return message[:300] if message else type(exc).__name__
