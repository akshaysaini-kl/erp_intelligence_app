"""Join, filter, group and export ERP data across DocTypes in one SQL query on the server.

This is the engine of ``export_records`` when the request has ``joins`` (an empty list is
allowed). One request describes a query over a base DocType and up to ``MAX_JOINS``
joined sources:

* ``child_table``: a child table of an earlier source (Sales Invoice -> items).
* ``link_field``: the DocType a Link field of an earlier source points to
  (items.item_code -> Item, base.customer -> Customer).
* ``doctype`` + ``on``: any DocType matched by field equality with earlier sources
  (Item Price where item_code = items.item_code), with its own ``filters``
  (price_list = Myntra).

Fields of every source are referred to as ``alias.fieldname`` (base fields without
an alias). The query can select fields, add computed columns, compare two fields of
a row, group (also by day, week, month, quarter or year), aggregate, filter groups
(``having``), sort and limit. The database does the work, so the result can be any
size; only the count, a sample or the file link goes back to the agent.

Permissions, the same as ``frappe.get_list`` and stricter for child rows:

* Every source needs DocType read (or select) permission; every field must be in the
  user's queryable fields (``FieldPolicy``: role permissions, permlevels, select-only
  access), child fields through their parent's table field.
* The row conditions Frappe adds for the session user (owner rules, User Permissions,
  shared documents, ``permission_query_conditions`` hooks and permission query Server
  Scripts) come from Frappe's own ``DatabaseQuery.build_match_conditions`` for every
  DocType in the query. Base conditions go in WHERE; a joined source's conditions go in
  its ON clause, so a row the user may not read is never joined. Child rows are joined
  only to parents the user may read.
* Every identifier comes from live metadata and is checked against a strict pattern;
  every value is a query parameter. No SQL from the request is ever run, and only one
  SELECT is executed per call, under a statement time limit.
"""

import decimal
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import frappe
from frappe import _
from frappe.model.db_query import DatabaseQuery

from erp_intelligence.services.config_service import ConfigService
from erp_intelligence.services.field_policy import FieldPolicy
from erp_intelligence.services.file_export_service import (
    ExportError,
    FileExportService,
    Table,
    clean_text,
    download_url,
    render,
)
from erp_intelligence.services.metadata_service import MetadataService
from erp_intelligence.services.query_validator import QueryValidator
from erp_intelligence.services.record_export_service import (
    AGGREGATE_OPERATIONS,
    DEFAULT_SAMPLE_SIZE,
    MAX_AGGREGATIONS,
    MAX_COMPUTED_COLUMNS,
    MAX_GROUP_BY,
    MAX_ROW_CONDITIONS,
    MAX_SAMPLE_SIZE,
    MAX_SORT_COLUMNS,
    RecordExportError,
    RecordExportService,
    _cell,
    _family,
    _json_value,
    _resolve_child_table,
    ensure_export_folder,
)
from erp_intelligence.utils.constants import RECORD_EXPORT_LIMIT_NAMES

MAX_JOINS = 6
MAX_JOIN_ON = 3
MAX_HAVING = 5
JOIN_TYPES = ("inner", "left")
COMPUTED_OPERATIONS = ("add", "subtract", "multiply", "divide")
PERIODS = ("day", "week", "month", "quarter", "year")
BASE_ALIAS = "base"

_ALIAS_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
_FIELDNAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,59}$")
_COMPARISON = ("=", "!=", ">", ">=", "<", "<=")
_JOIN_KEYS = frozenset({"alias", "from", "child_table", "link_field", "doctype", "on", "filters", "type"})
_ORDERED = frozenset({"number", "date", "datetime"})
# A '%' in SQL that is run with parameters must be written as '%%'.
_PERIOD_SQL = {
    "day": "DATE({0})",
    "week": "DATE_FORMAT({0}, '%%x-W%%v')",
    "month": "DATE_FORMAT({0}, '%%Y-%%m')",
    "quarter": "CONCAT(YEAR({0}), '-Q', QUARTER({0}))",
    "year": "YEAR({0})",
}


@dataclass
class Source:
    alias: str
    doctype: str
    istable: bool
    fields: dict[str, Mapping[str, Any]]  # fieldname -> normalized metadata field
    queryable: frozenset[str]
    label: str

    @property
    def table(self) -> str:
        return f"`tab{self.doctype}`"


@dataclass
class Expr:
    """A SQL expression of one value, with the kind of value it holds."""

    sql: str
    family: str | None  # "number", "date", "datetime", "text" or None
    label: str


@dataclass
class OutputColumn:
    name: str
    header: str
    expr: Expr


@dataclass
class QueryPlan:
    base: Source
    select: list[OutputColumn]
    from_sql: str
    where: list[str]
    group_sql: list[str]
    having: list[str]
    order: list[str]
    params: dict[str, Any]
    grouped: bool
    limit: int | None
    columns: list[OutputColumn]  # output columns, in output order
    sources: list[Source] = field(default_factory=list)


class RecordQueryService:
    """Plan and run one count, sample or export request that has ``joins``."""

    @classmethod
    def run(cls, request: Mapping[str, Any]) -> dict[str, Any]:
        mode = request.get("mode")
        limits = ConfigService.get_limits(*RECORD_EXPORT_LIMIT_NAMES)
        plan = cls.build_plan(request, limits)
        seconds = limits["records_export_sync_seconds"]
        if mode == "export":
            return cls._export(plan, request, limits, seconds)
        try:
            if mode == "count":
                return cls._count_response(plan, limits, seconds)
            return cls._sample(plan, request.get("sample_size"), limits, seconds)
        except TimeoutError:
            raise RecordExportError(
                _("The query took longer than {0} seconds. Narrow the filters and try again.").format(seconds)
            ) from None

    # ----------------------------------------------------------------- modes

    @classmethod
    def _count(cls, plan: QueryPlan, seconds: int) -> dict[str, int]:
        if plan.grouped:
            inner = cls._sql(plan, order=False, limit=None)
            rows = _execute(f"SELECT COUNT(*) AS `groups` FROM ({inner}) AS `grouped`", plan.params, seconds)
            return {"group_count": int(rows[0]["groups"] or 0)}
        sql = (
            f"SELECT COUNT(*) AS `rows`, COUNT(DISTINCT {plan.base.table}.`name`) AS `documents` "
            f"{plan.from_sql} WHERE {cls._where(plan)}"
        )
        rows = _execute(sql, plan.params, seconds)
        return {"row_count": int(rows[0]["rows"] or 0), "document_count": int(rows[0]["documents"] or 0)}

    @classmethod
    def _count_response(cls, plan: QueryPlan, limits: Mapping[str, int], seconds: int) -> dict[str, Any]:
        counts = cls._count(plan, seconds)
        if plan.limit is not None:
            for key in ("group_count", "row_count"):
                if key in counts:
                    counts[f"{key}_before_limit"] = counts[key]
                    counts[key] = min(counts[key], plan.limit)
        return {
            "success": True,
            "mode": "count",
            "doctype": plan.base.doctype,
            "joins": [source.alias for source in plan.sources[1:]],
            **counts,
            "row_limit": limits["records_export_rows"],
            "background_above_rows": limits["records_export_sync_rows"],
        }

    @classmethod
    def _sample(cls, plan: QueryPlan, sample_size: Any, limits: Mapping[str, int], seconds: int) -> dict[str, Any]:
        size = DEFAULT_SAMPLE_SIZE if sample_size is None else sample_size
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_SAMPLE_SIZE:
            raise RecordExportError(
                _("sample_size must be a whole number from 1 to {0}").format(MAX_SAMPLE_SIZE)
            )
        take = size if plan.limit is None else min(size, plan.limit)
        rows = _execute(cls._sql(plan, order=True, limit=take), plan.params, seconds)
        counts = cls._count_response(plan, limits, seconds)
        total = counts.get("group_count", counts.get("row_count", 0))
        records = [
            {column.name: _json_value(_value(row.get(column.name))) for column in plan.columns}
            for row in rows
        ]
        response = {
            "success": True,
            "mode": "sample",
            "doctype": plan.base.doctype,
            "columns": [{"name": column.name, "header": column.header} for column in plan.columns],
            "records": records,
            "returned_count": len(records),
            "has_more": total > len(records),
            "note": "Sample rows are the first rows of the file, in the same sort order.",
        }
        response.update({key: value for key, value in counts.items() if key.endswith("_count") or key.endswith("_limit")})
        return response

    @classmethod
    def _export(
        cls, plan: QueryPlan, request: Mapping[str, Any], limits: Mapping[str, int], seconds: int
    ) -> dict[str, Any]:
        options = RecordExportService._file_options(request)
        if not frappe.has_permission("File", "create"):
            frappe.throw(_("You do not have permission to create files."), frappe.PermissionError)
        sync_rows = min(limits["records_export_sync_rows"], limits["records_export_rows"])
        take = sync_rows if plan.limit is None else min(sync_rows, plan.limit)
        try:
            rows = _execute(cls._sql(plan, order=True, limit=take + 1), plan.params, seconds)
        except TimeoutError:
            return RecordExportService._enqueue(request, _("the query takes longer than one request allows"))
        if len(rows) > take:
            return RecordExportService._enqueue(
                request,
                _("more than {0} rows match, so the file is built in the background").format(sync_rows),
            )
        return cls._write_file(plan, rows, options, limits)

    @classmethod
    def run_job(cls, request: Mapping[str, Any]) -> dict[str, Any]:
        """Build the file in a background job (called by ``RecordExportService.run_job``)."""
        limits = ConfigService.get_limits(*RECORD_EXPORT_LIMIT_NAMES)
        plan = cls.build_plan(request, limits)
        options = RecordExportService._file_options(request)
        maximum = limits["records_export_rows"]
        take = maximum if plan.limit is None else min(maximum, plan.limit)
        rows = _execute(cls._sql(plan, order=True, limit=take + 1), plan.params, limits["records_export_job_seconds"])
        if len(rows) > take:
            raise RecordExportError(
                _(
                    "More than {0} rows match; one file holds at most {0}. Narrow the filters, "
                    "add a limit, or group the rows."
                ).format(maximum)
            )
        return cls._write_file(plan, rows, options, limits)

    @classmethod
    def _write_file(
        cls, plan: QueryPlan, rows: list[Mapping[str, Any]], options: Mapping[str, Any], limits: Mapping[str, int]
    ) -> dict[str, Any]:
        if not rows:
            raise RecordExportError(
                _("No rows match, so no file was created. Tell the user that nothing matched.")
            )
        max_cell = limits["export_cell_characters"]
        table = Table(
            columns=tuple(column.header for column in plan.columns),
            rows=tuple(
                tuple(_cell(_value(row.get(column.name)), max_cell) for column in plan.columns)
                for row in rows
            ),
        )
        subtitle = FileExportService._subtitle(len(table.rows))
        try:
            content = render(table, options["file_format"], options["title"], subtitle)
        except ExportError:
            raise
        except Exception:  # noqa: BLE001 - any library failure becomes a clear error
            frappe.log_error(title="export_records")
            raise RecordExportError(_("Could not generate the file")) from None
        file_doc = FileExportService._save(options["file_name"], content, folder=ensure_export_folder())
        return {
            "success": True,
            "mode": "export",
            "status": "completed",
            "doctype": plan.base.doctype,
            "file_name": file_doc.file_name,
            "file_format": options["file_format"],
            "total_records": len(table.rows),
            "total_columns": len(table.columns),
            "file_size": file_doc.file_size,
            "file_id": file_doc.name,
            "is_private": True,
            "deleted_after_days": limits["records_export_retention_days"],
            "download_url": download_url(file_doc.file_url),
        }

    # ------------------------------------------------------------------- sql

    @staticmethod
    def _where(plan: QueryPlan) -> str:
        return " AND ".join(f"({item})" for item in plan.where) if plan.where else "1=1"

    @classmethod
    def _sql(cls, plan: QueryPlan, *, order: bool, limit: int | None) -> str:
        select = ", ".join(f"{column.expr.sql} AS `{column.name}`" for column in plan.select)
        parts = [f"SELECT {select}", plan.from_sql, f"WHERE {cls._where(plan)}"]
        if plan.group_sql:
            parts.append("GROUP BY " + ", ".join(plan.group_sql))
        if plan.having:
            parts.append("HAVING " + " AND ".join(f"({item})" for item in plan.having))
        if order and plan.order:
            parts.append("ORDER BY " + ", ".join(plan.order))
        if limit is not None:
            parts.append(f"LIMIT {int(limit)}")
        return " ".join(parts)

    # ------------------------------------------------------------------ plan

    @classmethod
    def build_plan(cls, request: Mapping[str, Any], limits: Mapping[str, int]) -> QueryPlan:
        builder = _Builder(limits)
        return builder.build(request)


class _Builder:
    """Turn one request into a QueryPlan. Every name is checked; every value is a parameter."""

    def __init__(self, limits: Mapping[str, int]) -> None:
        self.limits = limits
        self.validator_limits = QueryValidator._get_limits(None)
        self.sources: dict[str, Source] = {}
        self.doctypes: set[str] = set()
        self.params: dict[str, Any] = {}
        self.computed: dict[str, Expr] = {}

    # ---------------------------------------------------------- entry point

    def build(self, request: Mapping[str, Any]) -> QueryPlan:
        for key in ("child_table", "child_fields", "child_filters"):
            if request.get(key) is not None:
                raise RecordExportError(
                    _("{0} is not used with joins; add the child table as a join instead").format(key)
                )
        base = self._base(request.get("doctype"))
        from_parts = [f"FROM {base.table}"]
        where: list[str] = []
        base_permission = _permission_sql(base.doctype)
        if base_permission:
            where.append(base_permission)

        joins = request.get("joins")
        if not isinstance(joins, list) or len(joins) > MAX_JOINS:
            raise RecordExportError(_("joins must be a list of at most {0} joins").format(MAX_JOINS))
        for join in joins:
            from_parts.append(self._join(join))

        where += self._filters(request.get("filters"), None)
        self._computed(request.get("computed_columns"))
        where += self._row_conditions(request.get("row_conditions"))

        group_value, aggregation_value = request.get("group_by"), request.get("aggregations")
        grouped = group_value is not None or aggregation_value is not None
        group_sql: list[str] = []
        if grouped:
            if request.get("fields") is not None:
                raise RecordExportError(
                    _("With group_by or aggregations the output columns are the groups and the aggregations; leave out fields")
                )
            select = self._groups(group_value, group_sql) + self._aggregations(aggregation_value)
        else:
            select = self._fields(request.get("fields"), request.get("mode"))
            select += [OutputColumn(name, expr.label, expr) for name, expr in self.computed.items()]
        select = _unique_headers(select)

        names = [column.name for column in select]
        if len(set(names)) != len(names):
            duplicates = sorted({name for name in names if names.count(name) > 1})
            raise RecordExportError(
                _("Output column names must be unique; set 'as' for: {0}").format(", ".join(duplicates))
            )
        by_name = {column.name: column for column in select}
        having = self._having(request.get("having"), by_name, grouped)
        order = self._order(request.get("sort"), by_name, base, grouped, group_sql)
        limit = _limit(request.get("limit"), self.limits["records_export_rows"])
        columns = self._select_columns(request.get("columns"), select, by_name)

        return QueryPlan(
            base=base,
            select=select,
            from_sql=" ".join(from_parts),
            where=where,
            group_sql=group_sql,
            having=having,
            order=order,
            params=self.params,
            grouped=grouped,
            limit=limit,
            columns=columns,
            sources=list(self.sources.values()),
        )

    # -------------------------------------------------------------- sources

    def _source(self, alias: str, doctype: str, *, parent: Source | None = None, table_field: str | None = None) -> Source:
        if doctype in self.doctypes:
            raise RecordExportError(
                _("{0} is already in this query; each DocType can be joined once").format(doctype)
            )
        if "`" in doctype:
            raise RecordExportError(_("Invalid DocType name"))
        metadata = MetadataService.get_doctype_metadata(doctype)
        policy = FieldPolicy.get_field_policy(
            metadata,
            parent_doctype=parent.doctype if parent else None,
            parent_fieldname=table_field,
        )
        queryable = frozenset(policy.get("queryable_fields") or [])
        if not queryable:
            frappe.throw(_("No permission to read {0}").format(metadata["doctype"]), frappe.PermissionError)
        source = Source(
            alias=alias,
            doctype=metadata["doctype"],
            istable=metadata["istable"],
            fields={item["fieldname"]: item for item in metadata["fields"] if isinstance(item.get("fieldname"), str)},
            queryable=queryable,
            label=metadata.get("label") or metadata["doctype"],
        )
        self.sources[alias] = source
        self.doctypes.add(source.doctype)
        return source

    def _base(self, doctype: Any) -> Source:
        if not isinstance(doctype, str) or not doctype.strip():
            raise RecordExportError(_("doctype is required"))
        metadata = MetadataService.get_doctype_metadata(doctype)
        if metadata["istable"]:
            raise RecordExportError(
                _("{0} is a child table. Use its parent as doctype and join the child table.").format(
                    metadata["doctype"]
                )
            )
        return self._source(BASE_ALIAS, metadata["doctype"])

    def _join(self, join: Any) -> str:
        if not isinstance(join, Mapping) or set(join) - _JOIN_KEYS:
            raise RecordExportError(
                _("Each join may contain only: {0}").format(", ".join(sorted(_JOIN_KEYS)))
            )
        alias = join.get("alias")
        if not isinstance(alias, str) or not _ALIAS_PATTERN.fullmatch(alias) or alias == BASE_ALIAS:
            raise RecordExportError(
                _("Join alias must be lower-case letters, digits and _, starting with a letter, and not 'base'")
            )
        if alias in self.sources:
            raise RecordExportError(_("Join alias is already used: {0}").format(alias))
        origin = self._alias(join.get("from", BASE_ALIAS))
        kinds = [key for key in ("child_table", "link_field", "doctype") if join.get(key) is not None]
        if len(kinds) != 1:
            raise RecordExportError(_("Each join needs exactly one of child_table, link_field or doctype"))
        kind = kinds[0]
        join_type = join.get("type", "inner" if kind == "child_table" else "left")
        if join_type not in JOIN_TYPES:
            raise RecordExportError(_("Join type must be inner or left"))
        if kind != "doctype" and join.get("on") is not None:
            raise RecordExportError(_("on is only used with a doctype join"))

        if kind == "child_table":
            if origin.istable:
                raise RecordExportError(_("A child table can only be joined to a document, not to another child table"))
            parent_meta = MetadataService.get_doctype_metadata(origin.doctype)
            child_doctype, _label = _resolve_child_table(parent_meta, join["child_table"])
            source = self._source(alias, child_doctype, parent=origin, table_field=join["child_table"])
            on = [
                f"{source.table}.`parent` = {origin.table}.`name`",
                f"{source.table}.`parenttype` = {self._param(origin.doctype)}",
                f"{source.table}.`parentfield` = {self._param(join['child_table'])}",
            ]
        elif kind == "link_field":
            fieldname = join["link_field"]
            link = self._field(origin, fieldname)
            if link.get("fieldtype") != "Link" or not link.get("options"):
                raise RecordExportError(_("link_field must be a Link field: {0}.{1}").format(origin.alias, fieldname))
            target = MetadataService.get_doctype_metadata(link["options"])
            if target["istable"]:
                raise RecordExportError(_("A Link field cannot point to a child table"))
            source = self._source(alias, target["doctype"])
            on = [f"{source.table}.`name` = {origin.table}.`{fieldname}`"]
        else:
            target = MetadataService.get_doctype_metadata(join["doctype"])
            if target["istable"]:
                raise RecordExportError(
                    _("{0} is a child table; join it with child_table from its parent").format(target["doctype"])
                )
            source = self._source(alias, target["doctype"])
            on = self._join_on(source, join.get("on"))

        # The joined DocType's own row conditions go in ON, so a row the user may not
        # read is never joined (a left join then shows empty values for it).
        permission = _permission_sql(source.doctype)
        if permission:
            on.append(f"({permission})")
        on += self._filters(join.get("filters"), source)
        keyword = "INNER JOIN" if join_type == "inner" else "LEFT JOIN"
        return f"{keyword} {source.table} ON " + " AND ".join(on)

    def _join_on(self, source: Source, value: Any) -> list[str]:
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_JOIN_ON:
            raise RecordExportError(
                _("A doctype join needs on: a list of 1 to {0} {{field, equals}} pairs").format(MAX_JOIN_ON)
            )
        conditions = []
        for item in value:
            if not isinstance(item, Mapping) or set(item) != {"field", "equals"}:
                raise RecordExportError(_("Each on entry must contain only field and equals"))
            own = self._expr_for(source, item["field"])
            other = self._ref(item["equals"])
            if other.sql.startswith(source.table):
                raise RecordExportError(_("equals must be a field of an earlier source"))
            if own.family != other.family:
                raise RecordExportError(
                    _("Join fields must be of the same kind: {0} and {1}").format(item["field"], item["equals"])
                )
            conditions.append(f"{own.sql} = {other.sql}")
        return conditions

    # ---------------------------------------------------------------- names

    def _alias(self, alias: Any) -> Source:
        if not isinstance(alias, str) or alias not in self.sources:
            raise RecordExportError(
                _("Unknown source: {0}. Known: {1}").format(alias, ", ".join(self.sources))
            )
        return self.sources[alias]

    def _field(self, source: Source, fieldname: Any) -> Mapping[str, Any]:
        if not isinstance(fieldname, str) or not _FIELDNAME_PATTERN.fullmatch(fieldname):
            raise RecordExportError(_("Invalid field name: {0}").format(fieldname))
        item = source.fields.get(fieldname)
        if item is None:
            raise RecordExportError(_("{0} has no field {1}").format(source.doctype, fieldname))
        if fieldname not in source.queryable:
            frappe.throw(
                _("Field is not permitted in queries: {0}.{1}").format(source.alias, fieldname),
                frappe.PermissionError,
            )
        return item

    def _expr_for(self, source: Source, fieldname: Any) -> Expr:
        item = self._field(source, fieldname)
        return Expr(
            sql=f"{source.table}.`{fieldname}`",
            family=_family(item.get("fieldtype")),
            label=item.get("label") or fieldname,
        )

    def _split(self, reference: Any) -> tuple[Source, str]:
        if not isinstance(reference, str) or not reference:
            raise RecordExportError(_("A field reference must be text, for example items.item_code"))
        if "." in reference:
            alias, fieldname = reference.split(".", 1)
            return self._alias(alias), fieldname
        return self.sources[BASE_ALIAS], reference

    def _ref(self, reference: Any) -> Expr:
        source, fieldname = self._split(reference)
        return self._expr_for(source, fieldname)

    def _operand(self, reference: Any) -> Expr:
        """A field reference or the name of a computed column."""
        if isinstance(reference, str) and reference in self.computed:
            return self.computed[reference]
        return self._ref(reference)

    def _param(self, value: Any) -> str:
        key = f"p{len(self.params)}"
        self.params[key] = value
        return f"%({key})s"

    # -------------------------------------------------------------- filters

    def _filters(self, value: Any, source: Source | None) -> list[str]:
        """Filters of the query (``source`` None: references with aliases) or of one join."""
        if value is None:
            return []
        if not isinstance(value, list):
            raise RecordExportError(_("filters must be a list"))
        if len(value) > self.validator_limits["filters"]:
            raise RecordExportError(_("At most {0} filters").format(self.validator_limits["filters"]))
        conditions = []
        for item in value:
            if not isinstance(item, Mapping) or set(item) != {"field", "operator", "value"}:
                raise RecordExportError(_("Each filter must contain only field, operator and value"))
            target, fieldname = (source, item["field"]) if source else self._split(item["field"])
            if not isinstance(fieldname, str) or "." in fieldname:
                raise RecordExportError(_("Join filters use the join's own field names: {0}").format(fieldname))
            self._field(target, fieldname)
            # QueryValidator normalizes the operator and value for the field type.
            normalized = QueryValidator._validate_filters(
                [{"field": fieldname, "operator": item["operator"], "value": item["value"]}],
                target.fields,
                set(target.queryable),
                self.validator_limits,
            )[0]
            conditions.append(
                self._filter_sql(f"{target.table}.`{fieldname}`", target.fields[fieldname], normalized)
            )
        return conditions

    def _filter_sql(self, column: str, item: Mapping[str, Any], normalized: Mapping[str, Any]) -> str:
        operator, value = normalized["operator"], normalized["value"]
        if operator == "is":
            empty = f"({column} IS NULL OR {column} = '')"
            if _family(item.get("fieldtype")) in _ORDERED:
                empty = f"({column} IS NULL)"
            return f"NOT {empty}" if value == "set" else empty
        if operator in {"in", "not in"}:
            values = ", ".join(self._param(entry) for entry in value)
            if operator == "in":
                return f"{column} IN ({values})"
            return f"({column} NOT IN ({values}) OR {column} IS NULL)"
        if operator == "between":
            return f"{column} BETWEEN {self._param(value[0])} AND {self._param(value[1])}"
        if operator == "!=":
            return f"({column} != {self._param(value)} OR {column} IS NULL)"
        if operator == "not like":
            return f"({column} NOT LIKE {self._param(value)} OR {column} IS NULL)"
        if operator == "like":
            return f"{column} LIKE {self._param(value)}"
        return f"{column} {operator} {self._param(value)}"

    # -------------------------------------------------------- row columns

    def _computed(self, value: Any) -> None:
        if value is None:
            return
        if not isinstance(value, list) or len(value) > MAX_COMPUTED_COLUMNS:
            raise RecordExportError(
                _("computed_columns must be a list of at most {0} columns").format(MAX_COMPUTED_COLUMNS)
            )
        for item in value:
            if not isinstance(item, Mapping) or set(item) - {"name", "operation", "fields", "header"} or not {
                "name", "operation", "fields"
            } <= set(item):
                raise RecordExportError(_("Each computed column needs name, operation and fields, and may have header"))
            name, operation, operands = item["name"], item["operation"], item["fields"]
            if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name) or name in self.computed:
                raise RecordExportError(_("Computed column name must be unique letters, digits and _: {0}").format(name))
            if operation not in COMPUTED_OPERATIONS:
                raise RecordExportError(
                    _("Computed column operation must be one of: {0}").format(", ".join(COMPUTED_OPERATIONS))
                )
            if not isinstance(operands, list) or len(operands) != 2:
                raise RecordExportError(_("A computed column takes exactly two fields"))
            left, right = (self._operand(operand) for operand in operands)
            if left.family != "number" or right.family != "number":
                raise RecordExportError(_("Computed columns use number fields only: {0}").format(name))
            a, b = f"IFNULL({left.sql}, 0)", f"IFNULL({right.sql}, 0)"
            sql = {
                "add": f"({a} + {b})",
                "subtract": f"({a} - {b})",
                "multiply": f"({a} * {b})",
                "divide": f"({a} / NULLIF({b}, 0))",
            }[operation]
            header = item.get("header") or name
            if not isinstance(header, str) or not header.strip():
                raise RecordExportError(_("Computed column header must be text"))
            self.computed[name] = Expr(sql, "number", clean_text(header.strip())[:140])

    def _row_conditions(self, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > MAX_ROW_CONDITIONS:
            raise RecordExportError(
                _("row_conditions must be a list of at most {0} conditions").format(MAX_ROW_CONDITIONS)
            )
        conditions = []
        for item in value:
            if not isinstance(item, Mapping) or set(item) != {"field", "operator", "compare_to"}:
                raise RecordExportError(_("Each row condition must contain only field, operator and compare_to"))
            if item["operator"] not in _COMPARISON:
                raise RecordExportError(_("Row condition operator must be one of: {0}").format(", ".join(_COMPARISON)))
            left, right = self._operand(item["field"]), self._operand(item["compare_to"])
            if left.family is None or left.family != right.family:
                raise RecordExportError(
                    _("A row condition compares two fields of the same kind (number, date or text): {0}, {1}").format(
                        item["field"], item["compare_to"]
                    )
                )
            if left.family == "text" and item["operator"] not in {"=", "!="}:
                raise RecordExportError(_("Text fields can only be compared with = or !="))
            a, b = left.sql, right.sql
            if left.family == "number":
                a, b = f"IFNULL({a}, 0)", f"IFNULL({b}, 0)"
            conditions.append(f"{a} {item['operator']} {b}")
        return conditions

    def _fields(self, value: Any, mode: Any) -> list[OutputColumn]:
        if value is None:
            if mode == "count":
                return [OutputColumn("name", "ID", Expr(f"{self.sources[BASE_ALIAS].table}.`name`", "text", "ID"))]
            if self.computed:
                return []
            raise RecordExportError(_("fields is required (or group_by / aggregations)"))
        if not isinstance(value, list) or not value:
            raise RecordExportError(_("fields must be a non-empty list"))
        if len(value) > self.limits["export_columns"]:
            raise RecordExportError(_("At most {0} columns can be exported").format(self.limits["export_columns"]))
        columns = []
        taken: set[str] = set()
        for item in value:
            reference, name, header = _column_spec(item, "fields")
            source, fieldname = self._split(reference)
            expr = self._expr_for(source, fieldname)
            if name is None:
                name = fieldname if fieldname not in taken else f"{source.alias}_{fieldname}"
            taken.add(name)
            columns.append(OutputColumn(name, header or expr.label, expr))
        return columns

    # ------------------------------------------------------------- grouping

    def _groups(self, value: Any, group_sql: list[str]) -> list[OutputColumn]:
        if value is None:
            return []
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_GROUP_BY:
            raise RecordExportError(_("group_by must be a list of 1 to {0} entries").format(MAX_GROUP_BY))
        columns = []
        taken: set[str] = set()
        for item in value:
            period = None
            if isinstance(item, Mapping):
                period = item.get("period")
                if period is not None and period not in PERIODS:
                    raise RecordExportError(_("period must be one of: {0}").format(", ".join(PERIODS)))
                item = {key: item[key] for key in item if key != "period"}
            reference, name, header = _column_spec(item, "group_by")
            source, fieldname = self._split(reference)
            expr = self._expr_for(source, fieldname)
            if period is not None:
                if expr.family not in {"date", "datetime"}:
                    raise RecordExportError(_("period needs a Date or Datetime field: {0}").format(reference))
                expr = Expr(_PERIOD_SQL[period].format(expr.sql), "text", f"{expr.label} ({period})")
                default = f"{fieldname}_{period}"
            else:
                default = fieldname
            if name is None:
                name = default if default not in taken else f"{source.alias}_{default}"
            taken.add(name)
            group_sql.append(expr.sql)
            columns.append(OutputColumn(name, header or expr.label, expr))
        return columns

    def _aggregations(self, value: Any) -> list[OutputColumn]:
        if value is None:
            return []
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_AGGREGATIONS:
            raise RecordExportError(_("aggregations must be a list of 1 to {0} entries").format(MAX_AGGREGATIONS))
        columns = []
        for item in value:
            if not isinstance(item, Mapping) or set(item) - {"name", "operation", "field", "header"} or not {
                "name", "operation"
            } <= set(item):
                raise RecordExportError(_("Each aggregation needs name and operation, and may have field and header"))
            name, operation, reference = item["name"], item["operation"], item.get("field")
            if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
                raise RecordExportError(_("Aggregation name must be letters, digits and _: {0}").format(name))
            if operation not in AGGREGATE_OPERATIONS:
                raise RecordExportError(
                    _("Aggregation operation must be one of: {0}").format(", ".join(AGGREGATE_OPERATIONS))
                )
            if reference is None:
                if operation != "count":
                    raise RecordExportError(_("Aggregation {0} needs a field").format(name))
                sql, family, default = "COUNT(*)", "number", _("Count")
            else:
                expr = self._operand(reference)
                if operation in {"sum", "avg"} and expr.family != "number":
                    raise RecordExportError(_("{0} needs a number column: {1}").format(operation, reference))
                if operation in {"min", "max"} and expr.family not in _ORDERED:
                    raise RecordExportError(_("{0} needs a number or date column: {1}").format(operation, reference))
                sql = {
                    "sum": f"COALESCE(SUM({expr.sql}), 0)",
                    "avg": f"AVG({expr.sql})",
                    "min": f"MIN({expr.sql})",
                    "max": f"MAX({expr.sql})",
                    "count": f"COUNT({expr.sql})",
                    "count_distinct": f"COUNT(DISTINCT {expr.sql})",
                }[operation]
                family = expr.family if operation in {"min", "max"} else "number"
                default = f"{operation.replace('_', ' ').title()} of {expr.label}"
            header = item.get("header") or default
            if not isinstance(header, str) or not header.strip():
                raise RecordExportError(_("Aggregation header must be text"))
            columns.append(OutputColumn(name, clean_text(header.strip())[:140], Expr(sql, family, header)))
        return columns

    def _having(self, value: Any, by_name: Mapping[str, OutputColumn], grouped: bool) -> list[str]:
        if value is None:
            return []
        if not grouped:
            raise RecordExportError(_("having needs group_by or aggregations; use filters otherwise"))
        if not isinstance(value, list) or len(value) > MAX_HAVING:
            raise RecordExportError(_("having must be a list of at most {0} conditions").format(MAX_HAVING))
        conditions = []
        for item in value:
            if not isinstance(item, Mapping) or set(item) != {"column", "operator", "value"}:
                raise RecordExportError(_("Each having condition must contain only column, operator and value"))
            column = by_name.get(item["column"])
            if column is None:
                raise RecordExportError(_("having column is not an output column: {0}").format(item["column"]))
            if item["operator"] not in _COMPARISON:
                raise RecordExportError(_("having operator must be one of: {0}").format(", ".join(_COMPARISON)))
            entry = item["value"]
            if column.expr.family == "number":
                if isinstance(entry, bool) or not isinstance(entry, (int, float)):
                    raise RecordExportError(_("having value for {0} must be a number").format(item["column"]))
            elif not isinstance(entry, str) or len(entry) > self.validator_limits["string_length"]:
                raise RecordExportError(_("having value for {0} must be text").format(item["column"]))
            conditions.append(f"{column.expr.sql} {item['operator']} {self._param(entry)}")
        return conditions

    # ------------------------------------------------------------- ordering

    def _order(
        self,
        value: Any,
        by_name: Mapping[str, OutputColumn],
        base: Source,
        grouped: bool,
        group_sql: list[str],
    ) -> list[str]:
        order = []
        if value is not None:
            if not isinstance(value, list) or len(value) > MAX_SORT_COLUMNS:
                raise RecordExportError(_("sort must be a list of at most {0} entries").format(MAX_SORT_COLUMNS))
            for item in value:
                if not isinstance(item, Mapping) or set(item) != {"column", "direction"}:
                    raise RecordExportError(_("Each sort entry must contain only column and direction"))
                if item["column"] not in by_name:
                    raise RecordExportError(
                        _("sort column is not an output column: {0}. Output columns: {1}").format(
                            item["column"], ", ".join(by_name)
                        )
                    )
                if item["direction"] not in {"asc", "desc"}:
                    raise RecordExportError(_("Sort direction must be asc or desc"))
                order.append(f"`{item['column']}` {item['direction'].upper()}")
        # A fixed tie-break, so the sample and the file have the same order.
        if grouped:
            order += group_sql
        else:
            order.append(f"{base.table}.`name` ASC")
            for source in self.sources.values():
                if source.istable:
                    order.append(f"{source.table}.`idx` ASC")
        return order

    @staticmethod
    def _select_columns(
        selected: Any, select: list[OutputColumn], by_name: Mapping[str, OutputColumn]
    ) -> list[OutputColumn]:
        if selected is None:
            return select
        if not isinstance(selected, list) or not selected or len(set(map(str, selected))) != len(selected):
            raise RecordExportError(_("columns must be a non-empty list of output column names"))
        missing = [name for name in selected if name not in by_name]
        if missing:
            raise RecordExportError(
                _("columns not found: {0}. Available: {1}").format(", ".join(map(str, missing)), ", ".join(by_name))
            )
        return [by_name[name] for name in selected]


# ------------------------------------------------------------------ helpers


def _column_spec(item: Any, argument: str) -> tuple[str, str | None, str | None]:
    """``"items.item_code"`` or ``{"field": "items.item_code", "as": "code", "header": "Code"}``."""
    if isinstance(item, str):
        return item, None, None
    if not isinstance(item, Mapping) or "field" not in item or set(item) - {"field", "as", "header"}:
        raise RecordExportError(
            _("Each {0} entry is a field reference or {{field, as, header}}").format(argument)
        )
    name = item.get("as")
    if name is not None and (not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name)):
        raise RecordExportError(_("'as' must be letters, digits and _: {0}").format(name))
    header = item.get("header")
    if header is not None and (not isinstance(header, str) or not header.strip()):
        raise RecordExportError(_("header must be text"))
    return item["field"], name, clean_text(header.strip())[:140] if header else None


def _unique_headers(columns: list[OutputColumn]) -> list[OutputColumn]:
    used: set[str] = set()
    result = []
    for column in columns:
        header, number = column.header, 2
        while header in used:
            header = f"{column.header} ({number})"
            number += 1
        used.add(header)
        result.append(OutputColumn(column.name, header, column.expr))
    return result


def _limit(value: Any, maximum: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise RecordExportError(_("limit must be a whole number from 1 to {0}").format(maximum))
    return value


def _value(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        value = float(value)
    if isinstance(value, float):
        # Sums of many floats carry binary noise; ERP amounts have at most 6 decimals.
        return round(value, 6)
    return value


def _permission_sql(doctype: str) -> str:
    """Frappe's own row conditions for the session user on ``doctype``.

    The same conditions ``frappe.get_list`` adds: owner rules, User Permissions,
    shared documents, permission query hooks and Server Scripts. They refer to the
    table as ``tab<DocType>``, which is how every source is named in the query.
    """
    query = DatabaseQuery(doctype)
    query.tables = [f"`tab{doctype}`"]
    conditions = query.build_match_conditions(as_condition=True)
    # A user who may read only shared documents gets the share condition here.
    parts = [item for item in query.conditions if item]
    if conditions:
        parts.append(conditions)
    # The query runs with parameters, so a literal '%' (LIKE patterns, escaped values)
    # must be doubled.
    return " AND ".join(f"({item})" for item in parts).replace("%", "%%")


def _execute(sql: str, params: Mapping[str, Any], seconds: int) -> list[dict[str, Any]]:
    """Run one SELECT under a MariaDB statement time limit."""
    statement = f"SET STATEMENT max_statement_time={int(seconds)} FOR {sql}"
    try:
        return frappe.db.sql(statement, params, as_dict=True)
    except Exception as exc:  # noqa: BLE001 - only the time limit is translated
        if frappe.db.is_statement_timeout(exc):
            raise TimeoutError(_("running the query")) from None
        raise

