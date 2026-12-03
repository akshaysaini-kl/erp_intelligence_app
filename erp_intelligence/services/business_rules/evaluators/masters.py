"""Evaluators for the master-data rule sets (Item, Item Price, Item MRP, Customer, Supplier,
Warehouse and the Item / Customer / Supplier Group trees).

The rules mirror what the server does when these records are saved on a site with
``kindlife_app`` and ``india_compliance`` (sources named in each evidence note):

* ``kindlife_app/custom_scripts/item.py``: EAN mandatory and format, EAN, brand + name,
  supplier SKU and buyer reference uniqueness, prohibited words, variants, MRP edits.
* ``kindlife_app/custom_scripts/item_price.py`` and ERPNext ``ItemPrice``: price list
  flags copied from the list, supplier taken from the Supplier whose default price list
  this is, margin, auto-approval for Purchase Managers.
* ``kindlife_app/kindlife_app/doctype/item_mrp``: one schedule per item and date, applied
  on submit when the date is today or earlier.
* ``custom_scripts/customer.py``, ``custom_scripts/supplier.py`` and india_compliance
  ``overrides/party.py``: PAN from GSTIN, PAN mandatory and unique, GST category.
* ``custom_scripts/warehouse.py``: the name is built from the nearest ancestor suffix.
* ``utils/validation_hooks.py``: the fuzzy duplicate hook on the group trees.

Operations other than Create send ``name`` plus only the changed fields. Evaluators that
need the whole record overlay the payload on the stored record, read as the logged-in
user through ``context.data``. Site values are rule parameters.
"""

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from erp_intelligence.services.business_rules.context import EvaluationContext
from erp_intelligence.services.business_rules.errors import RuleConfigurationError, RuleDataError
from erp_intelligence.services.business_rules.evaluators.common import (
    Findings,
    is_blank,
    parse_iso_date,
    to_decimal,
)
from erp_intelligence.services.business_rules.evaluators import generic
from erp_intelligence.services.business_rules.evaluators.generic import target_name
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry

_SOURCE = "kindlife_app / ERPNext / india_compliance master hooks"
_READBACK_KEY = "readback_unverified_acknowledged"
_PAGE_SIZE = 500
_PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_GSTIN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _evidence(section: str, note: str, tag: str = "C") -> dict[str, str]:
    """Evidence note. ``tag``: V verified, C read in source code, P policy, U unverified."""
    return {"source": _SOURCE, "section": section, "tag": tag, "note": note}


# ------------------------------------------------------------------ helpers


def _is_create(context: EvaluationContext) -> bool:
    return context.operation == "Create"


def _same(left: Any, right: Any) -> bool:
    a, b = to_decimal(left), to_decimal(right)
    if a is not None and b is not None:
        return a == b
    return str(left if left is not None else "").strip() == str(right if right is not None else "").strip()


def _truthy(value: Any) -> bool:
    number = to_decimal(value)
    return bool(number) if number is not None else bool(value)


def _holds(source: Mapping[str, Any], conditions: Mapping[str, Any] | None) -> bool:
    """Each condition is {field: value or list of values}; True/False test truthiness."""
    for field, allowed in (conditions or {}).items():
        value = source.get(field)
        if allowed is True or allowed is False:
            if _truthy(value) != allowed:
                return False
        elif isinstance(allowed, (list, tuple)):
            if not any(_same(value, item) for item in allowed):
                return False
        elif not _same(value, allowed):
            return False
    return True


def _not_triggered(context: EvaluationContext) -> dict[str, Any] | None:
    """On Update/Submit a rule with ``update_triggers`` runs only when one of them is sent,
    or when the workflow action is one of ``trigger_actions``."""
    triggers = context.param("update_triggers", None)
    if _is_create(context) or not triggers:
        return None
    if any(field in context.payload for field in triggers):
        return None
    if context.execution_options.get("workflow_action") in context.param("trigger_actions", []):
        return None
    return context.passed(
        f"Not applicable: none of {', '.join(triggers)} is changed.", {"applicable": False}
    )


def _merged(
    context: EvaluationContext, fields: list[str], doctype: str | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The record as it will be saved: the payload on Create, else stored record + payload."""
    doctype = doctype or context.target_doctype
    if _is_create(context):
        return dict(context.payload), None
    name = target_name(context)
    if name is None:
        return None, context.needs_input(f"The {doctype} name is required.", ["name"])
    available = context.data.available_fields(doctype)
    wanted = [field for field in dict.fromkeys(["name", *fields]) if field == "name" or field in available]
    rows = context.data.fetch_records(doctype, wanted, [("name", "=", name)])
    if not rows:
        return None, context.failed(
            f"{doctype} {name} does not exist or you are not allowed to read it.", {"document": name}
        )
    return {**rows[0], **context.payload}, None


def _rows(
    context: EvaluationContext, table: str, child_doctype: str, fields: list[str]
) -> list[dict[str, Any]]:
    """Child rows as they will be saved: the sent table, else the stored rows (Update)."""
    sent = context.payload.get(table)
    if isinstance(sent, list):
        return [dict(row) for row in sent if isinstance(row, Mapping)]
    name = target_name(context)
    if _is_create(context) or name is None:
        return []
    stored = context.data.fetch_child_records(
        child_doctype, context.target_doctype, [name], ["parent", "parentfield", *fields]
    )
    return [row for row in stored if row.get("parentfield") in (None, table)]


def _own_name(context: EvaluationContext) -> str | None:
    return None if _is_create(context) else target_name(context)


def _readback_missing(context: EvaluationContext, name: str, details: dict[str, Any]) -> dict[str, Any]:
    details["verification"] = "NOT_VERIFIED"
    message = (
        f"{name} could not be read back by you. Do not repeat the operation. Report it as unverified."
    )
    if context.is_confirmed(_READBACK_KEY):
        return context.warning(message + " Acknowledged by the user.", details)
    return context.needs_confirmation(message, [_READBACK_KEY], details)


def _confirm_or_pass(context: EvaluationContext, key: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    if context.is_confirmed(key):
        return context.passed(f"Acknowledged by the user: {message}", details)
    return context.needs_confirmation(message, [key], details)


def normalize_name(value: str) -> str:
    return " ".join(value.split()).casefold()


# --------------------------------------------------------------- permissions


def user_can(context: EvaluationContext) -> dict[str, Any]:
    """The logged-in user may perform ``ptype`` (create, write, submit) on this document."""
    ptype = context.param("ptype", "create")
    doctype = context.param("doctype", None) or context.target_doctype
    details = {
        "ptype": ptype,
        "evidence": _evidence(
            "frappe.has_permission",
            "Runs as the session user. With the values it also applies User Permissions on the "
            "document's links. The ERP checks again on save.",
        ),
    }
    if not context.data.has_permission(doctype, ptype):
        return context.failed(
            f"Your role does not allow {ptype} on {doctype}. Ask a user whose role allows it.", details
        )
    if _is_create(context):
        values = context.payload
    else:
        name = target_name(context)
        if name is None:
            return context.needs_input(f"The {doctype} name is required.", ["name"])
        # Frappe evaluates User Permissions and permission hooks on the document's values, so
        # the stored header fields (``permission_fields``) are loaded under the changes;
        # the changed fields alone would give false refusals.
        record, stop = _merged(context, list(context.param("permission_fields", [])), doctype)
        if stop:
            return stop
        values = {
            key: value for key, value in record.items()
            if not isinstance(value, (list, dict)) and not str(key).startswith("_")
        }
    if not context.data.has_permission(doctype, ptype, values):
        return context.failed(
            f"You may {ptype} {doctype} records, but your User Permissions do not allow one or "
            "more values of this document.",
            details,
        )
    return context.passed(f"You may {ptype} this {doctype}.", details)


class _ExistingFieldsData:
    """Data access that drops requested fields the DocType does not have (``docstatus`` on a
    non-submittable DocType is not in its metadata, so the data layer refuses it)."""

    def __init__(self, data: Any) -> None:
        self._data = data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._data, name)

    def fetch_records(self, doctype, fields, filters=(), **kwargs):
        available = self._data.available_fields(doctype) | {"name"}
        return self._data.fetch_records(doctype, [field for field in fields if field in available], filters, **kwargs)


def workflow_action_allowed(context: EvaluationContext) -> dict[str, Any]:
    """``generic.workflow_action_allowed`` for a workflow on a non-submittable DocType."""
    original = context.data
    context.data = _ExistingFieldsData(original)
    try:
        return generic.workflow_action_allowed(context)
    finally:
        context.data = original


def role_requires_confirmation(context: EvaluationContext) -> dict[str, Any]:
    """If the user holds one of ``roles`` a server hook has a side effect the user must approve."""
    roles = set(context.required_param("roles"))
    key = context.required_param("confirmation_key")
    message = context.required_param("message")
    held = sorted(roles & context.data.user_roles())
    details = {
        "roles_held": held,
        "evidence": _rule_evidence(context, "Role-dependent server hook."),
    }
    if not held:
        return context.passed(context.param("else_message", "No role-dependent side effect applies."), details)
    return _confirm_or_pass(context, key, message, details)


def _rule_evidence(context: EvaluationContext, note: str) -> dict[str, str]:
    configured = context.param("evidence", None)
    if isinstance(configured, Mapping):
        return {
            "source": str(configured.get("source", _SOURCE)),
            "section": str(configured.get("section", "")),
            "tag": str(configured.get("tag", "C")),
            "note": str(configured.get("note", note)),
        }
    return _evidence("", note)


# ------------------------------------------------------------- tree masters


def tree_name_valid(context: EvaluationContext) -> dict[str, Any]:
    """The name field is present and usable unchanged as the record name."""
    field = context.required_param("name_field")
    value = context.payload.get(field)
    if not isinstance(value, str) or is_blank(value):
        return context.needs_input(f"{field} is required.", [field])
    max_length = int(context.param("max_length", 140))
    findings = Findings()
    cleaned = " ".join(value.split())
    if value != value.strip():
        findings.fail(f"{field} has leading or trailing spaces.", suggested=cleaned)
    elif value != cleaned:
        findings.fail(f"{field} contains repeated spaces, tabs or line breaks.", suggested=cleaned)
    bad = sorted({char for char in value if char in "<>"})
    if bad:
        findings.fail(f"{field} contains characters Frappe refuses in a name: {' '.join(bad)}.")
    if len(value.strip()) > max_length:
        findings.fail(f"{field} is longer than {max_length} characters.")
    if value.strip() == context.target_doctype:
        findings.fail(f"A {context.target_doctype} cannot be named '{context.target_doctype}'.")
    return findings.result(
        context,
        f"'{value}' is a valid name.",
        details={
            field: value,
            "evidence": _evidence(
                "frappe.model.naming.validate_name",
                f"{context.target_doctype} is named by {field}; Frappe strips it and refuses '<' and '>'.",
            ),
        },
    )


def _all_names(context: EvaluationContext, doctype: str, field: str, max_records: int) -> list[dict[str, Any]]:
    """Every record the user may read, paged by ``creation`` (no offset in the data layer)."""
    total = context.data.count_records(doctype)
    if total > max_records:
        raise RuleDataError(
            f"There are {total} {doctype} records, more than the {max_records} this rule may compare.",
            code="incomplete",
        )
    seen: dict[str, dict[str, Any]] = {}
    last = None
    while len(seen) < total:
        rows = context.data.fetch_records(
            doctype,
            ["name", field, "creation"],
            [("creation", ">=", last)] if last else [],
            sort=[("creation", "asc"), ("name", "asc")],
            page_length=_PAGE_SIZE,
            require_complete=False,
        )
        fresh = [row for row in rows if row.get("name") not in seen]
        if not fresh:
            raise RuleDataError(f"Read {len(seen)} of {total} {doctype} records. The evidence is incomplete.", code="incomplete")
        for row in fresh:
            seen[row["name"]] = {"name": row["name"], field: row.get(field)}
        last = rows[-1].get("creation")
    return list(seen.values())


def tree_name_not_duplicate(context: EvaluationContext) -> dict[str, Any]:
    """No record has the same name, and none is similar enough for the duplicate hook to refuse it."""
    doctype = context.param("doctype", None) or context.target_doctype
    field = context.required_param("name_field")
    value = context.payload.get(field)
    if not isinstance(value, str) or is_blank(value):
        return context.needs_input(f"{field} is required.", [field])
    enabled = context.param("detection_enabled", None)
    if enabled is None:
        raise RuleConfigurationError(f"Rule {context.rule.rule_code} parameter 'detection_enabled' is not configured")
    threshold = to_decimal(context.required_param("similarity_threshold"))
    if threshold is None or not 0 < threshold <= 100:
        raise RuleConfigurationError(
            f"Rule {context.rule.rule_code} parameter 'similarity_threshold' must be above 0 and at most 100"
        )
    max_candidates = int(context.param("max_candidates", 5))
    fuzz = None
    if _truthy(enabled):
        try:
            from rapidfuzz import fuzz
        except ImportError:
            raise RuleConfigurationError("rapidfuzz is not installed, so the similar-name check cannot run") from None

    records = _all_names(context, doctype, field, int(context.param("max_records", 20000)))
    target = normalize_name(value)
    hook_value = value.lower().strip()
    exact, similar = [], []
    for row in records:
        existing = row.get(field) or row.get("name") or ""
        if normalize_name(existing) == target or normalize_name(row["name"]) == target:
            exact.append({"name": row["name"], field: existing})
            continue
        existing_hook = existing.lower().strip()
        if fuzz is None or existing_hook == hook_value:
            continue
        score = fuzz.token_sort_ratio(hook_value, existing_hook)
        if score >= float(threshold):
            similar.append({"name": row["name"], field: existing, "similarity": round(score, 1)})
    similar.sort(key=lambda item: item["similarity"], reverse=True)
    details: dict[str, Any] = {
        field: value,
        "records_compared": len(records),
        "similarity_threshold": float(threshold),
        "detection_enabled": bool(_truthy(enabled)),
        "evidence": _evidence(
            "validation_hooks.validate_*_duplicate, duplicate_detector.get_similar_records",
            "Same scorer and threshold as the server hook (token_sort_ratio on lower-cased, stripped "
            "names). A near match raises ValidationError on an API insert unless __confirmed_duplicate "
            "is sent; an exact match fails on the primary key.",
        ),
    }
    findings = Findings()
    if exact:
        details["existing"] = exact
        findings.fail(
            f"{doctype} {', '.join(repr(item['name']) for item in exact)} already exists. Use it.",
            existing=exact,
        )
    if similar:
        shown = similar[:max_candidates]
        details["similar"] = shown
        more = f" and {len(similar) - len(shown)} more" if len(similar) > len(shown) else ""
        findings.fail(
            f"Similar {doctype} records exist: "
            + ", ".join(f"'{item['name']}' ({item['similarity']}%)" for item in shown)
            + f"{more}. The ERP refuses this name through the API. Use one of them, or create it in "
            "the desk, where 'Save Anyway' saves it disabled and Pending Approval.",
            similar=shown,
        )
    return findings.result(context, f"No {doctype} matches or resembles '{value}'.", details=details)


# ------------------------------------------------------------------- Item


_ITEM_FIELDS = ["item_name", "item_group", "brand", "custom_ean", "is_stock_item", "has_variants", "variant_of",
                "custom_fulfilled_by", "custom_mrp"]


def _item_evidence(section: str, note: str) -> dict[str, str]:
    return _evidence(f"kindlife_app custom_scripts/item.py {section}", note)


def item_ean_mandatory(context: EvaluationContext) -> dict[str, Any]:
    """A stock item that is not a template and not in an exempt group needs custom_ean."""
    item, stop = _merged(context, _ITEM_FIELDS)
    if stop:
        return stop
    exempt = list(context.param("exempt_item_groups", ["Service Items"]))
    is_stock = item.get("is_stock_item")
    is_stock = context.param("default_is_stock_item", 1) if is_stock is None else is_stock
    details = {"evidence": _item_evidence(
        "validate_item_integrity",
        "Raises 'EAN is mandatory' for every stock item that is not a template and not in Service "
        "Items, whatever enable_ean_validation says.",
    )}
    if item.get("item_group") in exempt or _truthy(item.get("has_variants")) or not _truthy(is_stock):
        return context.passed("Not applicable: not a stock item, a template, or an exempt item group.",
                              {**details, "applicable": False})
    if is_blank(item.get("custom_ean")):
        return context.needs_input("EAN is mandatory for this stock item (custom_ean).", ["custom_ean"], details)
    return context.passed("The EAN is present.", details)


def ean_check_digit_ok(ean: str) -> bool:
    digits = [int(char) for char in ean]
    total = sum(digit * (3 if index % 2 == 0 else 1) for index, digit in enumerate(reversed(digits[:-1])))
    return (10 - total % 10) % 10 == digits[-1]


def item_ean_format(context: EvaluationContext) -> dict[str, Any]:
    """With EAN validation on: digits only, 8 or 13 long, valid check digit."""
    enabled = context.param("enable_ean_validation", None)
    if enabled is None:
        raise RuleConfigurationError(f"Rule {context.rule.rule_code} parameter 'enable_ean_validation' is not configured")
    item, stop = _merged(context, ["custom_ean"])
    if stop:
        return stop
    ean = item.get("custom_ean")
    details = {"evidence": _item_evidence("validate_ean", "Runs only when Kindlife Settings enable_ean_validation is on.")}
    if not _truthy(enabled) or is_blank(ean):
        return context.passed("Not applicable: EAN validation is off or no EAN.", {**details, "applicable": False})
    ean = str(ean)
    findings = Findings()
    stored = "" if _is_create(context) or "custom_ean" in context.payload else " The stored EAN is invalid, so every save of this item fails until it is corrected."
    if not ean.isdigit():
        findings.fail(f"EAN {ean!r} must contain only digits.{stored}")
    elif len(ean) not in (8, 13):
        findings.fail(f"EAN {ean!r} must be 8 or 13 digits long.{stored}")
    elif not ean_check_digit_ok(ean):
        findings.fail(f"EAN {ean!r} has an invalid check digit.{stored}")
    return findings.result(context, f"EAN {ean} is valid.", details=details)


def item_ean_unique(context: EvaluationContext) -> dict[str, Any]:
    """No other item has the EAN, except a template and its variants or sibling variants."""
    item, stop = _merged(context, ["custom_ean", "variant_of"])
    if stop:
        return stop
    ean = item.get("custom_ean")
    if is_blank(ean):
        return context.passed("Not applicable: no EAN.", {"applicable": False})
    own = _own_name(context)
    rows = context.data.fetch_records("Item", ["name", "variant_of"], [("custom_ean", "=", ean)], page_length=50, require_complete=False)
    variant_of = item.get("variant_of")
    offending = []
    for row in rows:
        if row["name"] == own:
            continue
        if variant_of and (row["name"] == variant_of or row.get("variant_of") == variant_of):
            continue
        if not variant_of and own and row.get("variant_of") == own:
            continue
        offending.append(row["name"])
    details = {"ean": ean, "existing": offending, "evidence": _item_evidence(
        "validate_ean_uniqueness", "Template/variant and sibling variants may share an EAN. Only items you may read are seen.")}
    if offending:
        return context.failed(f"EAN {ean} is already used by item(s) {', '.join(offending)}.", details)
    return context.passed(f"No other item uses EAN {ean}.", details)


def item_brand_name_unique(context: EvaluationContext) -> dict[str, Any]:
    """No other item has the same brand and (whitespace-collapsed) item name."""
    item, stop = _merged(context, ["brand", "item_name"])
    if stop:
        return stop
    brand, name = item.get("brand"), item.get("item_name")
    if is_blank(brand) or not isinstance(name, str) or is_blank(name):
        return context.passed("Not applicable: no brand or item name.", {"applicable": False})
    normalized = " ".join(name.split())
    own = _own_name(context)
    rows = context.data.fetch_records(
        "Item", ["name"], [("item_name", "=", normalized), ("brand", "=", brand)], page_length=20, require_complete=False
    )
    existing = [row["name"] for row in rows if row["name"] != own]
    details = {"brand": brand, "item_name": normalized, "existing": existing, "evidence": _item_evidence(
        "validate_brand_item_uniqueness",
        "item_name is whitespace-collapsed first; the database comparison ignores case.")}
    if existing:
        return context.failed(
            f"Item {', '.join(existing)} already has the name '{normalized}' for brand {brand}. Use it.", details
        )
    return context.passed(f"No other {brand} item is named '{normalized}'.", details)


def item_prohibited_words(context: EvaluationContext) -> dict[str, Any]:
    """item_name contains no word of the Prohibited Words list (whole alphanumeric tokens)."""
    item, stop = _merged(context, ["item_name"])
    if stop:
        return stop
    name = item.get("item_name")
    if not isinstance(name, str) or is_blank(name):
        return context.passed("Not applicable: no item name.", {"applicable": False})
    settings = context.param("settings_doctype", "Prohibited Words in Item Name")
    child = context.param("child_doctype", "Prohibited Words")
    field = context.param("word_field", "word")
    try:
        rows = context.data.fetch_child_records(child, settings, [settings], ["parent", field])
    except RuleDataError as exc:
        return context.warning(
            f"The prohibited-words list ({settings}) could not be read ({exc}). The ERP still refuses an item "
            "name with a prohibited word on save.",
            {"verification": "NOT_VERIFIED", "evidence": _item_evidence("validate_prohibited_words", "List unreadable.")},
        )
    words = {str(row[field]).lower() for row in rows if row.get(field)}
    found = [token for token in re.split(r"[^a-zA-Z0-9]+", name) if token and token.lower() in words]
    details = {"words_checked": len(words), "found": found, "evidence": _item_evidence(
        "validate_prohibited_words",
        "Tokens split on non-alphanumerics, compared case-insensitively. The server caches the list, "
        "so a word added recently may not be enforced yet.")}
    if found:
        return context.failed(f"The item name contains prohibited words: {', '.join(found)}.", details)
    return context.passed("The item name has no prohibited word.", details)


def _reuse_on_other_items(
    context: EvaluationContext, child_doctype: str, value_field: str, party_field: str, value: Any, party: Any
) -> list[str]:
    own = _own_name(context)
    parents = context.data.fetch_parents_by_child("Item", child_doctype, value_field, value, ["name"])
    others = [row["name"] for row in parents if row["name"] != own]
    if not others:
        return []
    rows = context.data.fetch_child_records(child_doctype, "Item", others, ["parent", party_field, value_field])
    key = str(value).strip().casefold()
    return sorted({
        row["parent"] for row in rows
        if row.get(party_field) == party and str(row.get(value_field) or "").strip().casefold() == key
    })


def item_supplier_rows(context: EvaluationContext) -> dict[str, Any]:
    """No supplier twice, at most one default, no supplier SKU reused by that supplier on another item."""
    rows = _rows(context, "supplier_items", "Item Supplier", ["supplier", "supplier_part_no", "custom_default_supplier"])
    details = {"rows": len(rows), "evidence": _item_evidence(
        "validate_supplier_items, validate_default_supplier",
        "A single row becomes the default; SKU '0' is exempt from the uniqueness check.")}
    if not rows:
        return context.passed("Not applicable: no supplier rows.", {**details, "applicable": False})
    findings = Findings()
    seen: set[str] = set()
    for index, row in enumerate(rows):
        supplier = row.get("supplier")
        if is_blank(supplier):
            continue
        if supplier in seen:
            findings.fail(f"Supplier '{supplier}' appears twice in the supplier table.", row=index + 1)
        seen.add(supplier)
    defaults = sum(1 for row in rows if _truthy(row.get("custom_default_supplier")))
    if len(rows) > 1 and defaults > 1:
        findings.fail("Only one supplier row may be the default supplier.")
    for index, row in enumerate(rows):
        sku = row.get("supplier_part_no")
        if is_blank(row.get("supplier")) or is_blank(sku) or str(sku).strip() == "0":
            continue
        items = _reuse_on_other_items(context, "Item Supplier", "supplier_part_no", "supplier", sku, row["supplier"])
        if items:
            findings.fail(
                f"Supplier '{row['supplier']}' already has SKU '{sku}' on item(s) {', '.join(items)}.",
                row=index + 1, items=items,
            )
    return findings.result(context, "Supplier rows are valid.", details=details)


def item_customer_rows(context: EvaluationContext) -> dict[str, Any]:
    """No customer twice, no buyer reference code reused for that customer on another item."""
    rows = _rows(context, "customer_items", "Item Customer Detail", ["customer_name", "ref_code"])
    details = {"rows": len(rows), "evidence": _item_evidence(
        "validate_customer_items", "Reference code '0' is exempt from the uniqueness check.")}
    if not rows:
        return context.passed("Not applicable: no customer rows.", {**details, "applicable": False})
    findings = Findings()
    seen: set[str] = set()
    for index, row in enumerate(rows):
        customer = row.get("customer_name")
        if is_blank(customer):
            continue
        if customer in seen:
            findings.fail(f"Customer '{customer}' appears twice in the customer table.", row=index + 1)
        seen.add(customer)
    for index, row in enumerate(rows):
        code = row.get("ref_code")
        if is_blank(row.get("customer_name")) or is_blank(code) or str(code).strip() == "0":
            continue
        items = _reuse_on_other_items(context, "Item Customer Detail", "ref_code", "customer_name", code, row["customer_name"])
        if items:
            findings.fail(
                f"Customer '{row['customer_name']}' already has reference code '{code}' on item(s) {', '.join(items)}.",
                row=index + 1, items=items,
            )
    return findings.result(context, "Customer rows are valid.", details=details)


def item_variant_valid(context: EvaluationContext) -> dict[str, Any]:
    """variant_of names a template (not a variant) and every attribute is declared on it."""
    item, stop = _merged(context, ["variant_of"])
    if stop:
        return stop
    template = item.get("variant_of")
    if is_blank(template):
        return context.passed("Not applicable: not a variant.", {"applicable": False})
    details = {"template": template, "evidence": _item_evidence(
        "validate_variant_attributes", "A variant of a variant and undeclared attributes are refused.")}
    records = context.data.fetch_by_names("Item", [template], ["name", "has_variants", "variant_of"])
    if not records:
        return context.failed(f"Template item {template} does not exist or cannot be read.", details)
    record = records[0]
    findings = Findings()
    if not is_blank(record.get("variant_of")):
        findings.fail(f"Item {template} is a variant and cannot be used as a template.")
    elif not _truthy(record.get("has_variants")):
        findings.fail(f"Item {template} is not a template (has_variants is off).")
    attributes = {row.get("attribute") for row in _rows(context, "attributes", "Item Variant Attribute", ["attribute"]) if row.get("attribute")}
    if attributes:
        declared = {
            row.get("attribute")
            for row in context.data.fetch_child_records("Item Variant Attribute", "Item", [template], ["parent", "attribute"])
        }
        illegal = sorted(attributes - declared)
        if illegal:
            findings.fail(f"Attributes {', '.join(illegal)} are not defined on template {template}.")
    return findings.result(context, f"{template} is a valid template for this variant.", details=details)


def item_brand_fulfilment(context: EvaluationContext) -> dict[str, Any]:
    """A Brand-fulfilled item without an Item Supplier row is skipped by the brand PO job: ask."""
    stop = _not_triggered(context)
    if stop:
        return stop
    item, stop = _merged(context, ["custom_fulfilled_by"])
    if stop:
        return stop
    details = {"evidence": _item_evidence(
        "custom_fulfilled_by (no server validation)",
        "The brand purchase-order job reads the item's Item Supplier rows; without one it logs an "
        "error and skips the line.")}
    if item.get("custom_fulfilled_by") != context.param("brand_value", "Brand"):
        return context.passed("Not applicable: not fulfilled by the brand.", {**details, "applicable": False})
    rows = _rows(context, "supplier_items", "Item Supplier", ["supplier"])
    if any(not is_blank(row.get("supplier")) for row in rows):
        return context.passed("The Brand-fulfilled item has a supplier row.", details)
    return _confirm_or_pass(
        context, context.param("confirmation_key", "brand_item_without_supplier_acknowledged"),
        "The item is fulfilled by the Brand but has no supplier row, so brand purchase orders will skip it. "
        "Add the brand's supplier, or confirm.",
        details,
    )


def item_mrp_not_edited(context: EvaluationContext) -> dict[str, Any]:
    """custom_mrp is not changed on an Item update unless Kindlife Settings allow_mrp_edit is on."""
    allow = context.param("allow_mrp_edit", None)
    if allow is None:
        raise RuleConfigurationError(f"Rule {context.rule.rule_code} parameter 'allow_mrp_edit' is not configured")
    details = {"evidence": _item_evidence(
        "validate_mrp_edit", "'MRP cannot be edited directly' unless allow_mrp_edit; use an Item MRP record.")}
    if _is_create(context) or "custom_mrp" not in context.payload:
        return context.passed("Not applicable: custom_mrp is not changed.", {**details, "applicable": False})
    if _truthy(allow):
        return context.passed("Direct MRP edits are allowed on this site.", details)
    name = target_name(context)
    if name is None:
        return context.needs_input("The Item name is required.", ["name"])
    records = context.data.fetch_records("Item", ["name", "custom_mrp"], [("name", "=", name)])
    if not records:
        return context.failed(f"Item {name} does not exist or you are not allowed to read it.", details)
    stored = records[0].get("custom_mrp")
    if stored is not None and not _same(stored, context.payload.get("custom_mrp") or 0):
        return context.failed(
            f"MRP cannot be edited directly ({stored} to {context.payload.get('custom_mrp')}). Create an Item MRP "
            "record with the new MRP and an effective date instead.",
            details,
        )
    return context.passed("custom_mrp is unchanged.", details)


# ------------------------------------------------------------------ Item Price


_PRICE_FIELDS = ["item_code", "price_list", "uom", "price_list_rate", "valid_from", "valid_upto", "customer",
                 "batch_no", "packing_unit", "custom_buying_price", "workflow_state", "custom_disable"]


def _price_evidence(section: str, note: str) -> dict[str, str]:
    return _evidence(f"ERPNext ItemPrice / kindlife_app item_price.py {section}", note)


def _price_list(context: EvaluationContext, name: Any) -> dict[str, Any] | None:
    if is_blank(name):
        return None
    rows = context.data.fetch_by_names("Price List", [name], ["name", "buying", "selling", "currency", "enabled"])
    return rows[0] if rows else None


def item_price_item_valid(context: EvaluationContext) -> dict[str, Any]:
    """The item exists, is not a template or disabled, and the UOM is one of its UOMs."""
    stop = _not_triggered(context)
    if stop:
        return stop
    price, stop = _merged(context, _PRICE_FIELDS)
    if stop:
        return stop
    details = {"evidence": _price_evidence(
        "validate_item, validate_item_template",
        "'Item Price cannot be created for the template item'; the UOM must be in the item's UOM table.")}
    code = price.get("item_code")
    if is_blank(code):
        return context.needs_input("item_code is required.", ["item_code"], details)
    records = context.data.fetch_by_names("Item", [code], ["name", "has_variants", "disabled", "stock_uom"])
    if not records:
        return context.failed(f"Item {code!r} does not exist or cannot be read. Use the exact item ID.", details)
    item = records[0]
    findings = Findings()
    if _truthy(item.get("has_variants")):
        findings.fail(f"Item Price cannot be created for the template item {code}.")
    if _truthy(item.get("disabled")):
        findings.fail(f"Item {code} is disabled.")
    uom = price.get("uom")
    if is_blank(uom):
        findings.need("uom", f"uom is required (the item's stock UOM is {item.get('stock_uom')}).")
    else:
        uoms = {row.get("uom") for row in context.data.fetch_child_records("UOM Conversion Detail", "Item", [code], ["parent", "uom"])}
        if uom not in uoms:
            findings.fail(f"UOM {uom} is not in item {code}'s UOM table ({', '.join(sorted(u for u in uoms if u))}).")
    return findings.result(context, f"Item {code} can be priced in {uom}.", details=details)


def merged_date_order(context: EvaluationContext) -> dict[str, Any]:
    """Date pairs of the record as saved are in order; ``default_today`` fields default to today."""
    pairs = list(context.required_param("pairs"))
    defaults = set(context.param("default_today", []))
    fields = [field for pair in pairs for field in pair]
    record, stop = _merged(context, fields)
    if stop:
        return stop
    findings = Findings()
    for earlier, later in pairs:
        first = parse_iso_date(record.get(earlier)) or (parse_iso_date(context.today) if earlier in defaults else None)
        second = parse_iso_date(record.get(later))
        if first and second and first > second:
            findings.fail(f"{earlier} ({first}) must not be after {later} ({second}).")
    return findings.result(context, "Dates are in order.", details={"evidence": _rule_evidence(context, "validate_from_to_dates.")})


def _ranges_overlap(a_from, a_upto, b_from, b_upto) -> bool:
    low = max(a_from, b_from)
    highs = [value for value in (a_upto, b_upto) if value is not None]
    return not highs or low <= min(highs)


def item_price_overlap(context: EvaluationContext) -> dict[str, Any]:
    """No exact duplicate price; an overlapping validity range of a live price needs confirmation."""
    stop = _not_triggered(context)
    if stop:
        return stop
    price, stop = _merged(context, _PRICE_FIELDS)
    if stop:
        return stop
    if is_blank(price.get("item_code")) or is_blank(price.get("price_list")):
        return context.passed("Not applicable: item or price list missing.", {"applicable": False})
    excluded = set(context.param("excluded_states", ["Rejected"]))
    rows = context.data.fetch_records(
        "Item Price",
        ["name", "uom", "valid_from", "valid_upto", "customer", "batch_no", "packing_unit", "workflow_state",
         "custom_disable", "price_list_rate"],
        [("item_code", "=", price["item_code"]), ("price_list", "=", price["price_list"])],
        page_length=_PAGE_SIZE,
    )
    own = _own_name(context)
    start = parse_iso_date(price.get("valid_from")) or parse_iso_date(context.today)
    end = parse_iso_date(price.get("valid_upto"))
    exact, overlapping = [], []
    for row in rows:
        if row["name"] == own:
            continue
        if not all(_same(row.get(field), price.get(field)) for field in ("uom", "customer", "batch_no")):
            continue
        if not _same(row.get("packing_unit") or 0, price.get("packing_unit") or 0):
            continue
        row_start = parse_iso_date(row.get("valid_from")) or start
        row_end = parse_iso_date(row.get("valid_upto"))
        summary = {"name": row["name"], "valid_from": str(row_start), "valid_upto": str(row_end) if row_end else None,
                   "workflow_state": row.get("workflow_state"), "price_list_rate": row.get("price_list_rate")}
        if row_start == start and row_end == end:
            exact.append(summary)
        elif _ranges_overlap(start, end, row_start, row_end) and row.get("workflow_state") not in excluded \
                and not _truthy(row.get("custom_disable")):
            overlapping.append(summary)
    details = {"compared": len(rows), "exact": exact, "overlapping": overlapping, "evidence": _price_evidence(
        "check_duplicates; get_item_price ordering",
        "ERPNext refuses an exact duplicate (same item, list, UOM, dates, customer, batch, packing unit). "
        "Overlapping ranges are saved; the newest valid_from among Approved, enabled prices wins.")}
    findings = Findings()
    key = context.param("confirmation_key", "item_price_overlap_acknowledged")
    if exact:
        findings.fail(
            f"Item Price {', '.join(item['name'] for item in exact)} already has the same item, price list, UOM "
            "and validity. Edit or end that price instead.")
    if overlapping and not context.is_confirmed(key):
        findings.confirm(
            key,
            f"Item Price {', '.join(item['name'] for item in overlapping)} overlaps this validity range. The ERP "
            "keeps both; the one with the newest valid_from wins once approved. Set valid_upto on the old one or confirm.",
        )
    return findings.result(context, "No other price for this item and list overlaps.", details=details)


def item_price_supplier_mapping(context: EvaluationContext) -> dict[str, Any]:
    """On a buying list the server sets supplier from the Supplier whose default_price_list it is."""
    stop = _not_triggered(context)
    if stop:
        return stop
    price, stop = _merged(context, ["price_list"])
    if stop:
        return stop
    plist = _price_list(context, price.get("price_list"))
    details: dict[str, Any] = {"evidence": _price_evidence(
        "item_price_validate (fill supplier)",
        "frappe.get_value('Supplier', {'default_price_list': list}): none gives an empty supplier, "
        "several give an arbitrary one.")}
    if plist is None or not _truthy(plist.get("buying")):
        return context.passed("Not applicable: not a buying price list.", {**details, "applicable": False})
    rows = context.data.fetch_records("Supplier", ["name"], [("default_price_list", "=", plist["name"])], page_length=20, require_complete=False)
    names = [row["name"] for row in rows]
    details["suppliers"] = names
    key = context.param("confirmation_key", "item_price_supplier_mapping_acknowledged")
    if len(names) == 1:
        return context.passed(f"The server will set supplier to {names[0]}.", details)
    if not names:
        return _confirm_or_pass(context, key, f"No Supplier has {plist['name']} as default price list, so this price "
                                "will have no supplier and PO price checks by supplier will not find it.", details)
    return _confirm_or_pass(context, key, f"Several Suppliers use {plist['name']} as default price list "
                            f"({', '.join(names)}); the server picks one of them arbitrarily.", details)


def item_price_currency(context: EvaluationContext) -> dict[str, Any]:
    """A price list in a foreign currency depends on an exchange-rate lookup: ask."""
    stop = _not_triggered(context)
    if stop:
        return stop
    company_currency = context.required_param("company_currency")
    price, stop = _merged(context, ["price_list"])
    if stop:
        return stop
    plist = _price_list(context, price.get("price_list"))
    details = {"evidence": _price_evidence(
        "set_conversion_rate_and_company_currency_rate",
        "A failed lookup stores a wrong conversion rate, which feeds custom_margin and the company-currency rate.")}
    if plist is None or plist.get("currency") in (None, "", company_currency):
        return context.passed("Not applicable: the price list is in the company currency.", {**details, "applicable": False})
    details["currency"] = plist.get("currency")
    return _confirm_or_pass(
        context, context.param("confirmation_key", "item_price_foreign_currency_acknowledged"),
        f"Price list {plist['name']} is in {plist['currency']}, not {company_currency}. The company-currency rate "
        "and margin depend on an exchange-rate lookup that can silently fail. Confirm, and check the stored "
        "conversion rate afterwards.",
        details,
    )


def item_price_margin(context: EvaluationContext) -> dict[str, Any]:
    """custom_margin (from custom_buying_price and the rate) is negative or below the minimum: ask."""
    stop = _not_triggered(context)
    if stop:
        return stop
    company_currency = context.required_param("company_currency")
    price, stop = _merged(context, _PRICE_FIELDS)
    if stop:
        return stop
    mrp = to_decimal(price.get("custom_buying_price"))
    rate = to_decimal(price.get("price_list_rate"))
    details: dict[str, Any] = {"evidence": _price_evidence(
        "item_price_validate", "custom_margin = (custom_buying_price - company-currency rate) / custom_buying_price * 100.")}
    if not mrp or rate is None:
        return context.passed("Not applicable: no custom_buying_price or rate.", {**details, "applicable": False})
    plist = _price_list(context, price.get("price_list"))
    if plist and plist.get("currency") not in (None, "", company_currency):
        return context.passed("Not applicable: foreign currency; see the currency rule.", {**details, "applicable": False})
    margin = (mrp - rate) / mrp * 100
    details["margin"] = float(round(margin, 2))
    minimum = context.param("min_margin", None)
    key = context.param("confirmation_key", "item_price_margin_acknowledged")
    if margin < 0:
        return _confirm_or_pass(context, key, f"The rate {rate} is above custom_buying_price (MRP) {mrp}: margin {round(margin, 2)}%.", details)
    if minimum is not None and margin < Decimal(str(minimum)):
        return _confirm_or_pass(context, key, f"The margin {round(margin, 2)}% is below {minimum}%.", details)
    return context.passed(f"Margin {round(margin, 2)}%.", details)


def item_price_locked(context: EvaluationContext) -> dict[str, Any]:
    """Price fields of an Approved (or Rejected) price are not edited in place: create a new price."""
    locked_states = list(context.required_param("locked_states"))
    locked_fields = list(context.required_param("locked_fields"))
    state_field = context.param("state_field", "workflow_state")
    if _is_create(context):
        return context.passed("Not applicable on Create.", {"applicable": False})
    sent = [field for field in locked_fields if field in context.payload]
    name = target_name(context)
    if name is None:
        return context.needs_input("The Item Price name is required.", ["name"])
    details = {"state": None, "evidence": _evidence(
        "Item Price Approval workflow (policy)",
        "The server lets anyone with write permission edit an Approved price. Policy: a price change is a new "
        "Item Price with a new valid_from, so the approval trail stays intact.", "P")}
    rows = context.data.fetch_records(context.target_doctype, ["name", state_field, *sent], [("name", "=", name)])
    if not rows:
        return context.failed(f"{context.target_doctype} {name} does not exist or you are not allowed to read it.", details)
    stored = rows[0]
    details["state"] = stored.get(state_field)
    changed = [field for field in sent if not _same(stored.get(field), context.payload.get(field))]
    if stored.get(state_field) in locked_states and changed:
        return context.failed(
            f"{name} is {stored.get(state_field)}; {', '.join(changed)} must not be edited in place. "
            "Create a new Item Price with a new valid_from (and end this one with valid_upto).",
            details,
        )
    return context.passed("No locked field of a closed price is changed.", details)


def item_price_computed(context: EvaluationContext) -> dict[str, Any]:
    """After the write: list flags, currency, supplier, company-currency rate and the state are as expected."""
    company_currency = context.required_param("company_currency")
    manager_roles = set(context.param("manager_roles", ["Purchase Manager"]))
    name = target_name(context, prefer_result=True)
    if name is None:
        return context.needs_input("The Item Price name is required to read it back.", ["execution_result.name"])
    details: dict[str, Any] = {"document": name, "evidence": _price_evidence(
        "update_price_list_details, item_price_validate, set_wokflow_state",
        "Flags and currency come from the list; supplier from the Supplier mapping; a Purchase Manager's new "
        "price is moved to Approved after insert, anyone else's stays Draft.")}
    rows = context.data.fetch_records("Item Price", [
        "name", "workflow_state", "price_list", "buying", "selling", "currency", "supplier", "price_list_rate",
        "custom_conversion_rate", "custom_price_list_ratecompany_currency"], [("name", "=", name)])
    if not rows:
        return _readback_missing(context, name, details)
    stored = rows[0]
    findings = Findings()
    plist = _price_list(context, stored.get("price_list"))
    if plist:
        for field in ("buying", "selling", "currency"):
            if not _same(stored.get(field), plist.get(field)):
                findings.fail(f"{field} is {stored.get(field)!r}, the price list has {plist.get(field)!r}.")
        if _truthy(plist.get("buying")):
            mapped = context.data.fetch_records("Supplier", ["name"], [("default_price_list", "=", plist["name"])], page_length=20, require_complete=False)
            if len(mapped) == 1 and stored.get("supplier") != mapped[0]["name"]:
                findings.fail(f"supplier is {stored.get('supplier')!r}, expected {mapped[0]['name']}.")
        if plist.get("currency") == company_currency:
            if not _same(stored.get("custom_price_list_ratecompany_currency"), stored.get("price_list_rate")):
                findings.fail("custom_price_list_ratecompany_currency differs from price_list_rate in company currency.")
        elif not to_decimal(stored.get("custom_conversion_rate")) or _same(stored.get("custom_conversion_rate"), 1):
            findings.warn(f"custom_conversion_rate is {stored.get('custom_conversion_rate')!r} for a {plist.get('currency')} "
                          "list; the exchange-rate lookup probably failed. Check the rate.")
    if _is_create(context):
        expected = context.param("manager_state", "Approved") if manager_roles & context.data.user_roles() else context.param("default_state", "Draft")
        if stored.get("workflow_state") != expected:
            findings.fail(f"workflow_state is {stored.get('workflow_state')!r}, expected {expected!r}.")
    details["verification"] = "READ_BACK_COMPARED"
    details["workflow_state"] = stored.get("workflow_state")
    return findings.result(context, f"{name}: computed fields and state are as expected.", details=details)


# -------------------------------------------------------------------- Item MRP


def item_mrp_new_value(context: EvaluationContext) -> dict[str, Any]:
    """new_mrp is above zero and differs from the item's current MRP."""
    record, stop = _merged(context, ["item_code", "new_mrp"])
    if stop:
        return stop
    details = {"evidence": _evidence("kindlife_app item_mrp.py _validate_new_mrp",
                                     "'New MRP must be greater than zero'; 'same as the current MRP'.")}
    code, new = record.get("item_code"), to_decimal(record.get("new_mrp"))
    findings = Findings()
    if is_blank(code):
        findings.need("item_code", "item_code is required.")
    if record.get("new_mrp") in (None, ""):
        findings.need("new_mrp", "new_mrp is required.")
    elif new is None or new <= 0:
        findings.fail("New MRP must be greater than zero.")
    if findings.clean and code:
        items = context.data.fetch_by_names("Item", [code], ["name", "custom_mrp"])
        if not items:
            findings.fail(f"Item {code!r} does not exist or cannot be read.")
        else:
            current = items[0].get("custom_mrp") or 0
            details["current_mrp"] = current
            if _same(current, new):
                findings.fail(f"New MRP {new} is the same as the current MRP. No change needed.")
    return findings.result(context, f"New MRP {new} differs from the current one.", details=details)


def item_mrp_submit_effect(context: EvaluationContext) -> dict[str, Any]:
    """Submitting with effective_from today or earlier applies the MRP at once and ends Item Prices: ask."""
    record, stop = _merged(context, ["item_code", "new_mrp", "effective_from"])
    if stop:
        return stop
    effective = parse_iso_date(record.get("effective_from"))
    details: dict[str, Any] = {"effective_from": str(effective) if effective else None, "evidence": _evidence(
        "kindlife_app item_mrp.py on_submit, apply_mrp, expire_old_mrp_item_prices",
        "On submit with effective_from <= today the Item MRP is written, prices carrying the old MRP get "
        "valid_upto = effective_from - 1, CS-Cart is synced and the transaction is committed. Later dates "
        "wait for the daily job.")}
    if effective is None:
        return context.needs_input("effective_from is required.", ["effective_from"], details)
    if effective > parse_iso_date(context.today):
        return context.passed(f"The new MRP is applied by the daily job on {effective}.", details)
    items = context.data.fetch_by_names("Item", [record.get("item_code")], ["name", "custom_mrp"])
    current = items[0].get("custom_mrp") if items else None
    prices = []
    if current:
        rows = context.data.fetch_records("Item Price", ["name", "valid_upto"],
                                          [("item_code", "=", record.get("item_code")), ("custom_buying_price", "=", current)],
                                          page_length=_PAGE_SIZE)
        prices = [row["name"] for row in rows if not row.get("valid_upto") or parse_iso_date(row["valid_upto"]) >= effective]
    details["item_prices_ended"] = prices
    return _confirm_or_pass(
        context, context.param("confirmation_key", "item_mrp_immediate_apply_acknowledged"),
        f"Submitting applies MRP {record.get('new_mrp')} to {record.get('item_code')} immediately (was {current}) and "
        f"ends {len(prices)} Item Price(s) carrying the old MRP. This cannot be undone without cancelling.",
        details,
    )


def item_mrp_readback(context: EvaluationContext) -> dict[str, Any]:
    """Read the Item MRP back: Create is Pending with old_mrp captured; Submit applied or scheduled."""
    mode = context.param("mode", "create")
    name = target_name(context, prefer_result=True)
    if name is None:
        return context.needs_input("The Item MRP name is required.", ["execution_result.name"])
    details: dict[str, Any] = {"document": name, "evidence": _evidence(
        "kindlife_app item_mrp.py", "old_mrp is captured on validate and before submit; status becomes Applied when applied.")}
    rows = context.data.fetch_records("Item MRP", ["name", "item_code", "docstatus", "status", "old_mrp", "new_mrp", "effective_from"], [("name", "=", name)])
    if not rows:
        return _readback_missing(context, name, details)
    record = rows[0]
    items = context.data.fetch_by_names("Item", [record.get("item_code")], ["name", "custom_mrp"])
    current = items[0].get("custom_mrp") if items else None
    findings = Findings()
    for field in ("item_code", "new_mrp", "effective_from"):
        if field in context.payload and not _same(record.get(field), context.payload[field]):
            findings.fail(f"{field} is {record.get(field)!r} but {context.payload[field]!r} was sent.")
    if mode == "submit":
        if not _same(record.get("docstatus"), 1):
            findings.fail(f"docstatus is {record.get('docstatus')}, expected 1.")
        effective = parse_iso_date(record.get("effective_from"))
        if effective and effective <= parse_iso_date(context.today):
            if record.get("status") != "Applied":
                findings.fail(f"status is {record.get('status')!r}; an MRP effective {effective} should be Applied.")
            if not _same(current, record.get("new_mrp")):
                findings.fail(f"Item custom_mrp is {current}, expected {record.get('new_mrp')}.")
        elif record.get("status") != "Pending":
            findings.fail(f"status is {record.get('status')!r}, expected Pending until {effective}.")
    else:
        if not _same(record.get("docstatus"), 0) or record.get("status") != "Pending":
            findings.fail(f"Expected a Pending draft, found docstatus {record.get('docstatus')} status {record.get('status')!r}.")
        if not _same(record.get("old_mrp") or 0, current or 0):
            findings.fail(f"old_mrp is {record.get('old_mrp')}, the item's MRP is {current}.")
    details["verification"] = "READ_BACK_COMPARED"
    return findings.result(context, f"{name} was read back and matches.", details=details)


# -------------------------------------------------------------- Customer / Supplier


def gstin_check_digit_ok(gstin: str) -> bool:
    factor, total, mod = 1, 0, len(_GSTIN_CHARS)
    for char in gstin[:-1]:
        digit = factor * _GSTIN_CHARS.find(char)
        total += digit // mod + digit % mod
        factor = 2 if factor == 1 else 1
    return gstin[-1] == _GSTIN_CHARS[(mod - total % mod) % mod]


_PARTY_FIELDS = ["gstin", "pan", "gst_category", "territory", "custom_type", "country", "is_transporter",
                 "gst_transporter_id", "supplier_group"]


def _upper(value: Any) -> str:
    return str(value).upper().strip() if not is_blank(value) else ""


def effective_pan(record: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    """The PAN the server will store: from the GSTIN when there is one, else the sent/stored PAN,
    else (Supplier) from a 15-character GST Transporter ID."""
    gstin = _upper(record.get("gstin"))
    if gstin:
        derived = gstin[2:12]
        return derived if _PAN.match(derived) else ""
    pan = _upper(payload.get("pan") if "pan" in payload else record.get("pan"))
    if pan:
        return pan
    transporter = _upper(record.get("gst_transporter_id"))
    return transporter[2:12] if len(transporter) == 15 else ""


def party_gstin_valid(context: EvaluationContext) -> dict[str, Any]:
    """GSTIN is 15 characters with a valid check digit, and the GST category fits it."""
    record, stop = _merged(context, _PARTY_FIELDS)
    if stop:
        return stop
    gstin, category = _upper(record.get("gstin")), record.get("gst_category")
    without = list(context.param("categories_without_gstin", ["Unregistered", "Overseas"]))
    details = {"gstin": gstin or None, "gst_category": category, "evidence": _evidence(
        "india_compliance overrides/party.py validate_party",
        "validate_gstin (length, check digit), set_gst_category (guessed from the GSTIN, which overwrites "
        "the sent category), validate_gst_category.")}
    findings = Findings()
    if gstin:
        if len(gstin) != 15:
            findings.fail(f"GSTIN {gstin} must have 15 characters.")
        elif not gstin_check_digit_ok(gstin):
            findings.fail(f"GSTIN {gstin} has an invalid check digit.")
        if category == "Unregistered":
            findings.fail("GST Category cannot be Unregistered for a party with a GSTIN.")
    elif not is_blank(category) and category not in without:
        findings.fail(f"Without a GSTIN the GST category must be {' or '.join(without)}; the server would replace {category!r}.")
    return findings.result(context, "GSTIN and GST category are consistent.", details=details)


def party_pan(context: EvaluationContext) -> dict[str, Any]:
    """PAN is valid, matches the GSTIN (and GST Transporter ID), and is present where mandatory."""
    record, stop = _merged(context, _PARTY_FIELDS)
    if stop:
        return stop
    required_when = context.param("required_when", None)
    exempt_when = context.param("exempt_when", None)
    gstin = _upper(record.get("gstin"))
    sent = _upper(context.payload.get("pan"))
    pan = effective_pan(record, context.payload)
    details = {"pan": pan or None, "evidence": _evidence(
        "india_compliance validate_pan; kindlife_app customer.py / supplier.py before_save",
        "india_compliance replaces the PAN with GSTIN[2:12]; kindlife requires it for Indian non-B2C customers "
        "and Indian suppliers and checks the GST Transporter ID's PAN.")}
    findings = Findings()
    if sent and gstin and sent != gstin[2:12]:
        findings.fail(f"PAN {sent} does not match the PAN in GSTIN {gstin} ({gstin[2:12]}). The server would replace it.")
    elif sent and not _PAN.match(sent):
        findings.fail(f"PAN {sent} has an invalid format (5 letters, 4 digits, 1 letter).")
    transporter = _upper(record.get("gst_transporter_id"))
    if pan and len(transporter) >= 15 and transporter[2:12] != pan:
        findings.fail(f"PAN {pan} does not match the PAN in GST Transporter ID {transporter}.")
    required = (required_when is None or _holds(record, required_when)) and not (exempt_when and _holds(record, exempt_when))
    if required and not pan:
        findings.need("pan", "PAN (or a GSTIN to derive it from) is mandatory for this party.")
    return findings.result(context, f"PAN {pan or '(none, not required)'} is valid.", details=details)


def party_pan_unique(context: EvaluationContext) -> dict[str, Any]:
    """No other record of the DocType has the PAN this record will store."""
    doctype = context.param("doctype", None) or context.target_doctype
    label = context.param("label_field", "name")
    record, stop = _merged(context, _PARTY_FIELDS)
    if stop:
        return stop
    pan = effective_pan(record, context.payload)
    if not pan:
        return context.passed("Not applicable: no PAN.", {"applicable": False})
    own = _own_name(context)
    rows = context.data.fetch_records(doctype, list(dict.fromkeys(["name", label])), [("pan", "=", pan)], page_length=20, require_complete=False)
    existing = [row["name"] for row in rows if row["name"] != own]
    details = {"pan": pan, "existing": existing, "evidence": _evidence(
        f"kindlife_app {doctype.lower()}.py validate_*_uniqueness",
        f"'The following {doctype.lower()}s already use the PAN'. The server checks every record; this rule only "
        "sees the records you may read.")}
    if existing:
        return context.failed(
            f"{doctype} {', '.join(existing)} already uses PAN {pan}. Use that record; the ERP refuses a second one "
            "with the same PAN (including updates of either).", details)
    return context.passed(f"No other {doctype} uses PAN {pan}.", details)


def supplier_transporter(context: EvaluationContext) -> dict[str, Any]:
    """A transporter needs a GST Transporter ID (or a GSTIN to copy) and is forced into the Transporter group."""
    group = context.param("transporter_group", "Transporter")
    record, stop = _merged(context, _PARTY_FIELDS)
    if stop:
        return stop
    details = {"evidence": _evidence(
        "kindlife_app supplier.py set_supplier_group / validate_mandatory_fields; india_compliance supplier.py",
        "is_transporter forces supplier_group = Transporter and requires gst_transporter_id, which "
        "india_compliance copies from the GSTIN when empty.")}
    if not _truthy(record.get("is_transporter")):
        return context.passed("Not applicable: not a transporter.", {**details, "applicable": False})
    findings = Findings()
    transporter, gstin = _upper(record.get("gst_transporter_id")), _upper(record.get("gstin"))
    if not transporter and not gstin:
        findings.need("gst_transporter_id", "A transporter needs gst_transporter_id (or a GSTIN to copy it from).")
    elif transporter and len(transporter) != 15:
        findings.fail(f"GST Transporter ID {transporter} must have 15 characters.")
    elif transporter and gstin and transporter[2:12] != gstin[2:12]:
        findings.fail("The PAN in the GST Transporter ID does not match the PAN in the GSTIN.")
    if "supplier_group" in context.payload and context.payload.get("supplier_group") not in (None, "", group):
        findings.fail(f"A transporter's supplier_group is forced to {group}; do not send {context.payload['supplier_group']!r}.")
    return findings.result(context, "Transporter details are consistent.", details=details)


# -------------------------------------------------------------------- Warehouse


def _warehouse_parent(context: EvaluationContext, parent_name: str) -> dict[str, Any] | None:
    rows = context.data.fetch_by_names(
        "Warehouse", [parent_name], ["name", "is_group", "company", "lft", "rgt", "custom_warehouse_suffix", "disabled"]
    )
    return rows[0] if rows else None


def derived_warehouse_name(context: EvaluationContext, warehouse_name: str, parent: Mapping[str, Any] | None) -> str:
    """``<warehouse_name> - <suffix>`` from the nearest ancestor (parent included) with a suffix."""
    if parent is None:
        return warehouse_name
    suffix = parent.get("custom_warehouse_suffix")
    if is_blank(suffix):
        rows = context.data.fetch_records(
            "Warehouse", ["name", "lft", "custom_warehouse_suffix"],
            [("lft", "<", parent["lft"]), ("rgt", ">", parent["rgt"]), ("custom_warehouse_suffix", "is", "set")],
            sort=[("lft", "desc")], page_length=1, require_complete=False,
        )
        suffix = rows[0].get("custom_warehouse_suffix") if rows else None
    return f"{warehouse_name} - {suffix}" if not is_blank(suffix) else warehouse_name


def warehouse_parent(context: EvaluationContext) -> dict[str, Any]:
    """The parent is an existing group of the same company, and the derived name is free."""
    name = context.payload.get("warehouse_name")
    parent_name = context.payload.get("parent_warehouse")
    company = context.payload.get("company")
    findings = Findings()
    if is_blank(name):
        findings.need("warehouse_name", "warehouse_name is required.")
    if is_blank(parent_name):
        findings.need("parent_warehouse", "parent_warehouse is required (the name suffix comes from it).")
    details: dict[str, Any] = {"evidence": _evidence(
        "kindlife_app warehouse.py autoname_based_on_parent; ERPNext NestedSet",
        "The name is '<warehouse_name> - <suffix>' from the nearest ancestor with custom_warehouse_suffix, "
        "or the plain warehouse_name when none has one.")}
    if not findings.clean:
        return findings.result(context, "", details=details)
    parent = _warehouse_parent(context, parent_name)
    if parent is None:
        return context.failed(f"Parent warehouse {parent_name!r} does not exist or cannot be read.", details)
    if not _truthy(parent.get("is_group")):
        findings.fail(f"Parent warehouse {parent_name} is not a group.")
    if _truthy(parent.get("disabled")):
        findings.fail(f"Parent warehouse {parent_name} is disabled.")
    if company and parent.get("company") and parent.get("company") != company:
        findings.fail(f"Parent warehouse {parent_name} belongs to {parent.get('company')}, not {company}.")
    expected = derived_warehouse_name(context, name, parent)
    details["expected_name"] = expected
    if context.data.fetch_records("Warehouse", ["name"], [("name", "=", expected)]):
        findings.fail(f"Warehouse {expected} already exists. Use it, or choose another warehouse_name.")
    return findings.result(context, f"The warehouse will be named {expected}.", details=details)


def warehouse_flags(context: EvaluationContext) -> dict[str, Any]:
    """QC and rejected flags are not both set, and the parent has no other QC / rejected child."""
    flags = dict(context.param("flags", {"custom_is_qc_warehouse": "QC", "is_rejected_warehouse": "rejected"}))
    set_flags = [field for field in flags if _truthy(context.payload.get(field))]
    details = {"evidence": _evidence(
        "kindlife_app purchase receipt / QC code (policy)",
        "The QC and rejection flows look up the first child warehouse with each flag under a parent, so a "
        "second one is never used.", "P")}
    if not set_flags:
        return context.passed("Not applicable: no QC or rejected flag.", {**details, "applicable": False})
    findings = Findings()
    if len(set_flags) > 1:
        findings.fail("A warehouse cannot be both the QC warehouse and the rejected warehouse.")
    parent = context.payload.get("parent_warehouse")
    if not is_blank(parent):
        for field in set_flags:
            rows = context.data.fetch_records("Warehouse", ["name"], [("parent_warehouse", "=", parent), (field, "=", 1)], page_length=5, require_complete=False)
            if rows:
                findings.fail(f"{parent} already has a {flags[field]} warehouse ({', '.join(row['name'] for row in rows)}); the code uses only the first.")
    return findings.result(context, "Warehouse flags are consistent.", details=details)


def warehouse_name_readback(context: EvaluationContext) -> dict[str, Any]:
    """The created warehouse has the name the suffix hook should give it."""
    created = target_name(context, prefer_result=True)
    if created is None or is_blank(context.payload.get("warehouse_name")):
        return context.needs_input("The created warehouse name is required.", ["execution_result.name"])
    parent_name = context.payload.get("parent_warehouse")
    parent = _warehouse_parent(context, parent_name) if not is_blank(parent_name) else None
    expected = derived_warehouse_name(context, context.payload["warehouse_name"], parent)
    details = {"document": created, "expected_name": expected, "verification": "READ_BACK_COMPARED",
               "evidence": _evidence("kindlife_app warehouse.py autoname_based_on_parent", "Derived name.")}
    if created != expected:
        return context.failed(f"The warehouse was named {created}, expected {expected}.", details)
    return context.passed(f"The warehouse is named {expected}.", details)


EVALUATORS: dict[str, Any] = {
    "masters.user_can": user_can,
    "masters.workflow_action_allowed": workflow_action_allowed,
    "masters.role_requires_confirmation": role_requires_confirmation,
    "masters.tree_name_valid": tree_name_valid,
    "masters.tree_name_not_duplicate": tree_name_not_duplicate,
    "masters.item_ean_mandatory": item_ean_mandatory,
    "masters.item_ean_format": item_ean_format,
    "masters.item_ean_unique": item_ean_unique,
    "masters.item_brand_name_unique": item_brand_name_unique,
    "masters.item_prohibited_words": item_prohibited_words,
    "masters.item_supplier_rows": item_supplier_rows,
    "masters.item_customer_rows": item_customer_rows,
    "masters.item_variant_valid": item_variant_valid,
    "masters.item_brand_fulfilment": item_brand_fulfilment,
    "masters.item_mrp_not_edited": item_mrp_not_edited,
    "masters.item_price_item_valid": item_price_item_valid,
    "masters.merged_date_order": merged_date_order,
    "masters.item_price_overlap": item_price_overlap,
    "masters.item_price_supplier_mapping": item_price_supplier_mapping,
    "masters.item_price_currency": item_price_currency,
    "masters.item_price_margin": item_price_margin,
    "masters.item_price_locked": item_price_locked,
    "masters.item_price_computed": item_price_computed,
    "masters.item_mrp_new_value": item_mrp_new_value,
    "masters.item_mrp_submit_effect": item_mrp_submit_effect,
    "masters.item_mrp_readback": item_mrp_readback,
    "masters.party_gstin_valid": party_gstin_valid,
    "masters.party_pan": party_pan,
    "masters.party_pan_unique": party_pan_unique,
    "masters.supplier_transporter": supplier_transporter,
    "masters.warehouse_parent": warehouse_parent,
    "masters.warehouse_flags": warehouse_flags,
    "masters.warehouse_name_readback": warehouse_name_readback,
}


def register_all(registry: EvaluatorRegistry) -> None:
    """Register every master-data evaluator explicitly."""
    for key, evaluator in EVALUATORS.items():
        registry.register(key, evaluator, description=(evaluator.__doc__ or "").strip())
