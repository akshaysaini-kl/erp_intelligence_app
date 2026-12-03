"""Shared builders and the seeder used by the process rule-set modules.

A process module defines ``RULE_SETS``: a list of
``{"name", "doctype", "operation", "description", "rules": [(rule, override), ...]}``.
A rule is a dict built with ``rule()``; one rule record may be assigned to several sets
(the same rule code in two sets is one Business Rule). The override holds site values.

``ADDITIONS`` lists rules to append to a rule set that already exists on sites, for
example a missing stage. They are appended only when the set has no assignment for
that rule yet, so desk edits are never overwritten.
"""

import json
from typing import Any

import frappe

from erp_intelligence.services.business_rules import constants as c

CRITICAL, WARNING = c.SEVERITY_CRITICAL, c.SEVERITY_WARNING
PRE, COMMIT, POST = c.PRE_EXECUTION, c.PRE_COMMIT, c.POST_EXECUTION

# Applicability parameters every generic evaluator accepts. Declared on each rule so an
# assignment override may set them.
APPLICABILITY = {"only_when": None, "skip_when": None, "only_when_options": None}


def rule(
    code: str,
    name: str,
    category: str,
    stage: str,
    key: str,
    description: str,
    *,
    severity: str = CRITICAL,
    blocking: bool = True,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params = dict(parameters or {})
    if key.startswith("generic."):
        params = {**APPLICABILITY, **params}
    return {
        "rule_code": code,
        "rule_name": name,
        "rule_category": category,
        "execution_stage": stage,
        "evaluator_key": key,
        "description": description,
        "default_severity": severity,
        "is_blocking": 1 if blocking else 0,
        "enabled": 1,
        "default_parameters": params,
    }


# ------------------------------------------------------------------ archetypes


def action_allowed(code: str, name: str, transitions: list[dict[str, Any]], *, optional: bool = False, **extra):
    """PRE: the workflow action exists from the current state and the user holds its role."""
    return rule(
        code, name, "Eligibility", PRE, "generic.workflow_action_allowed",
        "The action must be one the active workflow offers from the current state, and the "
        "logged-in user must hold one of its roles.",
        parameters={"transitions": transitions, "state_field": "workflow_state", "optional": optional, "evidence": None, **extra},
    )


def state_is(code: str, name: str, allowed: dict[str, Any], *, forbidden: dict[str, Any] | None = None,
             explanation: str = "", stage: str = PRE, **extra):
    return rule(
        code, name, "Eligibility", stage, "generic.document_state",
        f"The stored document must have {allowed}.",
        parameters={"allowed": allowed, "forbidden": forbidden or {}, "explanation": explanation, "evidence": None, **extra},
    )


def explicit(code: str, name: str, key: str, message: str, *, severity: str = CRITICAL, **extra):
    """COMMIT: the user explicitly asked for the operation (a confirmation bound to the request)."""
    return rule(
        code, name, "Payload Safety", COMMIT, "generic.explicit_instruction",
        f"Only on the user's explicit instruction ({key}). The assistant never does this on its own.",
        severity=severity,
        parameters={"confirmation_key": key, "message": message, "label_field": "name",
                    "forbidden_truthy_options": ["validate_only"], "evidence": None, **extra},
    )


def no_live(code: str, name: str, links: list[dict[str, Any]], *, mode: str = "fail",
            confirmation_key: str = "linked_documents_acknowledged", severity: str = CRITICAL, **extra):
    return rule(
        code, name, "Duplicate Control", PRE, "generic.no_live_documents",
        "No live document may depend on this one: " + ", ".join(link.get("label", link["doctype"]) for link in links) + ".",
        severity=severity,
        parameters={"links": links, "mode": mode, "confirmation_key": confirmation_key, "evidence": None, **extra},
    )


def notice(code: str, name: str, message: str, *, stage: str = POST, **extra):
    return rule(
        code, name, "Verification", stage, "generic.notice", message, severity=WARNING, blocking=False,
        parameters={"message": message, "evidence": None, **extra},
    )


def readback(code: str, name: str, *, expected: dict[str, Any] | None = None, compare_payload: bool = True,
             tables: list[str] | None = None, ignore_fields: list[str] | None = None,
             expected_after_action: dict[str, Any] | None = None, **extra):
    return rule(
        code, name, "Verification", POST, "generic.readback",
        "Reads the document back as the logged-in user and compares it with what was sent and the "
        f"expected state {expected or {}}.",
        parameters={"expected": expected or {}, "compare_payload": compare_payload, "tables": tables or [],
                    "ignore_fields": ignore_fields or [], "expected_after_action": expected_after_action or {},
                    "evidence": None, **extra},
    )


def ledger(code: str, name: str, which: str, expect: str = "posted", **extra):
    return rule(
        code, name, "Verification", POST, "generic.ledger_posted",
        f"After the operation the {'stock ledger' if which == 'stock' else 'general ledger'} entries "
        f"of the voucher are {expect}.",
        parameters={"ledger": which, "expect": expect, "require_entries": True, "evidence": None, **extra},
    )


def forbidden(code: str, name: str, fields: list[str], *, prefixes: list[str] | None = None,
              item_fields: list[str] | None = None, item_prefixes: list[str] | None = None,
              item_tables: list[str] | None = None, truthy_fields: list[str] | None = None,
              options: list[str] | None = None, allowed: list[str] | None = None, **extra):
    return rule(
        code, name, "Payload Safety", COMMIT, "generic.forbidden_payload_fields",
        "Rejects fields owned by the server, the workflow or a hook, and options that bypass them.",
        parameters={
            "forbidden_fields": fields,
            "forbidden_prefixes": ["__", *(prefixes or [])],
            "forbidden_item_fields": item_fields or ["name", "parent", "parenttype", "parentfield", "idx", "docstatus"],
            "forbidden_item_prefixes": ["__", *(item_prefixes or [])],
            "item_tables": item_tables or ["items"],
            "forbidden_truthy_fields": truthy_fields or [],
            "forbidden_truthy_options": options if options is not None else ["validate_only", "submit"],
            "allowed_fields": allowed or [],
            "evidence": None,
            **extra,
        },
    )


SERVER_FIELDS = ["owner", "creation", "modified", "modified_by", "docstatus", "idx", "amended_from"]
WORKFLOW_FIELDS = ["workflow_state", "status"]


# --------------------------------------------------------------------- seeding


def all_rules(rule_sets: list[dict[str, Any]], additions: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """Every distinct rule, in first-use order. A code used twice must be the same definition."""
    seen: dict[str, dict[str, Any]] = {}
    for definition in [*rule_sets, *additions]:
        for item, _override in definition["rules"]:
            code = item["rule_code"]
            if code in seen and seen[code] != item:
                raise ValueError(f"Rule {code} is defined twice with different content")
            seen.setdefault(code, item)
    return list(seen.values())


def _assignment(item: dict[str, Any], override: dict[str, Any] | None, sequence: int) -> dict[str, Any]:
    return {
        "business_rule": item["rule_code"],
        "sequence": sequence,
        "enabled": 1,
        "parameters_override": json.dumps(override, indent=1) if override else None,
    }


def seed(rule_sets: list[dict[str, Any]], additions: list[dict[str, Any]] = (), force: bool = False) -> dict[str, list[str]]:
    """Create missing rules and rule sets, and append ``additions`` to existing sets.

    Existing records are left alone unless ``force`` is True. Does not commit.
    """
    outcome: dict[str, list[str]] = {"created": [], "updated": [], "unchanged": [], "appended": []}
    for item in all_rules(rule_sets, additions):
        values = {**item, "default_parameters": json.dumps(item["default_parameters"], indent=1)}
        code = item["rule_code"]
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

    for definition in rule_sets:
        name = definition["name"]
        values = {
            "rule_set_name": name,
            "target_doctype": definition["doctype"],
            "operation": definition["operation"],
            "enabled": 1,
            "version": "1",
            "description": definition["description"]
            + " The engine only advises; the write stays with the authorized execution layer.",
            "rules": [
                _assignment(item, override, position * 10)
                for position, (item, override) in enumerate(definition["rules"], start=1)
            ],
        }
        if frappe.db.exists("Business Rule Set", name):
            if not force:
                outcome["unchanged"].append(name)
                continue
            doc = frappe.get_doc("Business Rule Set", name)
            doc.update(values)
            doc.save(ignore_permissions=True)
            outcome["updated"].append(name)
        else:
            frappe.get_doc({"doctype": "Business Rule Set", **values}).insert(ignore_permissions=True)
            outcome["created"].append(name)

    for addition in additions:
        name = addition["name"]
        if not frappe.db.exists("Business Rule Set", name):
            outcome["unchanged"].append(f"{name} (missing, nothing appended)")
            continue
        doc = frappe.get_doc("Business Rule Set", name)
        present = {row.business_rule for row in doc.rules}
        top = max([row.sequence or 0 for row in doc.rules] or [0])
        changed = False
        for item, override in addition["rules"]:
            if item["rule_code"] in present:
                continue
            top += 10
            doc.append("rules", _assignment(item, override, top))
            outcome["appended"].append(f"{name}: {item['rule_code']}")
            changed = True
        if changed:
            doc.save(ignore_permissions=True)
    return outcome
