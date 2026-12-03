"""Generic, parameter-driven evaluators shared by every rule set.

Each evaluator here implements one archetype from the rule-set conventions (state
checks, workflow action and role checks, explicit-instruction confirmations, linked
document guards, read-backs, ledger checks). Everything process-specific (state names,
roles, field names, linked DocTypes) is a rule parameter, never a constant here.

Operations other than Create send the target document's ``name`` in the payload. A
workflow action sends ``execution_options.workflow_action``. Every read runs as the
logged-in user through ``context.data``.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from erp_intelligence.services.business_rules.context import EvaluationContext
from erp_intelligence.services.business_rules.errors import RuleConfigurationError
from erp_intelligence.services.business_rules.evaluators import sales_shared
from erp_intelligence.services.business_rules.evaluators.common import (
    Findings,
    is_blank,
    parse_iso_date,
    to_decimal,
)
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry

_SOURCE = "Business rule conventions"
_READBACK_KEY = "readback_unverified_acknowledged"


def evidence(tag: str, section: str, note: str) -> dict[str, str]:
    """Evidence note. ``tag``: V verified, W workflow config, C source code, S spec, U unverified."""
    return {"source": _SOURCE, "section": section, "tag": tag, "note": note}


def _rule_evidence(context: EvaluationContext, default_note: str) -> dict[str, str]:
    """Evidence from the rule's ``evidence`` parameter, else a default note."""
    configured = context.param("evidence", None)
    if isinstance(configured, Mapping):
        return {
            "source": str(configured.get("source", _SOURCE)),
            "section": str(configured.get("section", "")),
            "tag": str(configured.get("tag", "C")),
            "note": str(configured.get("note", default_note)),
        }
    return evidence("C", "", default_note)


def _matches(actual: Any, expected: Any) -> bool:
    """``expected`` may be a scalar or a list of allowed values. Numbers compare by value."""
    if isinstance(expected, (list, tuple)):
        return any(_matches(actual, item) for item in expected)
    left, right = to_decimal(actual), to_decimal(expected)
    if left is not None and right is not None:
        return left == right
    return str(actual if actual is not None else "") == str(expected if expected is not None else "")


def target_name(context: EvaluationContext, *, prefer_result: bool = False) -> str | None:
    """The document the operation acts on: ``execution_result.name`` or ``payload.name``."""
    sources = (context.execution_result, context.payload) if prefer_result else (context.payload,)
    for source in sources:
        value = source.get("name")
        if isinstance(value, str) and value.strip():
            return value
    return None


def load_target(
    context: EvaluationContext,
    fields: list[str],
    *,
    doctype: str | None = None,
    prefer_result: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(record, None)`` or ``(None, result)`` when the target cannot be used."""
    name = target_name(context, prefer_result=prefer_result)
    if name is None:
        source = "execution_result.name" if prefer_result else "name"
        return None, context.needs_input(f"The {doctype or context.target_doctype} name is required.", [source])
    doctype = doctype or context.target_doctype
    rows = context.data.fetch_records(doctype, list(dict.fromkeys(["name", *fields])), [("name", "=", name)])
    if not rows:
        return None, context.failed(
            f"{doctype} {name} does not exist or you are not allowed to read it.",
            {"document": name},
        )
    return rows[0], None


def _truthy(value: Any) -> bool:
    number = to_decimal(value)
    return bool(number) if number is not None else bool(value)


def _condition_holds(source: Mapping[str, Any], conditions: Mapping[str, Any]) -> bool:
    """Each condition is {field: allowed}; ``True``/``False`` test truthiness."""
    for field, allowed in conditions.items():
        value = source.get(field)
        if allowed is True or allowed is False:
            if _truthy(value) != allowed:
                return False
        elif not _matches(value, allowed):
            return False
    return True


def not_applicable_reason(context: EvaluationContext) -> str | None:
    """Return why the rule does not apply, from the optional applicability parameters.

    ``only_when`` / ``skip_when`` test the payload, ``only_when_options`` tests
    ``execution_options`` (for example one workflow action).
    """
    only_when = context.param("only_when", None)
    if only_when and not _condition_holds(context.payload, only_when):
        return f"applies only when {only_when}"
    skip_when = context.param("skip_when", None)
    if skip_when and _condition_holds(context.payload, skip_when):
        return f"skipped when {skip_when}"
    only_options = context.param("only_when_options", None)
    if only_options and not _condition_holds(context.execution_options, only_options):
        return f"applies only when execution_options {only_options}"
    return None


def applicable(evaluator):
    """Wrap an evaluator so the applicability parameters can turn it into a 'not applicable' PASS."""

    def wrapper(context: EvaluationContext) -> dict[str, Any]:
        reason = not_applicable_reason(context)
        if reason:
            return context.passed(f"Not applicable: {reason}.", {"applicable": False})
        return evaluator(context)

    wrapper.__doc__ = evaluator.__doc__
    wrapper.__name__ = evaluator.__name__
    return wrapper


# ------------------------------------------------------------------ state checks


def document_state(context: EvaluationContext) -> dict[str, Any]:
    """The stored document is in an allowed state (docstatus, workflow_state, status, flags)."""
    allowed: dict[str, Any] = dict(context.param("allowed", {}))
    forbidden: dict[str, Any] = dict(context.param("forbidden", {}))
    if not allowed and not forbidden:
        raise RuleConfigurationError(f"Rule {context.rule.rule_code} needs 'allowed' or 'forbidden'")
    explanation = context.param("explanation", "")
    record, stop = load_target(context, sorted({*allowed, *forbidden}))
    if stop:
        return stop
    findings = Findings()
    for field, values in allowed.items():
        if not _matches(record.get(field), values):
            findings.fail(
                f"{field} is {record.get(field)!r}; it must be {values!r}.", field=field
            )
    for field, values in forbidden.items():
        if _matches(record.get(field), values):
            findings.fail(f"{field} is {record.get(field)!r}, which is not allowed here.", field=field)
    details = {
        "document": record["name"],
        "state": {field: record.get(field) for field in sorted({*allowed, *forbidden})},
        "evidence": _rule_evidence(context, "Allowed states for this operation."),
    }
    if explanation and not findings.clean:
        findings.fail(explanation)
    return findings.result(context, f"{record['name']} is in an allowed state.", details=details)


def workflow_action_allowed(context: EvaluationContext) -> dict[str, Any]:
    """The requested workflow action exists from the current state and the user holds its role."""
    transitions = list(context.required_param("transitions"))
    state_field = context.param("state_field", "workflow_state")
    record, stop = load_target(context, [state_field])
    if stop:
        return stop
    action = context.execution_options.get("workflow_action")
    state = record.get(state_field)
    from_here = [row for row in transitions if row.get("from") == state]
    details = {
        "document": record["name"],
        "current_state": state,
        "evidence": _rule_evidence(
            context,
            "Transitions and roles from the active Workflow. submit_document skips the workflow and "
            "its approval role, so a workflow document moves only through run_workflow.",
        ),
    }
    if context.execution_options.get("submit") and not action:
        return context.failed(
            "This document has an approval workflow. Use run_workflow with a workflow action; "
            "submit_document would skip the approval role.",
            details,
        )
    if is_blank(action) and context.param("optional", False):
        return context.passed("No workflow action requested: a field edit.", details)
    if is_blank(action):
        return context.needs_input(
            f"Name the workflow action. From {state!r} the workflow offers: "
            f"{', '.join(sorted({row['action'] for row in from_here})) or 'nothing'}.",
            ["execution_options.workflow_action"],
            details,
        )
    match = [row for row in from_here if row.get("action") == action]
    if not match:
        sources = sorted({row["from"] for row in transitions if row.get("action") == action})
        if sources:
            text = (f"{record['name']} is in state {state!r}. {action!r} is only possible from "
                    f"{', '.join(repr(item) for item in sources)}.")
        else:
            text = f"{action!r} is not an action this rule set allows."
        offered = sorted({row["action"] for row in from_here})
        if offered:
            text += f" From {state!r} this operation allows: {', '.join(offered)}."
        return context.failed(text, details)
    roles = context.data.user_roles()
    allowed_roles = sorted({role for row in match for role in row.get("roles", [])})
    details.update({"action": action, "next_state": match[0].get("to"), "allowed_roles": allowed_roles})
    if "All" not in allowed_roles and not roles & set(allowed_roles):
        return context.failed(
            f"Your roles do not allow {action!r}. It needs one of: {', '.join(allowed_roles)}.",
            details,
        )
    return context.passed(f"{action!r} is allowed from {state!r} for you.", details)


def role_required(context: EvaluationContext) -> dict[str, Any]:
    """The logged-in user holds at least one of the listed roles."""
    required = list(context.required_param("roles"))
    roles = context.data.user_roles()
    details = {"required_roles": required, "evidence": _rule_evidence(context, "Role check as the session user.")}
    if not roles & set(required):
        return context.failed(
            f"This needs one of these roles: {', '.join(required)}. You hold none of them.", details
        )
    return context.passed("You hold a role that allows this.", details)


# ---------------------------------------------------------- explicit instruction


def explicit_instruction(context: EvaluationContext) -> dict[str, Any]:
    """The user must explicitly ask for (or approve) this operation. Never assumed."""
    key = context.required_param("confirmation_key")
    template = context.required_param("message")
    name = target_name(context) or context.payload.get(context.param("label_field", "name")) or "this document"
    message = str(template).format(name=name, doctype=context.target_doctype)
    details = {
        "document": name,
        "evidence": _rule_evidence(context, "The assistant never performs this on its own initiative."),
    }
    for flag in context.param("forbidden_truthy_options", []):
        if context.execution_options.get(flag):
            return context.failed(f"The execution option '{flag}' must not be used here.", details)
    if context.is_confirmed(key):
        return context.passed(f"The user explicitly asked for this: {message}", details)
    return context.needs_confirmation(message, [key], details)


def notice(context: EvaluationContext) -> dict[str, Any]:
    """Always a warning the user must be told (an effect the rules cannot prevent or verify)."""
    message = str(context.required_param("message")).format(
        name=target_name(context) or "the document", doctype=context.target_doctype
    )
    return context.warning(message, {"evidence": _rule_evidence(context, "Information for the user.")})


# ------------------------------------------------------------ linked documents


def no_live_documents(context: EvaluationContext) -> dict[str, Any]:
    """No live document links to the target. Each link is a header field or a child-row field."""
    links = list(context.required_param("links"))
    mode = context.param("mode", "fail")
    name = target_name(context)
    if name is None:
        return context.needs_input(f"The {context.target_doctype} name is required.", ["name"])
    findings = Findings()
    found: dict[str, list[str]] = {}
    for link in links:
        doctype, field = link["doctype"], link["field"]
        live = list(link.get("live_docstatuses", [0, 1]))
        extra = [tuple(item) for item in link.get("filters", [])]
        filters = [("docstatus", "in", live), *extra]
        if link.get("child_doctype"):
            rows = context.data.fetch_parents_by_child(
                doctype, link["child_doctype"], field, name, ["docstatus"], filters
            )
        else:
            rows = context.data.fetch_records(
                doctype, ["name", "docstatus"], [(field, "=", name), *filters], page_length=100
            )
        names = sorted({row["name"] for row in rows if row["name"] != name})
        if names:
            label = link.get("label", doctype)
            found[label] = names
            text = f"Live {label}: {', '.join(names[:10])}{' ...' if len(names) > 10 else ''}."
            hint = link.get("hint")
            if hint:
                text += f" {hint}"
            if mode == "confirm":
                findings.confirm(context.param("confirmation_key", "linked_documents_acknowledged"), text)
            elif mode == "warn":
                findings.warn(text)
            else:
                findings.fail(text)
    return findings.result(
        context,
        f"No live document depends on {name}.",
        details={
            "document": name,
            "linked": found,
            "evidence": _rule_evidence(context, "Counts only documents this user may read."),
        },
    )


def no_duplicate_record(context: EvaluationContext) -> dict[str, Any]:
    """No other live record of the DocType has the same values in the matching fields."""
    doctype = context.param("doctype", None) or context.target_doctype
    match_fields = list(context.required_param("match_fields"))
    static = [tuple(item) for item in context.param("static_filters", [])]
    live = context.param("live_docstatuses", None)
    mode = context.param("mode", "fail")
    values = {field: context.payload.get(field) for field in match_fields}
    if any(is_blank(value) for value in values.values()):
        return context.passed(
            "Not applicable: a matching field is empty.", {"applicable": False, "match_fields": match_fields}
        )
    filters = [(field, "=", value) for field, value in values.items()] + static
    if live is not None:
        filters.append(("docstatus", "in", list(live)))
    own = target_name(context)
    if own and context.operation != "Create":
        filters.append(("name", "!=", own))
    rows = context.data.fetch_records(doctype, ["name"], filters, page_length=20, require_complete=False)
    details = {
        "match": values,
        "existing": [row["name"] for row in rows],
        "evidence": _rule_evidence(context, "Counts only records this user may read."),
    }
    if not rows:
        return context.passed(f"No other {doctype} has the same {', '.join(match_fields)}.", details)
    message = str(context.param("message", "{doctype} {existing} already has the same {fields}.")).format(
        doctype=doctype, existing=", ".join(row["name"] for row in rows), fields=", ".join(match_fields)
    )
    if mode == "confirm":
        return context.needs_confirmation(message, [context.param("confirmation_key", "duplicate_acknowledged")], details)
    if mode == "warn":
        return context.warning(message, details)
    return context.failed(message, details)


# --------------------------------------------------------------- payload checks


def forbidden_payload_fields(context: EvaluationContext) -> dict[str, Any]:
    """Reject server-owned fields and bypass options (the shared check, neutral evidence)."""
    result = sales_shared.forbidden_payload_fields(context)
    result["details"]["evidence"] = _rule_evidence(
        context,
        "These fields are written by the server, the workflow or a hook. Sending them skips a "
        "check or is overwritten.",
    )
    return result


def required_fields(context: EvaluationContext) -> dict[str, Any]:
    """Payload fields that must be present. ``mode``: input (ask), confirm (proceed on approval), warn."""
    fields = list(context.required_param("fields"))
    mode = context.param("mode", "input")
    hint = context.param("hint", "")
    missing = [field for field in fields if is_blank(context.payload.get(field))]
    details = {"missing": missing, "evidence": _rule_evidence(context, "Values must come from the user.")}
    if not missing:
        return context.passed(f"{', '.join(fields)} present.", details)
    text = f"Missing: {', '.join(missing)}.{(' ' + hint) if hint else ''}"
    if mode == "confirm":
        return context.needs_confirmation(text, [context.param("confirmation_key", "missing_fields_acknowledged")], details)
    if mode == "warn":
        return context.warning(text, details)
    return context.needs_input(text, missing, details)


def number_range(context: EvaluationContext) -> dict[str, Any]:
    """Numeric payload fields within bounds. ``checks``: {field, table?, min?, max?, min_exclusive?}."""
    checks = list(context.required_param("checks"))
    findings = Findings()
    for check in checks:
        field, table = check["field"], check.get("table")
        rows = context.payload.get(table) if table else [context.payload]
        for index, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, Mapping) or field not in row:
                if check.get("required") and not table:
                    findings.need(field, f"{field} is required.")
                continue
            where = f"{table}[{index}].{field}" if table else field
            number = to_decimal(row.get(field))
            if number is None:
                findings.fail(f"{where} is not a number.")
                continue
            low, high = check.get("min"), check.get("max")
            if low is not None:
                low = Decimal(str(low))
                if number < low or (check.get("min_exclusive") and number == low):
                    findings.fail(f"{where} is {number}; it must be {'above' if check.get('min_exclusive') else 'at least'} {low}.")
            if high is not None and number > Decimal(str(high)):
                findings.fail(f"{where} is {number}; it must be at most {high}.")
    return findings.result(context, "Numbers are within their limits.", details={"evidence": _rule_evidence(context, "Value limits.")})


def date_order(context: EvaluationContext) -> dict[str, Any]:
    """Date pairs are in order (``pairs``: [[earlier, later], ...]); a missing date is skipped."""
    pairs = list(context.required_param("pairs"))
    allow_equal = bool(context.param("allow_equal", True))
    findings = Findings()
    for earlier, later in pairs:
        first, second = parse_iso_date(context.payload.get(earlier)), parse_iso_date(context.payload.get(later))
        if first is None or second is None:
            continue
        if first > second or (first == second and not allow_equal):
            findings.fail(f"{earlier} ({first}) must be before {later} ({second}).")
    return findings.result(context, "Dates are in order.", details={"evidence": _rule_evidence(context, "Date order.")})


def link_valid(context: EvaluationContext) -> dict[str, Any]:
    """Payload links name existing records that meet conditions.

    ``links``: {field, doctype, table?, required?, conditions?: {field: allowed}, label?}.
    Only an exact record name resolves; a near match is never picked.
    """
    links = list(context.required_param("links"))
    findings = Findings()
    for link in links:
        field, doctype, table = link["field"], link["doctype"], link.get("table")
        conditions: dict[str, Any] = dict(link.get("conditions", {}))
        rows = context.payload.get(table) if table else [context.payload]
        rows = rows if isinstance(rows, list) else []
        wanted: dict[str, list[str]] = {}
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                continue
            where = f"{table}[{index}].{field}" if table else field
            value = row.get(field)
            if is_blank(value):
                if link.get("required"):
                    findings.need(where, f"{where} ({doctype}) is required.")
                continue
            wanted.setdefault(str(value), []).append(where)
        if not wanted:
            continue
        records = context.data.fetch_by_names(doctype, sorted(wanted), ["name", *conditions])
        by_name = {record["name"]: record for record in records}
        for value, places in wanted.items():
            record = by_name.get(value)
            for where in places:
                if record is None:
                    findings.fail(f"{where}: {doctype} {value!r} does not exist or cannot be read. Use the exact ID.")
                    continue
                for cond_field, allowed in conditions.items():
                    if not _matches(record.get(cond_field), allowed):
                        findings.fail(
                            f"{where}: {doctype} {value} has {cond_field} {record.get(cond_field)!r}, "
                            f"expected {allowed!r}."
                        )
    return findings.result(context, "Every link names a usable record.", details={"evidence": _rule_evidence(context, "Exact record names only.")})


def field_values(context: EvaluationContext) -> dict[str, Any]:
    """Payload fields hold allowed values. ``fields``: {field: allowed list}; ``required`` lists must-haves."""
    fields: dict[str, Any] = dict(context.required_param("fields"))
    required = set(context.param("required", []))
    findings = Findings()
    for field, allowed in fields.items():
        value = context.payload.get(field)
        if is_blank(value):
            if field in required:
                findings.need(field, f"{field} is required; allowed: {', '.join(map(str, allowed))}.")
            continue
        if not _matches(value, list(allowed)):
            findings.fail(f"{field} is {value!r}; allowed: {', '.join(map(str, allowed))}.", field=field)
    return findings.result(context, "Field values are allowed.", details={"evidence": _rule_evidence(context, "Allowed values.")})


def flag_requires_confirmation(context: EvaluationContext) -> dict[str, Any]:
    """A payload flag or value that has side effects needs the user's explicit approval."""
    conditions = dict(context.required_param("when"))
    key = context.required_param("confirmation_key")
    message = str(context.required_param("message")).format(name=target_name(context) or "the document")
    details = {"evidence": _rule_evidence(context, "Side effect the user must approve.")}
    if not _condition_holds(context.payload, conditions):
        return context.passed("Not applicable: the flag is not set.", {**details, "applicable": False})
    if context.is_confirmed(key):
        return context.passed(f"Approved by the user: {message}", details)
    return context.needs_confirmation(message, [key], details)


# ----------------------------------------------------------------- read-backs


def readback(context: EvaluationContext) -> dict[str, Any]:
    """After the write: read the document back and compare it with what was sent and expected.

    ``expected``: {field: value or allowed list}. ``compare_payload``: compare every scalar
    payload field except ``ignore_fields``. ``tables``: child tables whose row count must
    equal what was sent.
    """
    expected: dict[str, Any] = dict(context.param("expected", {}))
    by_action = dict(context.param("expected_after_action", {}))
    action = context.execution_options.get("workflow_action")
    if action in by_action:
        expected.update(by_action[action])
    compare = bool(context.param("compare_payload", True))
    ignore = set(context.param("ignore_fields", [])) | {"name", "doctype"}
    tables = list(context.param("tables", []))
    scalar = [
        key for key, value in context.payload.items()
        if compare and key not in ignore and not isinstance(value, (list, dict)) and not key.startswith("_")
    ]
    available = context.data.available_fields(context.target_doctype)
    queryable = context.data.queryable_fields(context.target_doctype)
    scalar = [field for field in scalar if field in available and field in queryable]
    record, stop = load_target(context, sorted({*expected, *scalar}), prefer_result=True)
    details: dict[str, Any] = {"evidence": _rule_evidence(context, "Read back as the session user.")}
    if stop:
        if stop["status"] == "FAIL":
            details["verification"] = "NOT_VERIFIED"
            message = (
                f"{target_name(context, prefer_result=True)} could not be read back by you. Do not repeat "
                "the operation. Report it as unverified."
            )
            if context.is_confirmed(_READBACK_KEY):
                return context.warning(message + " Acknowledged by the user.", details)
            return context.needs_confirmation(message, [_READBACK_KEY], details)
        return stop
    findings = Findings()
    for field, value in expected.items():
        if not _matches(record.get(field), value):
            findings.fail(f"{field} is {record.get(field)!r}, expected {value!r}.", field=field)
    for field in scalar:
        sent = context.payload[field]
        if not _matches(record.get(field), sent):
            findings.fail(f"{field} is {record.get(field)!r} but {sent!r} was sent.", field=field)
    for table in tables:
        sent_rows = context.payload.get(table)
        if not isinstance(sent_rows, list):
            continue
        child_doctype = context.data.child_doctype(context.target_doctype, table)
        stored = context.data.fetch_child_records(
            child_doctype, context.target_doctype, [record["name"]], ["parent", "parentfield"]
        )
        count = sum(1 for row in stored if row.get("parentfield") == table)
        if count != len(sent_rows):
            findings.fail(f"{table}: {count} row(s) stored, {len(sent_rows)} sent.", table=table)
    details.update({"document": record["name"], "verification": "READ_BACK_COMPARED"})
    return findings.result(context, f"{record['name']} was read back and matches.", details=details)


def ledger_posted(context: EvaluationContext) -> dict[str, Any]:
    """After submit or cancel: stock or GL entries of the voucher exist, balance, or are reversed.

    ``ledger``: ``stock`` (Stock Ledger Entry) or ``gl`` (GL Entry). ``expect``: ``posted``
    or ``reversed``.
    """
    ledger = context.required_param("ledger")
    expect = context.param("expect", "posted")
    name = target_name(context, prefer_result=True)
    if name is None:
        return context.needs_input("The document name is required.", ["name"])
    doctype = {"stock": "Stock Ledger Entry", "gl": "GL Entry"}[ledger]
    fields = ["name", "is_cancelled"] + (["debit", "credit"] if ledger == "gl" else ["actual_qty"])
    rows = context.data.fetch_records(
        doctype, fields,
        [("voucher_type", "=", context.target_doctype), ("voucher_no", "=", name)],
        page_length=500,
    )
    active = [row for row in rows if not to_decimal(row.get("is_cancelled"))]
    details = {
        "document": name, "entries": len(rows), "active_entries": len(active),
        "evidence": _rule_evidence(context, f"{doctype} rows of the voucher, read as the session user."),
    }
    findings = Findings()
    if expect == "reversed":
        if active:
            findings.fail(f"{len(active)} {doctype} row(s) of {name} are still active after the cancel.")
        elif not rows and context.param("require_entries", True):
            findings.warn(f"No {doctype} rows were found for {name}; nothing to verify.")
        return findings.result(context, f"The {doctype} rows of {name} are reversed.", details=details)
    if not active:
        findings.fail(f"No active {doctype} rows exist for {name}.")
    elif ledger == "gl":
        debit = sum((to_decimal(row.get("debit")) or Decimal(0)) for row in active)
        credit = sum((to_decimal(row.get("credit")) or Decimal(0)) for row in active)
        details.update({"debit": str(debit), "credit": str(credit)})
        if abs(debit - credit) > Decimal("0.01"):
            findings.fail(f"GL rows of {name} do not balance: debit {debit}, credit {credit}.")
    return findings.result(context, f"{doctype} rows of {name} are posted.", details=details)


EVALUATORS: dict[str, Any] = {
    "generic.document_state": document_state,
    "generic.workflow_action_allowed": workflow_action_allowed,
    "generic.role_required": role_required,
    "generic.explicit_instruction": explicit_instruction,
    "generic.notice": notice,
    "generic.no_live_documents": no_live_documents,
    "generic.no_duplicate_record": no_duplicate_record,
    "generic.forbidden_payload_fields": forbidden_payload_fields,
    "generic.required_fields": required_fields,
    "generic.number_range": number_range,
    "generic.date_order": date_order,
    "generic.link_valid": link_valid,
    "generic.field_values": field_values,
    "generic.flag_requires_confirmation": flag_requires_confirmation,
    "generic.readback": readback,
    "generic.ledger_posted": ledger_posted,
}


def register_all(registry: EvaluatorRegistry) -> None:
    """Register every generic evaluator explicitly, with the applicability parameters."""
    for key, evaluator in EVALUATORS.items():
        registry.register(key, applicable(evaluator), description=(evaluator.__doc__ or "").strip())
