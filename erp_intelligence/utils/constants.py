"""Shared immutable constants for ERP Intelligence query contracts."""

from types import MappingProxyType
from typing import NamedTuple

FIELDNAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"

SUPPORTED_QUERY_FILTER_OPERATORS = (
    "=",
    "!=",
    ">",
    ">=",
    "<",
    "<=",
    "in",
    "not in",
    "between",
    "like",
    "not like",
    "is",
)

SORT_DIRECTIONS = ("asc", "desc")

SUPPORTED_AGGREGATION_OPERATIONS = (
    "count",
    "sum",
    "avg",
    "min",
    "max",
)

QUERYABLE_SCALAR_FIELD_TYPES = frozenset(
    {
        "Autocomplete",
        "Check",
        "Currency",
        "Data",
        "Date",
        "Datetime",
        "Duration",
        "Dynamic Link",
        "Float",
        "Int",
        "Link",
        "Long Int",
        "Percent",
        "Phone",
        "Rating",
        "Select",
        "Small Text",
        "Text",
        "Time",
    }
)

NUMERIC_AGGREGATION_FIELD_TYPES = frozenset(
    {
        "Check",
        "Currency",
        "Duration",
        "Float",
        "Int",
        "Long Int",
        "Percent",
        "Rating",
    }
)

SUPPORTED_AGGREGATION_FIELD_TYPES = QUERYABLE_SCALAR_FIELD_TYPES

AGGREGATION_FIELD_TYPES_BY_OPERATION = MappingProxyType(
    {
        "count": SUPPORTED_AGGREGATION_FIELD_TYPES,
        "sum": NUMERIC_AGGREGATION_FIELD_TYPES,
        "avg": NUMERIC_AGGREGATION_FIELD_TYPES,
        "min": SUPPORTED_AGGREGATION_FIELD_TYPES,
        "max": SUPPORTED_AGGREGATION_FIELD_TYPES,
    }
)

LAYOUT_FIELD_TYPES = frozenset(
    {
        "Button",
        "Column Break",
        "Fold",
        "Heading",
        "HTML",
        "Image",
        "Section Break",
        "Tab Break",
    }
)

TABLE_FIELD_TYPES = frozenset({"Table", "Table MultiSelect"})
NON_VALUE_FIELD_TYPES = LAYOUT_FIELD_TYPES | TABLE_FIELD_TYPES

SENSITIVE_FIELD_TYPES = frozenset({"Password"})

RESPONSE_METADATA_KEYS = frozenset(
    {"result_type", "doctype", "returned_count", "has_more", "truncated"}
)


class LimitDefinition(NamedTuple):
    """Immutable definition of one tunable limit.

    ``default`` applies when the site does not configure ``config_key``.
    ``ceiling`` is the application safety maximum. Site configuration may lower
    or tune a limit within ``minimum``..``ceiling`` and can never exceed it.
    """

    config_key: str
    default: int
    minimum: int
    ceiling: int


# Names are shared by every service that enforces a limit, so a given limit has
# one effective value per request. Resolve through ConfigService.get_limit().
LIMIT_DEFINITIONS = MappingProxyType(
    {
        # Record queries
        "page_length": LimitDefinition("erp_intelligence_max_page_length", 100, 1, 500),
        "offset": LimitDefinition("erp_intelligence_max_offset", 100_000, 0, 1_000_000),
        "fields": LimitDefinition("erp_intelligence_max_fields", 50, 1, 100),
        "filters": LimitDefinition("erp_intelligence_max_filters", 50, 1, 100),
        "sort_fields": LimitDefinition("erp_intelligence_max_sort_fields", 3, 1, 5),
        "filter_values": LimitDefinition("erp_intelligence_max_filter_values", 100, 1, 500),
        "parent_names": LimitDefinition("erp_intelligence_max_parent_names", 50, 1, 200),
        "string_length": LimitDefinition(
            "erp_intelligence_max_filter_string_length",
            1_000,
            1,
            4_000,
        ),
        # Aggregations
        "aggregations": LimitDefinition("erp_intelligence_max_aggregations", 10, 1, 20),
        "group_by_fields": LimitDefinition("erp_intelligence_max_group_by_fields", 3, 1, 5),
        "returned_groups": LimitDefinition("erp_intelligence_max_returned_groups", 100, 1, 500),
        "aggregate_complexity": LimitDefinition(
            "erp_intelligence_max_aggregate_complexity",
            100,
            1,
            250,
        ),
        # Child-table aggregation. The defaults are PROVISIONAL: they have not been
        # benchmarked yet and must be reviewed against measured results. The ceilings
        # are safety bounds and do not move when a default is tuned. The number of
        # rows a ranking may return reuses "returned_groups".
        "child_agg_parent_scan": LimitDefinition(
            "erp_intelligence_max_child_agg_parent_scan",
            5_000,
            1,
            50_000,
        ),
        "child_agg_parent_batch": LimitDefinition(
            "erp_intelligence_child_agg_parent_batch",
            500,
            1,
            1_000,
        ),
        "child_agg_top_n": LimitDefinition(
            "erp_intelligence_max_child_agg_top_n",
            20,
            1,
            100,
        ),
        "child_agg_max_seconds": LimitDefinition(
            "erp_intelligence_max_child_agg_seconds",
            15,
            1,
            60,
        ),
        # Business context
        "business_context_companies": LimitDefinition(
            "erp_intelligence_business_context_max_companies",
            25,
            1,
            100,
        ),
        "business_context_fiscal_years": LimitDefinition(
            "erp_intelligence_business_context_max_fiscal_year_candidates",
            10,
            1,
            50,
        ),
        # File export (export_data_to_file). Every format is held in memory while it
        # is built, so these bound memory use per call.
        "export_records": LimitDefinition("erp_intelligence_export_max_records", 10_000, 1, 100_000),
        # DOCX and PDF build a formatted table, which is far slower per row than CSV or
        # XLSX, so they have their own, lower row limit.
        "export_document_records": LimitDefinition(
            "erp_intelligence_export_max_document_records",
            2_000,
            1,
            10_000,
        ),
        "export_columns": LimitDefinition("erp_intelligence_export_max_columns", 100, 1, 500),
        # Size of the supplied data, measured as compact UTF-8 JSON.
        "export_payload_bytes": LimitDefinition(
            "erp_intelligence_export_max_payload_bytes",
            10 * 1024 * 1024,
            1_024,
            50 * 1024 * 1024,
        ),
        # 32,767 is the most characters an Excel cell can hold.
        "export_cell_characters": LimitDefinition(
            "erp_intelligence_export_max_cell_characters",
            32_767,
            1,
            32_767,
        ),
        # Server-side record export (export_records). The rows are read and written on
        # the server, so they never pass through the agent.
        # Most rows one file may hold.
        "records_export_rows": LimitDefinition(
            "erp_intelligence_records_export_max_rows", 100_000, 1, 500_000
        ),
        # Above this many rows the file is built by a background job instead of in
        # the request.
        "records_export_sync_rows": LimitDefinition(
            "erp_intelligence_records_export_sync_rows", 50_000, 1, 500_000
        ),
        # Most parent documents and child rows one request may read.
        "records_export_parent_scan": LimitDefinition(
            "erp_intelligence_records_export_max_parent_scan", 200_000, 1, 2_000_000
        ),
        "records_export_row_scan": LimitDefinition(
            "erp_intelligence_records_export_max_row_scan", 1_000_000, 1, 5_000_000
        ),
        # Parent documents read per query, and so per child-row query.
        "records_export_parent_batch": LimitDefinition(
            "erp_intelligence_records_export_parent_batch", 500, 1, 1_000
        ),
        # Time budget of a request, and of a background job.
        "records_export_sync_seconds": LimitDefinition(
            "erp_intelligence_records_export_sync_seconds", 60, 1, 120
        ),
        "records_export_job_seconds": LimitDefinition(
            "erp_intelligence_records_export_job_seconds", 1_800, 60, 3_600
        ),
        # Exported files are deleted this many days after they were created.
        "records_export_retention_days": LimitDefinition(
            "erp_intelligence_records_export_retention_days", 7, 1, 365
        ),
    }
)

# Limits enforced while planning and executing one query or aggregation request.
# Business-context limits are excluded because they belong to a separate call.
# Child-aggregation limits are excluded too (see CHILD_AGGREGATION_LIMIT_NAMES): every
# request resolves and validates every name in this tuple, so a malformed setting for a
# feature that most requests never use must not be able to break unrelated requests.
QUERY_LIMIT_NAMES = (
    "page_length",
    "offset",
    "fields",
    "filters",
    "sort_fields",
    "filter_values",
    "parent_names",
    "string_length",
    "aggregations",
    "group_by_fields",
    "returned_groups",
    "aggregate_complexity",
)

# Limits that only child-table aggregation (a request carrying ``parent_scope``) uses.
# Their definitions stay in LIMIT_DEFINITIONS, so they keep their defaults, minimums and
# ceilings and are validated exactly like every other limit. They are resolved and
# validated only when a child aggregation runs, through
# ``ConfigService.get_child_aggregation_limit_snapshot``, which merges them into the
# request snapshot.
CHILD_AGGREGATION_LIMIT_NAMES = (
    "child_agg_parent_scan",
    "child_agg_parent_batch",
    "child_agg_top_n",
    "child_agg_max_seconds",
)

# Limits that only export_data_to_file uses. Kept out of QUERY_LIMIT_NAMES for the same
# reason as the child-aggregation limits.
EXPORT_LIMIT_NAMES = (
    "export_records",
    "export_document_records",
    "export_columns",
    "export_payload_bytes",
    "export_cell_characters",
)
# Limits that only export_records uses, kept separate for the same reason.
RECORD_EXPORT_LIMIT_NAMES = (
    "records_export_rows",
    "records_export_sync_rows",
    "records_export_parent_scan",
    "records_export_row_scan",
    "records_export_parent_batch",
    "records_export_sync_seconds",
    "records_export_job_seconds",
    "records_export_retention_days",
    "export_columns",
    "export_cell_characters",
)
