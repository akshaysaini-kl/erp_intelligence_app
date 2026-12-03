"""The "Brand - Create" Business Rule Set.

Derived from the Brand behaviour of ``kindlife_app`` (``utils/validation_hooks.py``,
``utils/duplicate_detector.py``, ``api/brand_api.py``) and ERPNext's Brand DocType:

* Every check runs as the logged-in user: create permission and User Permissions are
  checked first, and all reads only see records that user may read.
* PRE_EXECUTION: the name is usable as a record name, no Brand has the same or a
  similar name (the server refuses near duplicates on an API insert), and the
  ``brand_defaults`` rows point at records of their own company.
* PRE_COMMIT: the final payload has no server-owned or bypass fields
  (``workflow_state``, ``custom_disabled``, ``__confirmed_duplicate``, ...) and the
  name is checked again, because a Brand may have been created in between.
* POST_EXECUTION: the created Brand is read back, approved and enabled.

Same two layers as the other pilots. Site values (the similarity threshold from
Kindlife Settings, the state written after insert) default to ``None`` in the rule and
are set in the assignment override. Seeding creates what is missing and leaves existing
records untouched; ``force=True`` rewrites them. It does not commit.
"""

import json
from typing import Any

import frappe

from erp_intelligence.services.business_rules import constants as c

RULE_SET_NAME = "Brand - Create"
TARGET_DOCTYPE = "Brand"
OPERATION = "Create"

# Values read from erp.localhost: Kindlife Settings.similarity_threshold and the fields
# set_workflow_state_after_insert writes. Re-read them on another site.
SITE: dict[str, Any] = {
    "similarity_threshold": 80,
    "expected_state": {
        "workflow_state": "Approved",
        "custom_disabled": 0,
        "custom_disable_by_rapid_fuzz": 0,
    },
}

_DUPLICATE_PARAMS = {"similarity_threshold": None, "max_candidates": 5, "max_records": 20000}

_FORBIDDEN_PARAMS = {
    # Server-owned or set by the duplicate hook. "__" covers __confirmed_duplicate and
    # __ignore_duplicate_check, which skip the server's duplicate dialog.
    "forbidden_fields": [
        "name", "owner", "creation", "modified", "modified_by", "docstatus", "idx",
        "workflow_state", "custom_disabled", "custom_disable_by_rapid_fuzz",
    ],
    "forbidden_prefixes": ["__"],
    "forbidden_item_fields": [
        "name", "parent", "parenttype", "parentfield", "idx", "docstatus",
        "owner", "creation", "modified", "modified_by",
    ],
    "forbidden_item_prefixes": ["__"],
    "item_tables": ["brand_defaults"],
    "forbidden_truthy_fields": [],
    "forbidden_truthy_options": ["validate_only", "submit"],
    "allowed_fields": [],
}

_DEFAULTS_PARAMS = {
    "link_fields": {
        "default_warehouse": "Warehouse",
        "default_price_list": "Price List",
        "default_supplier": "Supplier",
        "buying_cost_center": "Cost Center",
        "selling_cost_center": "Cost Center",
        "expense_account": "Account",
        "income_account": "Account",
        "default_discount_account": "Account",
        "default_provisional_account": "Account",
        "deferred_expense_account": "Account",
        "deferred_revenue_account": "Account",
    },
    "company_bound_doctypes": ["Warehouse", "Cost Center", "Account"],
    "enabled_fields": {"Price List": "enabled"},
    "disabled_fields": {
        "Warehouse": "disabled", "Supplier": "disabled", "Cost Center": "disabled",
        "Account": "disabled",
    },
}


def _rule(
    code: str,
    name: str,
    category: str,
    stage: str,
    key: str,
    description: str,
    *,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "rule_code": code,
        "rule_name": name,
        "rule_category": category,
        "execution_stage": stage,
        "evaluator_key": key,
        "description": description,
        "default_severity": c.SEVERITY_CRITICAL,
        "is_blocking": 1,
        "enabled": 1,
        "default_parameters": parameters or {},
    }


RULES: list[dict[str, Any]] = [
    _rule(
        "BRAND_USER_CAN_CREATE", "The logged-in user may create the Brand", "Eligibility",
        c.PRE_EXECUTION, "brand.user_can_create",
        "Checks Brand create permission for the session user, then the same check on the payload "
        "so User Permissions on brand_defaults rows apply. Insert still enforces it.",
    ),
    _rule(
        "BRAND_NAME_VALID", "Brand name is present and usable as the record name", "Other",
        c.PRE_EXECUTION, "brand.name_valid",
        "Brand is named by its brand field. The name must be present, trimmed, single-spaced, "
        "at most 140 characters, without '<' or '>', and not 'Brand'.",
        parameters={"max_length": 140},
    ),
    _rule(
        "BRAND_NAME_NOT_DUPLICATE", "No existing or similar brand", "Duplicate Control",
        c.PRE_EXECUTION, "brand.name_not_duplicate",
        "Fails when a Brand with the same name exists (use it), or when one scores at or above "
        "the similarity threshold with the server's scorer. The server refuses such a name on an "
        "API insert; the desk 'Save Anyway' path saves it disabled and Pending Approval.",
        parameters=dict(_DUPLICATE_PARAMS),
    ),
    _rule(
        "BRAND_DEFAULTS_VALID", "Brand defaults belong to their company", "Eligibility",
        c.PRE_EXECUTION, "brand.defaults_valid",
        "Each brand_defaults row has a company, one row per company, and every linked warehouse, "
        "account and cost center exists, belongs to that company, is not a group and is not "
        "disabled. ERPNext does not check this for Brand.",
        parameters=dict(_DEFAULTS_PARAMS),
    ),
    _rule(
        "BRAND_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden payload fields are rejected", "Payload Safety",
        c.PRE_COMMIT, "brand.forbidden_payload_fields",
        "Rejects server-owned fields, the approval fields set by the duplicate hook, and any "
        "'__' field such as __confirmed_duplicate, which skips the server's duplicate check.",
        parameters=dict(_FORBIDDEN_PARAMS),
    ),
    _rule(
        "BRAND_COMMIT_USER_CAN_CREATE", "The logged-in user may create the Brand at commit",
        "Eligibility", c.PRE_COMMIT, "brand.user_can_create",
        "Repeats the permission check on the final payload right before the write.",
    ),
    _rule(
        "BRAND_COMMIT_NAME_NOT_DUPLICATE", "No existing or similar brand at commit",
        "Duplicate Control", c.PRE_COMMIT, "brand.name_not_duplicate",
        "Repeats the duplicate check on the final payload right before the write.",
        parameters=dict(_DUPLICATE_PARAMS),
    ),
    _rule(
        "BRAND_POST_CREATION_READBACK", "Post-creation read-back verification", "Verification",
        c.POST_EXECUTION, "brand.post_creation_readback",
        "Reads the created Brand back: name and brand match what was sent, it is approved and "
        "enabled, and the brand defaults were stored as sent.",
        parameters={"expected_state": None},
    ),
]

OVERRIDES: dict[str, dict[str, Any]] = {
    "BRAND_NAME_NOT_DUPLICATE": {"similarity_threshold": SITE["similarity_threshold"]},
    "BRAND_COMMIT_NAME_NOT_DUPLICATE": {"similarity_threshold": SITE["similarity_threshold"]},
    "BRAND_POST_CREATION_READBACK": {"expected_state": SITE["expected_state"]},
}


def _assignments() -> list[dict[str, Any]]:
    rows = []
    for position, rule in enumerate(RULES, start=1):
        override = OVERRIDES.get(rule["rule_code"])
        rows.append(
            {
                "business_rule": rule["rule_code"],
                "sequence": position * 10,
                "enabled": 1,
                "parameters_override": json.dumps(override, indent=1) if override else None,
            }
        )
    return rows


def seed_brand_create_rule_set(force: bool = False) -> dict[str, list[str]]:
    """Create the Brand rules and rule set. Returns the names created, updated and left alone."""
    outcome: dict[str, list[str]] = {"created": [], "updated": [], "unchanged": []}
    for rule in RULES:
        values = {**rule, "default_parameters": json.dumps(rule["default_parameters"], indent=1)}
        code = rule["rule_code"]
        if frappe.db.exists("Business Rule", code):
            if not force:
                outcome["unchanged"].append(code)
                continue
            doc = frappe.get_doc("Business Rule", code)
            doc.update(values)
            doc.save(ignore_permissions=True)
            outcome["updated"].append(code)
        else:
            frappe.get_doc({"doctype": "Business Rule", **values}).insert(ignore_permissions=True)
            outcome["created"].append(code)

    set_values = {
        "rule_set_name": RULE_SET_NAME,
        "target_doctype": TARGET_DOCTYPE,
        "operation": OPERATION,
        "enabled": 1,
        "version": "1",
        "description": (
            "Rules for creating a Brand master record, derived from the kindlife_app duplicate "
            "hooks and the ERPNext Brand DocType. The engine only advises; creation stays with "
            "the authorized execution layer."
        ),
        "rules": _assignments(),
    }
    if frappe.db.exists("Business Rule Set", RULE_SET_NAME):
        if force:
            doc = frappe.get_doc("Business Rule Set", RULE_SET_NAME)
            doc.update(set_values)
            doc.save(ignore_permissions=True)
            outcome["updated"].append(RULE_SET_NAME)
        else:
            outcome["unchanged"].append(RULE_SET_NAME)
    else:
        frappe.get_doc({"doctype": "Business Rule Set", **set_values}).insert(ignore_permissions=True)
        outcome["created"].append(RULE_SET_NAME)
    return outcome
