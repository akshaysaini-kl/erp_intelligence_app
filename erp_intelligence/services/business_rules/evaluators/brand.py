"""Brand evaluators for the "Brand - Create" rule set.

The rules mirror what the server does when a Brand is inserted on a site with
``kindlife_app`` (``utils/validation_hooks.py`` and ``utils/duplicate_detector.py``):

* ``validate_brand_duplicate`` compares the new name with every existing Brand using
  ``rapidfuzz.fuzz.token_sort_ratio`` on the lower-cased, stripped names. Exact
  (case-insensitive) matches are skipped there because the unique index on
  ``tabBrand.brand`` rejects them. A score at or above the Kindlife Settings
  ``similarity_threshold`` raises ``ValidationError`` for every caller that is not a
  data import, unless the document carries the private flag ``__confirmed_duplicate``
  (set by the desk "Save Anyway" dialog). So an API insert of a near-duplicate fails.
* ``set_workflow_state_after_insert`` then writes ``workflow_state = Approved`` and
  clears ``custom_disabled`` for a Brand that had no near match.
* ERPNext's ``Brand`` controller validates nothing, so ``brand_defaults`` rows are
  accepted even when a warehouse or account belongs to another company.

Site values (the similarity threshold, the expected state after insert) are rule
parameters, never constants here.
"""

from collections.abc import Mapping
from typing import Any

from erp_intelligence.services.business_rules.context import EvaluationContext
from erp_intelligence.services.business_rules.errors import RuleConfigurationError, RuleDataError
from erp_intelligence.services.business_rules.evaluators import sales_shared
from erp_intelligence.services.business_rules.evaluators.common import (
    Findings,
    is_blank,
    to_decimal,
)
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry

_SOURCE = "kindlife_app Brand hooks"
_NAME_SPECIAL_CHARACTERS = "<>"
_PAGE_SIZE = 500


def _evidence(tag: str, section: str, note: str) -> dict[str, str]:
    """Evidence note. ``tag``: V verified, C read in source code, U unverified."""
    return {"source": _SOURCE, "section": section, "tag": tag, "note": note}


def normalize_name(value: str) -> str:
    """Case-insensitive, whitespace-collapsed form used to detect an existing Brand."""
    return " ".join(value.split()).casefold()


def _payload_brand(context: EvaluationContext) -> str | None:
    value = context.payload.get("brand")
    return value if isinstance(value, str) and value.strip() else None


def _all_brands(context: EvaluationContext, max_records: int) -> list[dict[str, Any]]:
    """Every Brand the user may read, as ``{"name", "brand"}`` rows.

    The data layer has no offset and refuses ``>`` on text fields, so the rows are read
    in ``creation`` order with ``creation >= last seen`` and de-duplicated by name. The
    count is read first so a short result is reported as incomplete, never as complete.
    """
    total = context.data.count_records("Brand")
    if total > max_records:
        raise RuleDataError(
            f"There are {total} Brands, more than the {max_records} this rule may compare.",
            code="incomplete",
        )
    seen: dict[str, dict[str, Any]] = {}
    last_creation = None
    while len(seen) < total:
        filters = [("creation", ">=", last_creation)] if last_creation else []
        rows = context.data.fetch_records(
            "Brand",
            ["name", "brand", "creation"],
            filters,
            sort=[("creation", "asc"), ("name", "asc")],
            page_length=_PAGE_SIZE,
            require_complete=False,
        )
        fresh = [row for row in rows if row.get("name") not in seen]
        if not fresh:
            raise RuleDataError(
                f"Read {len(seen)} of {total} Brands. The evidence is incomplete.",
                code="incomplete",
            )
        for row in fresh:
            seen[row["name"]] = {"name": row["name"], "brand": row.get("brand")}
        last_creation = rows[-1].get("creation")
    return list(seen.values())


def _threshold(context: EvaluationContext) -> float:
    value = to_decimal(context.required_param("similarity_threshold"))
    if value is None or not 0 < value <= 100:
        raise RuleConfigurationError(
            f"Rule {context.rule.rule_code} parameter 'similarity_threshold' must be a number "
            "above 0 and at most 100"
        )
    return float(value)


# ------------------------------------------------------------------- permissions


def user_can_create(context: EvaluationContext) -> dict[str, Any]:
    """The logged-in user may create this Brand, including User Permissions on its rows."""
    details = {
        "evidence": _evidence(
            "C",
            "frappe.has_permission, Brand DocPerm",
            "The check runs as the session user that FAC authenticated. With the payload it also "
            "applies User Permissions, for example a Company restriction on brand_defaults rows.",
        )
    }
    if not context.data.has_permission("Brand", "create"):
        return context.failed(
            "Your role does not allow creating a Brand. Ask a user whose role may create Brands, "
            "or an administrator.",
            details,
        )
    if not context.data.has_permission("Brand", "create", context.payload):
        return context.failed(
            "You may create Brands, but your User Permissions do not allow one or more values in "
            "this payload (for example the company of a brand default row).",
            details,
        )
    return context.passed("You may create this Brand.", details)


# ----------------------------------------------------------------------- name format


def name_valid(context: EvaluationContext) -> dict[str, Any]:
    """The brand name is present and can be used as the record name unchanged."""
    value = context.payload.get("brand")
    if not isinstance(value, str) or is_blank(value):
        return context.needs_input("The brand name is required.", ["brand"])

    max_length = int(context.param("max_length", 140))
    findings = Findings()
    cleaned = " ".join(value.split())
    if value != value.strip():
        findings.fail(
            "The brand name has leading or trailing spaces. The record name would be trimmed "
            "but the brand field would keep them.",
            suggested=cleaned,
        )
    elif value != cleaned:
        findings.fail(
            "The brand name contains repeated spaces, tabs or line breaks.", suggested=cleaned
        )
    bad = sorted({char for char in value if char in _NAME_SPECIAL_CHARACTERS})
    if bad:
        findings.fail(f"The brand name contains characters Frappe refuses in a name: {' '.join(bad)}.")
    if len(value.strip()) > max_length:
        findings.fail(f"The brand name is longer than {max_length} characters.")
    if value.strip() == "Brand":
        findings.fail("A Brand cannot be named 'Brand'.")
    return findings.result(
        context,
        f"'{value}' is a valid brand name.",
        details={
            "brand": value,
            "evidence": _evidence(
                "C",
                "frappe.model.naming.validate_name, _field_autoname",
                "Brand is named by field:brand. Frappe strips the name and refuses '<', '>' and "
                "the DocType's own name.",
            ),
        },
    )


# -------------------------------------------------------------------- duplicates


def name_not_duplicate(context: EvaluationContext) -> dict[str, Any]:
    """No Brand has the same name, and none is similar enough for the server to refuse it."""
    value = _payload_brand(context)
    if value is None:
        return context.needs_input("The brand name is required.", ["brand"])

    threshold = _threshold(context)
    max_candidates = int(context.param("max_candidates", 5))
    max_records = int(context.param("max_records", 20000))
    try:
        from rapidfuzz import fuzz
    except ImportError:
        raise RuleConfigurationError(
            "rapidfuzz is not installed, so the similar-name check cannot run"
        ) from None

    brands = _all_brands(context, max_records)
    target = normalize_name(value)
    hook_value = value.lower().strip()
    exact: list[dict[str, Any]] = []
    similar: list[dict[str, Any]] = []
    for row in brands:
        existing = row.get("brand") or row.get("name") or ""
        if normalize_name(existing) == target or normalize_name(row.get("name") or "") == target:
            exact.append({"name": row["name"], "brand": existing})
            continue
        existing_hook = existing.lower().strip()
        if existing_hook == hook_value:
            continue
        score = fuzz.token_sort_ratio(hook_value, existing_hook)
        if score >= threshold:
            similar.append({"name": row["name"], "brand": existing, "similarity": round(score, 1)})
    similar.sort(key=lambda item: item["similarity"], reverse=True)

    details: dict[str, Any] = {
        "brand": value,
        "brands_compared": len(brands),
        "similarity_threshold": threshold,
        "evidence": _evidence(
            "C",
            "validation_hooks.validate_brand_duplicate, duplicate_detector.get_similar_records",
            "Same scorer and threshold as the server hook. A near match raises ValidationError "
            "on an API insert; only the desk 'Save Anyway' dialog saves it, disabled and "
            "Pending Approval.",
        ),
    }
    findings = Findings()
    if exact:
        details["existing"] = exact
        names = ", ".join(f"'{item['name']}'" for item in exact)
        findings.fail(
            f"Brand {names} already exists. Use it instead of creating a new one.",
            existing=exact,
        )
    if similar:
        shown = similar[:max_candidates]
        details["similar"] = shown
        listed = ", ".join(f"'{item['name']}' ({item['similarity']}%)" for item in shown)
        more = f" and {len(similar) - len(shown)} more" if len(similar) > len(shown) else ""
        findings.fail(
            f"Similar brands exist: {listed}{more}. The ERP refuses this name through the API. "
            "Use one of them, or create the brand in the ERP desk, where 'Save Anyway' saves it "
            "disabled and Pending Approval.",
            similar=shown,
        )
    return findings.result(
        context, f"No existing brand matches or resembles '{value}'.", details=details
    )


# ---------------------------------------------------------------- payload safety


def forbidden_payload_fields(context: EvaluationContext) -> dict[str, Any]:
    """Reject server-owned fields and the private flags that skip the duplicate check.

    The checks are the shared ones (``sales_shared.forbidden_payload_fields``); only the
    evidence note is specific to Brand.
    """
    result = sales_shared.forbidden_payload_fields(context)
    result["details"]["evidence"] = _evidence(
        "C",
        "brand_api.save_brand_with_bypass, validation_hooks.validate_brand_duplicate",
        "create_document copies every payload key onto the document, so __confirmed_duplicate "
        "would skip the near-duplicate refusal. workflow_state and custom_disabled are written by "
        "the hooks after insert.",
    )
    return result


# -------------------------------------------------------------------- brand defaults


def defaults_valid(context: EvaluationContext) -> dict[str, Any]:
    """Each ``brand_defaults`` row names one company and links that belong to it."""
    rows = context.payload.get("brand_defaults")
    if rows is None or rows == []:
        return context.passed(
            "Not applicable: no brand defaults were sent.", {"applicable": False}
        )
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        return context.failed("brand_defaults must be a list of rows.")

    link_fields: dict[str, str] = dict(context.required_param("link_fields"))
    company_bound = set(context.param("company_bound_doctypes", []))
    enabled_field: dict[str, str] = dict(context.param("enabled_fields", {}))
    disabled_field: dict[str, str] = dict(context.param("disabled_fields", {}))
    group_field = "is_group"

    findings = Findings()
    companies: dict[str, int] = {}
    wanted: dict[str, set[str]] = {}
    for index, row in enumerate(rows):
        company = row.get("company")
        if is_blank(company):
            findings.need(f"brand_defaults[{index}].company", f"Row {index + 1} has no company.")
            continue
        if company in companies:
            findings.fail(
                f"Rows {companies[company] + 1} and {index + 1} are both for company {company}.",
                row=index + 1,
            )
        companies.setdefault(company, index)
        wanted.setdefault("Company", set()).add(company)
        for field, doctype in link_fields.items():
            if not is_blank(row.get(field)):
                wanted.setdefault(doctype, set()).add(row[field])

    found: dict[str, dict[str, dict[str, Any]]] = {}
    for doctype, names in wanted.items():
        fields = ["name"]
        if doctype in company_bound:
            fields += ["company", group_field]
        if doctype in enabled_field:
            fields.append(enabled_field[doctype])
        if doctype in disabled_field:
            fields.append(disabled_field[doctype])
        records = context.data.fetch_by_names(doctype, sorted(names), fields)
        found[doctype] = {record["name"]: record for record in records}

    for index, row in enumerate(rows):
        company = row.get("company")
        if is_blank(company):
            continue
        if company not in found.get("Company", {}):
            findings.fail(f"Row {index + 1}: company {company} does not exist.", row=index + 1)
            continue
        for field, doctype in link_fields.items():
            value = row.get(field)
            if is_blank(value):
                continue
            record = found.get(doctype, {}).get(value)
            where = f"Row {index + 1}: {field} {value}"
            if record is None:
                findings.fail(f"{where} does not exist or cannot be read.", row=index + 1, field=field)
                continue
            if doctype in company_bound:
                if record.get("company") != company:
                    findings.fail(
                        f"{where} belongs to {record.get('company')}, not {company}.",
                        row=index + 1,
                        field=field,
                    )
                if to_decimal(record.get(group_field)):
                    findings.fail(f"{where} is a group.", row=index + 1, field=field)
            if doctype in enabled_field and not to_decimal(record.get(enabled_field[doctype])):
                findings.fail(f"{where} is not enabled.", row=index + 1, field=field)
            if doctype in disabled_field and to_decimal(record.get(disabled_field[doctype])):
                findings.fail(f"{where} is disabled.", row=index + 1, field=field)

    return findings.result(
        context,
        "Every brand default row names one company and links that belong to it.",
        details={
            "rows": len(rows),
            "evidence": _evidence(
                "C",
                "erpnext.setup.doctype.brand.brand.Brand",
                "The Brand controller has no validation. Items read these defaults per company "
                "(get_brand_defaults), so a wrong-company link reaches every item of the brand.",
            ),
        },
    )


# ----------------------------------------------------------------------- read-back


def _same(actual: Any, expected: Any) -> bool:
    left, right = to_decimal(actual), to_decimal(expected)
    if left is not None and right is not None:
        return left == right
    return str(actual if actual is not None else "") == str(expected if expected is not None else "")


def post_creation_readback(context: EvaluationContext) -> dict[str, Any]:
    """Read the created Brand back and compare its name, state and defaults with the request."""
    name = context.execution_result.get("name")
    if not isinstance(name, str) or is_blank(name):
        return context.needs_input(
            "The created Brand name is required to read it back.", ["execution_result.name"]
        )
    expected_state = context.required_param("expected_state")
    if not isinstance(expected_state, Mapping):
        raise RuleConfigurationError(
            f"Rule {context.rule.rule_code} parameter 'expected_state' must be an object"
        )

    rows = context.data.fetch_records(
        "Brand", ["name", "brand", *expected_state], [("name", "=", name)]
    )
    details: dict[str, Any] = {
        "document": name,
        "evidence": _evidence(
            "C",
            "validation_hooks.set_workflow_state_after_insert",
            "A Brand without a near match is set to Approved and enabled right after insert. "
            "Disabled or Pending Approval means the server flagged it as a near duplicate.",
        ),
    }
    if not rows:
        key = "readback_unverified_acknowledged"
        details["verification"] = "NOT_VERIFIED"
        message = (
            f"Brand {name} could not be read back by the current user. Do not create it again. "
            "Report the name and say it is unverified."
        )
        if context.is_confirmed(key):
            return context.warning(message + " Acknowledged by the user.", details)
        return context.needs_confirmation(message, [key], details)

    record = rows[0]
    findings = Findings()
    sent = _payload_brand(context)
    if sent is not None and record.get("brand") != sent.strip():
        findings.fail(f"brand is {record.get('brand')!r} but {sent!r} was sent.", field="brand")
    if record.get("name") != record.get("brand"):
        findings.fail(
            f"The record name {record.get('name')!r} differs from the brand {record.get('brand')!r}."
        )
    for field, expected in expected_state.items():
        if not _same(record.get(field), expected):
            findings.fail(f"{field} is {record.get(field)!r}, expected {expected!r}.", field=field)
    if to_decimal(record.get("custom_disabled")):
        findings.fail(
            "The brand is disabled, so the Item form does not offer it. The server saves a near "
            "duplicate this way until someone approves it."
        )

    sent_rows = context.payload.get("brand_defaults")
    sent_rows = [row for row in sent_rows if isinstance(row, Mapping)] if isinstance(sent_rows, list) else []
    if sent_rows:
        fields = sorted({"parent", "company", *(key for row in sent_rows for key in row)})
        stored = context.data.fetch_child_records("Item Default", "Brand", [name], fields)
        by_company = {row.get("company"): row for row in stored}
        if len(stored) != len(sent_rows):
            findings.fail(f"{len(stored)} brand default row(s) stored, {len(sent_rows)} sent.")
        for row in sent_rows:
            match = by_company.get(row.get("company"))
            if match is None:
                findings.fail(f"No brand default row stored for company {row.get('company')}.")
                continue
            for field, value in row.items():
                if not _same(match.get(field), value):
                    findings.fail(
                        f"brand_defaults for {row.get('company')}: {field} is "
                        f"{match.get(field)!r} but {value!r} was sent.",
                        field=field,
                    )

    details["verification"] = "READ_BACK_COMPARED"
    return findings.result(
        context, f"Brand {name} was read back, matches what was sent and is approved.", details=details
    )


EVALUATORS: dict[str, Any] = {
    "brand.user_can_create": user_can_create,
    "brand.name_valid": name_valid,
    "brand.name_not_duplicate": name_not_duplicate,
    "brand.defaults_valid": defaults_valid,
    "brand.forbidden_payload_fields": forbidden_payload_fields,
    "brand.post_creation_readback": post_creation_readback,
}


def register_all(registry: EvaluatorRegistry) -> None:
    """Register every Brand evaluator explicitly."""
    for key, evaluator in EVALUATORS.items():
        registry.register(key, evaluator, description=(evaluator.__doc__ or "").strip())
