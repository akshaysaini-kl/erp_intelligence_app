"""Count, sample and export ERP records on the server, without sending rows to the agent.

``export_records`` answers one request in one of four modes:

* ``count``: how many documents, and how many rows, match. No rows are returned.
* ``sample``: the first few rows, with exactly the columns the file will have.
* ``export``: every matching row, written to a private CSV or XLSX File. Only the
  download link and the totals are returned. A large export runs as a background job.
* ``status``: the state of such a job, and its download link once it is done.

With ``group_by`` and/or ``aggregations`` the output is one row per group instead of
one row per record (for example quantity sold per item over invoice lines). Groups are
built on the server from the same permission-checked rows, then sorted and cut to
``limit``, so a ranking of any length can be exported without passing through the agent.

A request names one top-level DocType (the parent) and, optionally, one of its child
tables. With a child table, one output row is one child row, and the requested parent
fields are repeated on every row (for example customer and PO number on every order
line).

Reading rules, the same as the other ERP Intelligence read tools:

* Every field and filter is validated by ``QueryValidator`` (field policy, operators,
  value types, limits), for the parent and for the child table.
* Every read is ``frappe.get_list`` as the session user, without ``ignore_permissions``,
  so role permissions, User Permissions, owner rules, shares and permission query
  conditions apply. Child rows are read only for parents that read returned.
* Parents are read with keyset paging on ``name``, never with an offset.

The only thing the service ever writes is the File of an export (plus its folder on
first use). Row conditions (``qty > delivered_qty``) and computed columns
(``qty - delivered_qty``) compare or combine two validated fields of the same row in
Python. No SQL or code from the request is ever run.
"""

import datetime
import decimal
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import frappe
from frappe import _

from erp_intelligence.services.aggregate_service import AggregateService
from erp_intelligence.services.config_service import ConfigService
from erp_intelligence.services.file_export_service import (
    ExportError,
    FileExportService,
    Table,
    build_file_name,
    clean_text,
    download_url,
    normalize_title,
    render,
)
from erp_intelligence.services.metadata_service import MetadataService
from erp_intelligence.services.query_validator import QueryValidator
from erp_intelligence.utils.constants import RECORD_EXPORT_LIMIT_NAMES

MODES = ("count", "sample", "export", "status")
FILE_FORMATS = ("xlsx", "csv")
DEFAULT_SAMPLE_SIZE = 5
MAX_SAMPLE_SIZE = 20
MAX_ROW_CONDITIONS = 5
MAX_COMPUTED_COLUMNS = 5
MAX_SORT_COLUMNS = 3
MAX_GROUP_BY = 5
MAX_AGGREGATIONS = 10
AGGREGATE_OPERATIONS = ("sum", "count", "count_distinct", "avg", "min", "max")
_NUMBER_AGGREGATES = frozenset({"sum", "avg"})

# Exports are saved in this File folder, so the daily cleanup deletes only them.
EXPORT_FOLDER_NAME = "ERP Exports"
EXPORT_FOLDER = f"Home/{EXPORT_FOLDER_NAME}"

JOB_QUEUE = "long"
JOB_STATUS_SECONDS = 2 * 24 * 60 * 60
_JOB_CACHE_PREFIX = "erp_intelligence:export_records:job:"
_LOG_TITLE = "export_records"

_NUMBER_TYPES = frozenset(
    {"Int", "Long Int", "Float", "Currency", "Percent", "Duration", "Rating", "Check"}
)
_TEXT_TYPES = frozenset(
    {"Data", "Link", "Select", "Dynamic Link", "Autocomplete", "Phone", "Small Text", "Text"}
)
_COMPARISON_OPERATORS = frozenset({"=", "!=", ">", ">=", "<", "<="})
_TEXT_OPERATORS = frozenset({"=", "!="})
_COMPUTED_OPERATIONS = frozenset({"subtract", "add"})


class RecordExportError(ExportError):
    """The request cannot be answered as asked. The message says why."""


# ---------------------------------------------------------------------- the plan


@dataclass(frozen=True)
class Column:
    """One output column."""

    name: str  # key in sample records and the name used by ``columns`` and ``sort``
    header: str  # column heading in the file
    source: str  # "parent", "child" or "computed"
    fieldname: str | None = None
    operation: str | None = None
    operands: tuple[str, ...] = ()  # computed: two row fields; aggregate: one row column or none


@dataclass(frozen=True)
class Condition:
    field: str
    operator: str
    compare_to: str
    family: str  # "number", "date", "datetime" or "text"


@dataclass(frozen=True)
class Plan:
    doctype: str
    parent_filters: tuple[tuple[Any, ...], ...]
    parent_fields: tuple[str, ...]  # read from the parent, "name" first
    child_table: str | None
    child_doctype: str | None
    child_filters: tuple[tuple[Any, ...], ...]
    child_fields: tuple[str, ...]  # read from the child, "parent" and "idx" included
    conditions: tuple[Condition, ...]
    columns: tuple[Column, ...]
    sort: tuple[tuple[str, bool], ...]  # (column name, descending)
    number_fields: frozenset[str]  # row fields whose empty value counts as 0
    row_columns: tuple[Column, ...] = ()  # columns of one record row (before grouping)
    group_by: tuple[str, ...] = ()  # row column names; with aggregations, the plan is grouped
    aggregations: tuple[Column, ...] = ()
    limit: int | None = None  # rows of the file (after grouping and sort)

    @property
    def grouped(self) -> bool:
        return bool(self.group_by or self.aggregations)


@dataclass
class Deadline:
    seconds: int
    started: float = field(default_factory=time.monotonic)

    def check(self, step: str) -> None:
        if time.monotonic() - self.started > self.seconds:
            raise TimeoutError(step)


@dataclass
class ScanResult:
    parent_count: int = 0
    rows_scanned: int = 0
    row_count: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)
    stopped_early: bool = False
    groups: dict[tuple[Any, ...], dict[str, Any]] = field(default_factory=dict)


# ---------------------------------------------------------------------- service


class RecordExportService:
    """Plan and run one count, sample, export or status request."""

    @classmethod
    def run(cls, request: Mapping[str, Any]) -> dict[str, Any]:
        mode = request.get("mode")
        if mode not in MODES:
            raise RecordExportError(_("mode must be one of: {0}").format(", ".join(MODES)))
        if mode == "status":
            return cls.job_status(request.get("job_id"))
        if "joins" in request:
            # Requests across DocTypes run as one SQL query (record_query_service).
            from erp_intelligence.services.record_query_service import RecordQueryService

            return RecordQueryService.run(request)

        limits = ConfigService.get_limits(*RECORD_EXPORT_LIMIT_NAMES)
        plan = cls.build_plan(request, limits)
        try:
            if mode == "count":
                return cls._count(plan, limits)
            if mode == "sample":
                return cls._sample(plan, request.get("sample_size"), limits)
        except TimeoutError as exc:
            raise RecordExportError(
                _("The request took too long while {0}. Narrow the filters and try again.").format(exc)
            ) from None
        return cls._export(plan, request, limits)

    # ------------------------------------------------------------------ count

    @classmethod
    def _count(cls, plan: Plan, limits: Mapping[str, int]) -> dict[str, Any]:
        if plan.child_table is None and not plan.conditions and not plan.grouped:
            # A plain document count is one permission-aware COUNT query.
            count = cls._count_documents(plan)
            result = ScanResult(parent_count=count, rows_scanned=count, row_count=count)
        else:
            result = cls._scan(
                plan,
                limits,
                Deadline(limits["records_export_sync_seconds"]),
                keep_rows=plan.grouped,
            )
        response = {
            "success": True,
            "mode": "count",
            "doctype": plan.doctype,
            "child_table": plan.child_table,
            "document_count": result.parent_count,
            "row_count": result.row_count,
            "rows_scanned": result.rows_scanned,
            "row_limit": limits["records_export_rows"],
            "background_above_rows": limits["records_export_sync_rows"],
        }
        if plan.grouped:
            response["group_count"] = len(result.rows)
        return response

    @staticmethod
    def _count_documents(plan: Plan) -> int:
        response = AggregateService.aggregate_records(
            {
                "doctype": plan.doctype,
                "aggregations": [{"operation": "count", "field": "name"}],
                "filters": [
                    {"field": item[1], "operator": item[2], "value": item[3]}
                    for item in plan.parent_filters
                ],
            }
        )
        results = response.get("results") if isinstance(response, Mapping) else None
        if not isinstance(results, list) or len(results) != 1:
            raise RecordExportError(_("The document count returned an invalid result"))
        value = results[0].get("aggregation_1")
        return int(value or 0)

    # ----------------------------------------------------------------- sample

    @classmethod
    def _sample(cls, plan: Plan, sample_size: Any, limits: Mapping[str, int]) -> dict[str, Any]:
        size = DEFAULT_SAMPLE_SIZE if sample_size is None else sample_size
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_SAMPLE_SIZE:
            raise RecordExportError(
                _("sample_size must be a whole number from 1 to {0}").format(MAX_SAMPLE_SIZE)
            )
        result = cls._scan(
            plan,
            limits,
            Deadline(limits["records_export_sync_seconds"]),
            keep_rows=True,
            stop_after=None if plan.grouped else size + 1,
        )
        rows = cls._sorted(plan, result.rows) if plan.grouped else result.rows
        total = len(rows) if plan.grouped else result.row_count
        if plan.limit is not None:
            rows = rows[: plan.limit]
            total = min(total, plan.limit)
        records = [
            {column.name: _json_value(row.get(column.name)) for column in plan.columns}
            for row in rows[:size]
        ]
        response = {
            "success": True,
            "mode": "sample",
            "doctype": plan.doctype,
            "child_table": plan.child_table,
            "columns": [
                {"name": column.name, "header": column.header, "source": column.source}
                for column in plan.columns
            ],
            "records": records,
            "returned_count": len(records),
            "has_more": total > size,
            "note": (
                "Grouped rows are sorted and cut to limit exactly as in the file."
                if plan.grouped
                else "Sample rows are the first matches by document name; sort applies to the file only."
            ),
        }
        if plan.grouped:
            response.update({"group_count": total, "rows_aggregated": result.row_count})
        return response

    # ----------------------------------------------------------------- export

    @classmethod
    def _export(
        cls, plan: Plan, request: Mapping[str, Any], limits: Mapping[str, int]
    ) -> dict[str, Any]:
        options = cls._file_options(request)
        if not frappe.has_permission("File", "create"):
            frappe.throw(_("You do not have permission to create files."), frappe.PermissionError)

        sync_rows = min(limits["records_export_sync_rows"], limits["records_export_rows"])
        try:
            result = cls._scan(
                plan,
                limits,
                Deadline(limits["records_export_sync_seconds"]),
                keep_rows=True,
                # Grouped rows are held as groups, so only the time limit sends them to the background.
                stop_after=None if plan.grouped else sync_rows + 1,
            )
        except TimeoutError:
            return cls._enqueue(request, _("reading the rows takes longer than one request allows"))
        if result.stopped_early:
            return cls._enqueue(
                request,
                _("more than {0} rows match, so the file is built in the background").format(sync_rows),
            )
        return cls._write_file(plan, result, options, limits)

    @classmethod
    def _write_file(
        cls,
        plan: Plan,
        result: ScanResult,
        options: Mapping[str, Any],
        limits: Mapping[str, int],
    ) -> dict[str, Any]:
        if not result.rows:
            raise RecordExportError(
                _("No rows match, so no file was created. Tell the user that nothing matched.")
            )
        rows = cls._sorted(plan, result.rows)
        if plan.limit is not None:
            rows = rows[: plan.limit]
        max_cell = limits["export_cell_characters"]
        table = Table(
            columns=tuple(column.header for column in plan.columns),
            rows=tuple(
                tuple(_cell(row.get(column.name), max_cell) for column in plan.columns)
                for row in rows
            ),
        )
        subtitle = FileExportService._subtitle(len(table.rows))
        try:
            content = render(table, options["file_format"], options["title"], subtitle)
        except ExportError:
            raise
        except Exception:  # noqa: BLE001 - any library failure becomes a clear error
            frappe.log_error(title=_LOG_TITLE)
            raise RecordExportError(_("Could not generate the file")) from None
        folder = ensure_export_folder()
        file_doc = FileExportService._save(options["file_name"], content, folder=folder)
        return {
            "success": True,
            "mode": "export",
            "status": "completed",
            "doctype": plan.doctype,
            "child_table": plan.child_table,
            "file_name": file_doc.file_name,
            "file_format": options["file_format"],
            "total_records": len(table.rows),
            "document_count": result.parent_count,
            "total_columns": len(table.columns),
            "file_size": file_doc.file_size,
            "file_id": file_doc.name,
            "is_private": True,
            "deleted_after_days": limits["records_export_retention_days"],
            "download_url": download_url(file_doc.file_url),
            **(
                {"group_count": len(result.rows), "rows_aggregated": result.row_count}
                if plan.grouped
                else {}
            ),
        }

    @staticmethod
    def _file_options(request: Mapping[str, Any]) -> dict[str, Any]:
        file_format = request.get("file_format", "xlsx")
        if file_format not in FILE_FORMATS:
            raise RecordExportError(
                _("file_format must be one of: {0}").format(", ".join(FILE_FORMATS))
            )
        if "file_name" not in request:
            raise RecordExportError(_("Missing required argument for export: file_name"))
        file_name = build_file_name(request.get("file_name"), file_format)
        return {
            "file_format": file_format,
            "file_name": file_name,
            "title": normalize_title(request.get("title"), file_name),
        }

    # ------------------------------------------------------- background jobs

    @classmethod
    def _enqueue(cls, request: Mapping[str, Any], reason: str) -> dict[str, Any]:
        limits = ConfigService.get_limits("records_export_job_seconds")
        job_id = frappe.generate_hash(length=16)
        owner = frappe.session.user
        _set_job(job_id, {"status": "queued", "owner": owner, "reason": reason})
        frappe.enqueue(
            "erp_intelligence.services.record_export_service.run_export_job",
            queue=JOB_QUEUE,
            timeout=limits["records_export_job_seconds"] + 120,
            export_id=job_id,
            request=dict(request),
            enqueue_after_commit=True,
        )
        return {
            "success": True,
            "mode": "export",
            "status": "queued",
            "job_id": job_id,
            "reason": reason,
            "next_step": "Call export_records with mode status and this job_id to get the download link.",
        }

    @classmethod
    def run_job(cls, job_id: str, request: Mapping[str, Any]) -> None:
        owner = frappe.session.user
        _set_job(job_id, {"status": "running", "owner": owner})
        try:
            if "joins" in request:
                from erp_intelligence.services.record_query_service import RecordQueryService

                outcome = RecordQueryService.run_job(request)
                frappe.db.commit()
                _set_job(job_id, {"status": "completed", "owner": owner, "result": outcome})
                return
            limits = ConfigService.get_limits(*RECORD_EXPORT_LIMIT_NAMES)
            plan = cls.build_plan(request, limits)
            options = cls._file_options(request)
            result = cls._scan(
                plan,
                limits,
                Deadline(limits["records_export_job_seconds"]),
                keep_rows=True,
                stop_after=None if plan.grouped else limits["records_export_rows"] + 1,
            )
            if result.stopped_early:
                raise RecordExportError(
                    _(
                        "More than {0} rows match; one file holds at most {0}. Narrow the "
                        "filters, for example by date or customer, and export in parts."
                    ).format(limits["records_export_rows"])
                )
            outcome = cls._write_file(plan, result, options, limits)
            frappe.db.commit()
            _set_job(job_id, {"status": "completed", "owner": owner, "result": outcome})
        except TimeoutError as exc:
            frappe.db.rollback()
            _set_job(
                job_id,
                {
                    "status": "failed",
                    "owner": owner,
                    "error": _("The export took too long while {0}. Narrow the filters.").format(exc),
                },
            )
        except Exception as exc:  # noqa: BLE001 - every failure is reported to the agent
            frappe.db.rollback()
            if not isinstance(exc, (frappe.ValidationError, frappe.PermissionError)):
                frappe.log_error(title=_LOG_TITLE)
            _set_job(
                job_id,
                {"status": "failed", "owner": owner, "error": str(exc)[:500] or type(exc).__name__},
            )

    @staticmethod
    def job_status(job_id: Any) -> dict[str, Any]:
        if not isinstance(job_id, str) or not job_id.isalnum() or len(job_id) > 32:
            raise RecordExportError(_("job_id is missing or invalid"))
        job = frappe.cache().get_value(_JOB_CACHE_PREFIX + job_id)
        # A job of another user is reported exactly like one that does not exist.
        if not isinstance(job, Mapping) or job.get("owner") != frappe.session.user:
            raise RecordExportError(_("No export job {0} was found for this user").format(job_id))
        response = {"success": True, "mode": "status", "job_id": job_id, "status": job["status"]}
        if job.get("result"):
            response.update({k: v for k, v in job["result"].items() if k not in {"mode", "status"}})
        if job.get("error"):
            response["error"] = job["error"]
        return response

    # ------------------------------------------------------------------- scan

    @classmethod
    def _scan(
        cls,
        plan: Plan,
        limits: Mapping[str, int],
        deadline: Deadline,
        *,
        keep_rows: bool,
        stop_after: int | None = None,
    ) -> ScanResult:
        """Read parents page by page (keyset on name), then their child rows.

        ``stop_after`` ends the scan once that many matching rows are held; the
        result is then marked ``stopped_early`` and its counts are partial.
        """
        result = ScanResult()
        parent_scan = limits["records_export_parent_scan"]
        row_scan = limits["records_export_row_scan"]
        batch = limits["records_export_parent_batch"]
        last: str | None = None
        seen: set[str] = set()
        while True:
            deadline.check(_("reading documents"))
            filters = [list(item) for item in plan.parent_filters]
            if last is not None:
                filters.append([plan.doctype, "name", ">", last])
            parents = cls._get_list(
                plan.doctype,
                fields=list(plan.parent_fields),
                filters=filters,
                order_by="`name` asc",
                limit=batch,
            )
            if not parents:
                break
            if result.parent_count + len(parents) > parent_scan:
                raise RecordExportError(
                    _(
                        "More than {0} documents match. Narrow the filters, for example by "
                        "date, and count again."
                    ).format(parent_scan)
                )
            result.parent_count += len(parents)
            for parent in parents:
                name = parent.get("name")
                if not isinstance(name, str) or not name or name in seen:
                    # A repeated name means keyset paging is not advancing.
                    raise RecordExportError(_("Document paging did not advance"))
                seen.add(name)
            last = parents[-1]["name"]

            if plan.child_table is None:
                candidates = parents
            else:
                deadline.check(_("reading rows"))
                children = cls._get_child_rows(plan, parents, row_scan - result.rows_scanned)
                by_name = {parent["name"]: parent for parent in parents}
                candidates = []
                for child in children:
                    parent = by_name.get(child.get("parent"))
                    if parent is None:
                        raise RecordExportError(_("A row was returned for an unexpected document"))
                    candidates.append(_merge(plan, parent, child))
            result.rows_scanned += len(candidates)
            if result.rows_scanned > row_scan:
                raise RecordExportError(
                    _("More than {0} rows would have to be read. Narrow the filters.").format(row_scan)
                )

            for row in candidates:
                if not _matches(plan, row):
                    continue
                result.row_count += 1
                if keep_rows:
                    _add_computed(plan, row)
                    if plan.grouped:
                        _accumulate(plan, result.groups, row)
                        if len(result.groups) > limits["records_export_rows"]:
                            raise RecordExportError(
                                _("More than {0} groups match. Narrow the filters.").format(
                                    limits["records_export_rows"]
                                )
                            )
                    else:
                        result.rows.append(row)
                if stop_after is not None and result.row_count >= stop_after:
                    result.stopped_early = True
                    return result
            if len(parents) < batch:
                break
        if plan.grouped and keep_rows:
            result.rows = _finish_groups(plan, result.groups)
        return result

    @classmethod
    def _get_child_rows(
        cls, plan: Plan, parents: list[Mapping[str, Any]], remaining: int
    ) -> list[dict[str, Any]]:
        names = [parent["name"] for parent in parents]
        filters = [list(item) for item in plan.child_filters] + [
            [plan.child_doctype, "parent", "in", names],
            [plan.child_doctype, "parenttype", "=", plan.doctype],
            [plan.child_doctype, "parentfield", "=", plan.child_table],
        ]
        rows = cls._get_list(
            plan.child_doctype,
            fields=list(plan.child_fields),
            filters=filters,
            order_by="`parent` asc, `idx` asc",
            limit=max(remaining, 0) + 1,
            parent_doctype=plan.doctype,
        )
        return rows

    @staticmethod
    def _get_list(
        doctype: str,
        *,
        fields: list[str],
        filters: list[list[Any]],
        order_by: str,
        limit: int,
        parent_doctype: str | None = None,
    ) -> list[dict[str, Any]]:
        options: dict[str, Any] = {
            "fields": fields,
            "filters": filters,
            "order_by": order_by,
            "limit_start": 0,
            "limit_page_length": limit,
            "as_list": False,
            "strict": True,
        }
        if parent_doctype:
            options["parent_doctype"] = parent_doctype
        # Permissions stay on: get_list runs for the session user without
        # ignore_permissions.
        rows = frappe.get_list(doctype, **options)
        if not isinstance(rows, list) or len(rows) > limit:
            raise RecordExportError(_("A read returned an invalid result"))
        for row in rows:
            if not isinstance(row, Mapping) or any(name not in row for name in fields):
                frappe.throw(_("Requested fields are no longer permitted"), frappe.PermissionError)
        return rows

    @staticmethod
    def _sorted(plan: Plan, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Stable sorts applied from the last key to the first. Empty values go last.
        for name, descending in reversed(plan.sort):
            present = [row for row in rows if row.get(name) not in (None, "")]
            empty = [row for row in rows if row.get(name) in (None, "")]
            present.sort(key=lambda row: _sort_key(row.get(name)), reverse=descending)
            rows = present + empty
        return rows

    # ------------------------------------------------------------------ plan

    @classmethod
    def build_plan(cls, request: Mapping[str, Any], limits: Mapping[str, int]) -> Plan:
        doctype = request.get("doctype")
        parent_meta = MetadataService.get_doctype_metadata(doctype)
        if parent_meta["istable"]:
            raise RecordExportError(
                _("{0} is a child table. Give its parent DocType and child_table instead.").format(
                    parent_meta["doctype"]
                )
            )
        doctype = parent_meta["doctype"]
        parent_types = _field_types(parent_meta)

        child_table = request.get("child_table")
        child_doctype = None
        child_types: dict[str, str] = {}
        child_label = None
        if child_table is not None:
            child_doctype, child_label = _resolve_child_table(parent_meta, child_table)
            child_types = _field_types(MetadataService.get_doctype_metadata(child_doctype))
        row_types = child_types if child_table else parent_types

        fields = _name_list(request.get("fields"), "fields", required=request.get("mode") != "count")
        child_fields = _name_list(request.get("child_fields"), "child_fields")
        if child_table is None and child_fields:
            raise RecordExportError(_("child_fields needs child_table"))
        if child_table is None and request.get("child_filters"):
            raise RecordExportError(_("child_filters needs child_table"))
        if child_table is not None and request.get("mode") in {"sample", "export"} and not child_fields:
            raise RecordExportError(_("child_fields is required with child_table"))

        conditions = _conditions(request.get("row_conditions"), row_types)
        computed = _computed(request.get("computed_columns"), row_types)
        row_fields_needed = {c.field for c in conditions} | {c.compare_to for c in conditions}
        row_fields_needed |= {name for column in computed for name in column.operands}

        # Parent: requested fields, plus condition and computed fields without a child table.
        parent_read = ["name", *[f for f in fields if f != "name"]]
        if child_table is None:
            parent_read += sorted(row_fields_needed - set(parent_read))
        parent_plan = QueryValidator.validate_query(
            {
                "doctype": doctype,
                "fields": parent_read,
                "filters": request.get("filters") or [],
                "page_length": 1,
            }
        )

        child_read: list[str] = []
        child_filters: list[list[Any]] = []
        if child_table is not None:
            child_read = ["parent", "idx", *[f for f in child_fields if f not in {"parent", "idx"}]]
            child_read += sorted(row_fields_needed - set(child_read))
            child_plan = QueryValidator.validate_query(
                {
                    "doctype": child_doctype,
                    "parent_doctype": doctype,
                    "parent_fieldname": child_table,
                    "fields": child_read,
                    "filters": request.get("child_filters") or [],
                    "page_length": 1,
                },
                parent_names_required=False,
            )
            child_filters = [
                [child_doctype, item["field"], item["operator"], item["value"]]
                for item in child_plan["filters"]
            ]

        columns = _columns(
            parent_meta,
            fields,
            child_doctype,
            child_label,
            child_table,
            child_fields,
            computed,
        )
        row_columns = columns
        group_by, aggregations = _grouping(
            request.get("group_by"), request.get("aggregations"), columns, parent_types, child_types
        )
        if group_by or aggregations:
            by_name = {column.name: column for column in columns}
            columns = (*(by_name[name] for name in group_by), *aggregations)
        limit = _limit(request.get("limit"), limits["records_export_rows"])
        columns = _select_columns(columns, request.get("columns"), limits["export_columns"])
        if not (group_by or aggregations):
            row_columns = columns
        sort = _sort(request.get("sort"), columns)
        number_fields = frozenset(name for name, kind in row_types.items() if kind in _NUMBER_TYPES)
        return Plan(
            doctype=doctype,
            parent_filters=tuple(
                (doctype, item["field"], item["operator"], item["value"])
                for item in parent_plan["filters"]
            ),
            parent_fields=tuple(parent_read),
            child_table=child_table,
            child_doctype=child_doctype,
            child_filters=tuple(tuple(item) for item in child_filters),
            child_fields=tuple(child_read),
            conditions=conditions,
            columns=columns,
            sort=sort,
            number_fields=number_fields,
            row_columns=row_columns,
            group_by=group_by,
            aggregations=aggregations,
            limit=limit,
        )


# ------------------------------------------------------------- plan helpers


def _field_types(metadata: Mapping[str, Any]) -> dict[str, str]:
    return {
        item["fieldname"]: item.get("fieldtype")
        for item in metadata["fields"]
        if isinstance(item, Mapping) and isinstance(item.get("fieldname"), str)
    }


def _field_labels(metadata: Mapping[str, Any]) -> dict[str, str]:
    return {
        item["fieldname"]: (item.get("label") or item["fieldname"])
        for item in metadata["fields"]
        if isinstance(item, Mapping) and isinstance(item.get("fieldname"), str)
    }


def _resolve_child_table(parent_meta: Mapping[str, Any], child_table: Any) -> tuple[str, str]:
    if not isinstance(child_table, str) or not child_table:
        raise RecordExportError(_("child_table must be the fieldname of a table, for example items"))
    for item in parent_meta["fields"]:
        if item.get("fieldname") == child_table:
            if item.get("fieldtype") != "Table" or not item.get("child_doctype"):
                break
            tables = MetadataService.get_child_table_fieldnames(
                parent_meta["doctype"], item["child_doctype"]
            )
            if len(tables) != 1:
                raise RecordExportError(
                    _("{0} is used by more than one table of {1}; this is not supported").format(
                        item["child_doctype"], parent_meta["doctype"]
                    )
                )
            return item["child_doctype"], item.get("label") or child_table
    raise RecordExportError(
        _("{0} is not a child table of {1}").format(child_table, parent_meta["doctype"])
    )


def _name_list(value: Any, argument: str, *, required: bool = False) -> list[str]:
    if value is None:
        if required:
            raise RecordExportError(_("{0} is required").format(argument))
        return []
    if not isinstance(value, list) or (required and not value):
        raise RecordExportError(_("{0} must be a non-empty list of fieldnames").format(argument))
    if not all(isinstance(name, str) and name for name in value):
        raise RecordExportError(_("{0} must contain fieldnames").format(argument))
    if len(set(value)) != len(value):
        raise RecordExportError(_("{0} must not contain duplicates").format(argument))
    return list(value)


def _family(fieldtype: str | None) -> str | None:
    if fieldtype in _NUMBER_TYPES:
        return "number"
    if fieldtype == "Date":
        return "date"
    if fieldtype == "Datetime":
        return "datetime"
    if fieldtype in _TEXT_TYPES:
        return "text"
    return None


def _conditions(value: Any, row_types: Mapping[str, str]) -> tuple[Condition, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_ROW_CONDITIONS:
        raise RecordExportError(
            _("row_conditions must be a list of at most {0} conditions").format(MAX_ROW_CONDITIONS)
        )
    conditions = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"field", "operator", "compare_to"}:
            raise RecordExportError(
                _("Each row condition must contain only field, operator and compare_to")
            )
        left, operator, right = item["field"], item["operator"], item["compare_to"]
        if operator not in _COMPARISON_OPERATORS:
            raise RecordExportError(
                _("Row condition operator must be one of: {0}").format(
                    ", ".join(sorted(_COMPARISON_OPERATORS))
                )
            )
        for name in (left, right):
            if not isinstance(name, str) or name not in row_types:
                raise RecordExportError(_("Unknown field in row condition: {0}").format(name))
        family = _family(row_types[left])
        if family is None or family != _family(row_types[right]):
            raise RecordExportError(
                _("A row condition compares two fields of the same kind (number, date or text): {0}, {1}").format(
                    left, right
                )
            )
        if family == "text" and operator not in _TEXT_OPERATORS:
            raise RecordExportError(_("Text fields can only be compared with = or !="))
        conditions.append(Condition(left, operator, right, family))
    return tuple(conditions)


def _computed(value: Any, row_types: Mapping[str, str]) -> list[Column]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_COMPUTED_COLUMNS:
        raise RecordExportError(
            _("computed_columns must be a list of at most {0} columns").format(MAX_COMPUTED_COLUMNS)
        )
    columns = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) - {"name", "operation", "fields", "header"} or not {
            "name",
            "operation",
            "fields",
        } <= set(item):
            raise RecordExportError(
                _("Each computed column needs name, operation and fields, and may have header")
            )
        name, operation, operands = item["name"], item["operation"], item["fields"]
        if not isinstance(name, str) or not name.replace("_", "").isalnum() or not name[0].isalpha():
            raise RecordExportError(_("Computed column name must be letters, digits and _: {0}").format(name))
        if operation not in _COMPUTED_OPERATIONS:
            raise RecordExportError(_("Computed column operation must be subtract or add"))
        if not isinstance(operands, list) or len(operands) != 2:
            raise RecordExportError(_("A computed column takes exactly two fields"))
        for operand in operands:
            if not isinstance(operand, str) or _family(row_types.get(operand)) != "number":
                raise RecordExportError(
                    _("Computed columns use number fields only: {0}").format(operand)
                )
        header = item.get("header") or name
        if not isinstance(header, str) or not header.strip():
            raise RecordExportError(_("Computed column header must be text"))
        columns.append(
            Column(
                name=name,
                header=clean_text(header.strip())[:140],
                source="computed",
                operation=operation,
                operands=tuple(operands),
            )
        )
    return columns


def _columns(
    parent_meta: Mapping[str, Any],
    fields: list[str],
    child_doctype: str | None,
    child_label: str | None,
    child_table: str | None,
    child_fields: list[str],
    computed: list[Column],
) -> tuple[Column, ...]:
    parent_labels = _field_labels(parent_meta)
    columns: list[Column] = []
    output_fields = fields if not child_table or "name" in fields else ["name", *fields]
    for name in output_fields:
        columns.append(Column(name, parent_labels.get(name, name), "parent", fieldname=name))
    if child_doctype:
        child_labels = _field_labels(MetadataService.get_doctype_metadata(child_doctype))
        taken = {column.name for column in columns}
        for name in child_fields:
            key = f"{child_table}.{name}" if name in taken else name
            columns.append(Column(key, child_labels.get(name, name), "child", fieldname=name))
    names = {column.name for column in columns}
    for column in computed:
        if column.name in names:
            raise RecordExportError(_("Computed column name is already used: {0}").format(column.name))
        names.add(column.name)
        columns.append(column)
    # A heading that is already used gets the table label added, then a number.
    used: set[str] = set()
    unique = []
    for column in columns:
        header = column.header
        if header in used and column.source == "child" and child_label:
            header = f"{header} ({child_label})"
        number = 2
        base = header
        while header in used:
            header = f"{base} ({number})"
            number += 1
        used.add(header)
        unique.append(
            Column(column.name, header, column.source, column.fieldname, column.operation, column.operands)
        )
    return tuple(unique)


def _select_columns(columns: tuple[Column, ...], selected: Any, maximum: int) -> tuple[Column, ...]:
    if selected is not None:
        names = _name_list(selected, "columns", required=True)
        by_name = {column.name: column for column in columns}
        missing = [name for name in names if name not in by_name]
        if missing:
            raise RecordExportError(
                _("columns not found: {0}. Available: {1}").format(
                    ", ".join(missing), ", ".join(by_name)
                )
            )
        columns = tuple(by_name[name] for name in names)
    if len(columns) > maximum:
        raise RecordExportError(_("At most {0} columns can be exported").format(maximum))
    return columns


def _sort(value: Any, columns: tuple[Column, ...]) -> tuple[tuple[str, bool], ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_SORT_COLUMNS:
        raise RecordExportError(
            _("sort must be a list of at most {0} entries").format(MAX_SORT_COLUMNS)
        )
    names = {column.name for column in columns}
    result = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"column", "direction"}:
            raise RecordExportError(_("Each sort entry must contain only column and direction"))
        if item["column"] not in names:
            raise RecordExportError(_("sort column is not an output column: {0}").format(item["column"]))
        if item["direction"] not in {"asc", "desc"}:
            raise RecordExportError(_("Sort direction must be asc or desc"))
        result.append((item["column"], item["direction"] == "desc"))
    return tuple(result)


def _column_family(
    column: Column, parent_types: Mapping[str, str], child_types: Mapping[str, str]
) -> str | None:
    if column.source == "computed":
        return "number"
    types = child_types if column.source == "child" else parent_types
    return _family(types.get(column.fieldname))


def _grouping(
    group_value: Any,
    aggregation_value: Any,
    columns: tuple[Column, ...],
    parent_types: Mapping[str, str],
    child_types: Mapping[str, str],
) -> tuple[tuple[str, ...], tuple[Column, ...]]:
    """Validate ``group_by`` and ``aggregations`` against the record row columns."""
    by_name = {column.name: column for column in columns}
    group_by = _name_list(group_value, "group_by")
    if len(group_by) > MAX_GROUP_BY:
        raise RecordExportError(_("group_by takes at most {0} columns").format(MAX_GROUP_BY))
    missing = [name for name in group_by if name not in by_name]
    if missing:
        raise RecordExportError(
            _("group_by columns not found: {0}. Available: {1}").format(
                ", ".join(missing), ", ".join(by_name)
            )
        )
    if aggregation_value is None:
        return tuple(group_by), ()
    if not isinstance(aggregation_value, list) or not 1 <= len(aggregation_value) <= MAX_AGGREGATIONS:
        raise RecordExportError(
            _("aggregations must be a list of 1 to {0} entries").format(MAX_AGGREGATIONS)
        )
    names = set(group_by)
    result = []
    for item in aggregation_value:
        if (
            not isinstance(item, Mapping)
            or set(item) - {"name", "operation", "field", "header"}
            or not {"name", "operation"} <= set(item)
        ):
            raise RecordExportError(
                _("Each aggregation needs name and operation, and may have field and header")
            )
        name, operation, source = item["name"], item["operation"], item.get("field")
        if not isinstance(name, str) or not name.replace("_", "").isalnum() or not name[0].isalpha():
            raise RecordExportError(_("Aggregation name must be letters, digits and _: {0}").format(name))
        if name in names or name in by_name:
            raise RecordExportError(_("Aggregation name is already used: {0}").format(name))
        names.add(name)
        if operation not in AGGREGATE_OPERATIONS:
            raise RecordExportError(
                _("Aggregation operation must be one of: {0}").format(", ".join(AGGREGATE_OPERATIONS))
            )
        if source is None:
            if operation != "count":
                raise RecordExportError(_("Aggregation {0} needs a field").format(name))
            operands: tuple[str, ...] = ()
            default_header = _("Count")
        else:
            if source not in by_name:
                raise RecordExportError(
                    _("Aggregation field is not a column: {0}. Available: {1}").format(
                        source, ", ".join(by_name)
                    )
                )
            if source in group_by:
                raise RecordExportError(_("Aggregation field is also in group_by: {0}").format(source))
            family = _column_family(by_name[source], parent_types, child_types)
            if operation in _NUMBER_AGGREGATES and family != "number":
                raise RecordExportError(_("{0} needs a number column: {1}").format(operation, source))
            if operation in {"min", "max"} and family not in {"number", "date", "datetime"}:
                raise RecordExportError(_("{0} needs a number or date column: {1}").format(operation, source))
            operands = (source,)
            default_header = f"{operation.replace('_', ' ').title()} of {by_name[source].header}"
        header = item.get("header") or default_header
        if not isinstance(header, str) or not header.strip():
            raise RecordExportError(_("Aggregation header must be text"))
        result.append(
            Column(
                name=name,
                header=clean_text(header.strip())[:140],
                source="aggregate",
                operation=operation,
                operands=operands,
            )
        )
    return tuple(group_by), tuple(result)


def _limit(value: Any, maximum: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise RecordExportError(_("limit must be a whole number from 1 to {0}").format(maximum))
    return value


def _accumulate(plan: Plan, groups: dict[tuple[Any, ...], dict[str, Any]], row: Mapping[str, Any]) -> None:
    key = tuple(row.get(name) for name in plan.group_by)
    state = groups.get(key)
    if state is None:
        state = groups[key] = {}
        for column in plan.aggregations:
            if column.operation == "count_distinct":
                state[column.name] = set()
            elif column.operation == "avg":
                state[column.name] = [0, 0]
            elif column.operation in {"sum", "count"}:
                state[column.name] = 0
            else:
                state[column.name] = None
    for column in plan.aggregations:
        value = row.get(column.operands[0]) if column.operands else None
        empty = value is None or value == ""
        operation = column.operation
        if operation == "count":
            if not column.operands or not empty:
                state[column.name] += 1
        elif operation == "sum":
            state[column.name] += 0 if empty else value
        elif operation == "count_distinct":
            if not empty:
                state[column.name].add(value)
        elif empty:
            continue
        elif operation == "avg":
            state[column.name][0] += value
            state[column.name][1] += 1
        elif operation == "min":
            current = state[column.name]
            state[column.name] = value if current is None or value < current else current
        else:
            current = state[column.name]
            state[column.name] = value if current is None or value > current else current


def _finish_groups(plan: Plan, groups: Mapping[tuple[Any, ...], Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for key, state in groups.items():
        row: dict[str, Any] = dict(zip(plan.group_by, key))
        for column in plan.aggregations:
            value = state[column.name]
            if column.operation == "count_distinct":
                value = len(value)
            elif column.operation == "avg":
                value = value[0] / value[1] if value[1] else None
            if isinstance(value, decimal.Decimal):
                value = float(value)
            if isinstance(value, float):
                # Sums of many floats carry binary noise (0.769999996); ERP amounts have
                # at most 6 decimals.
                value = round(value, 6)
            row[column.name] = value
        rows.append(row)
    return rows


# -------------------------------------------------------------- row helpers


def _merge(plan: Plan, parent: Mapping[str, Any], child: Mapping[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for column in plan.row_columns:
        if column.source == "parent":
            row[column.name] = parent.get(column.fieldname)
        elif column.source == "child":
            row[column.name] = child.get(column.fieldname)
    # Condition and computed operands are read under their own fieldnames.
    row["__row__"] = child
    return row


def _row_value(plan: Plan, row: Mapping[str, Any], fieldname: str) -> Any:
    source = row.get("__row__", row)
    value = source.get(fieldname)
    if value is None and fieldname in plan.number_fields:
        return 0
    return value


def _matches(plan: Plan, row: Mapping[str, Any]) -> bool:
    for condition in plan.conditions:
        left = _row_value(plan, row, condition.field)
        right = _row_value(plan, row, condition.compare_to)
        if left is None or right is None:
            if condition.operator == "=" and left is None and right is None:
                continue
            if condition.operator == "!=" and (left is None) != (right is None):
                continue
            return False
        if condition.family == "text":
            left, right = str(left), str(right)
        if not _compare(left, condition.operator, right):
            return False
    return True


def _compare(left: Any, operator: str, right: Any) -> bool:
    if operator == "=":
        return left == right
    if operator == "!=":
        return left != right
    if operator == ">":
        return left > right
    if operator == ">=":
        return left >= right
    if operator == "<":
        return left < right
    return left <= right


def _add_computed(plan: Plan, row: dict[str, Any]) -> None:
    for column in plan.row_columns:
        if column.source != "computed":
            continue
        first, second = (_row_value(plan, row, name) or 0 for name in column.operands)
        value = first - second if column.operation == "subtract" else first + second
        if isinstance(value, float):
            value = round(value, 9)
        row[column.name] = value
    if plan.child_table is None:
        return
    row.pop("__row__", None)


def _sort_key(value: Any) -> Any:
    if isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool):
        return (0, value)
    if isinstance(value, datetime.datetime):
        return (1, value.isoformat())
    if isinstance(value, datetime.date):
        return (1, value.isoformat())
    return (2, str(value).lower())


def _cell(value: Any, max_characters: int) -> Any:
    if value is None or isinstance(value, (bool, int, float, decimal.Decimal, datetime.date)):
        return value
    if isinstance(value, datetime.timedelta):
        return str(value)
    text = clean_text(str(value))
    if len(text) > max_characters:
        text = text[: max_characters - 1] + "…"
    return text


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, datetime.timedelta):
        return str(value)
    return value


# -------------------------------------------------------- jobs and cleanup


def _set_job(job_id: str, value: Mapping[str, Any]) -> None:
    frappe.cache().set_value(
        _JOB_CACHE_PREFIX + job_id, dict(value), expires_in_sec=JOB_STATUS_SECONDS
    )


def run_export_job(export_id: str, request: Mapping[str, Any]) -> None:
    """Background job entry point. Runs as the user who asked for the export."""
    RecordExportService.run_job(export_id, request)


def ensure_export_folder() -> str:
    """Create the ``Home/ERP Exports`` File folder if needed and return its name."""
    if frappe.db.exists("File", EXPORT_FOLDER):
        return EXPORT_FOLDER
    try:
        folder = frappe.get_doc(
            {"doctype": "File", "file_name": EXPORT_FOLDER_NAME, "is_folder": 1, "folder": "Home"}
        )
        # A folder holds no data; only the files inside it are private and owned.
        folder.flags.ignore_permissions = True
        folder.insert()
    except frappe.DuplicateEntryError:
        pass
    return EXPORT_FOLDER


def delete_expired_exports() -> int:
    """Daily scheduler job: delete exported files older than the retention period.

    Only files in the ``Home/ERP Exports`` folder are touched.
    """
    try:
        days = ConfigService.get_limit("records_export_retention_days")
    except Exception:  # noqa: BLE001 - a bad setting must not delete with a wrong value
        frappe.log_error(title=_LOG_TITLE)
        return 0
    cutoff = frappe.utils.add_days(frappe.utils.now_datetime(), -days)
    names = frappe.get_all(
        "File",
        filters={"folder": EXPORT_FOLDER, "is_folder": 0, "creation": ["<", cutoff]},
        pluck="name",
        limit_page_length=5_000,
    )
    deleted = 0
    for name in names:
        try:
            frappe.delete_doc("File", name, ignore_permissions=True, delete_permanently=True)
            deleted += 1
        except Exception:  # noqa: BLE001 - one bad file must not stop the cleanup
            frappe.log_error(title=_LOG_TITLE)
    return deleted
