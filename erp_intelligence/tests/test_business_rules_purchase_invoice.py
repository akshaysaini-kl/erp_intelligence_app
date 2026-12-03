"""Unit tests for the Purchase Invoice evaluators and rule sets.

Evaluators read ERP data only through ``context.data``, so a fake data access is enough
and no site is needed.
"""

import unittest
from typing import Any

from erp_intelligence.services.business_rules import constants as c
from erp_intelligence.services.business_rules.context import EvaluationContext, RuleDefinition
from erp_intelligence.services.business_rules.evaluators import generic, purchase_invoice, purchase_order
from erp_intelligence.services.business_rules.parameters import resolve_parameters
from erp_intelligence.services.business_rules.pilots import brand_create, purchase_order_create, sales_fulfilment
from erp_intelligence.services.business_rules.pilots import common as pilot_common
from erp_intelligence.services.business_rules.pilots import purchase_invoice as pilot
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry
from erp_intelligence.services.business_rules.results import validate_result


def _registry() -> EvaluatorRegistry:
    registry = EvaluatorRegistry()
    generic.register_all(registry)
    purchase_order.register_all(registry)
    purchase_invoice.register_all(registry)
    return registry


REGISTRY = _registry()
SETS = {definition["name"]: definition for definition in pilot.RULE_SETS}


def _apply(rows: list[dict[str, Any]], filters) -> list[dict[str, Any]]:
    for field, operator, value in filters:
        if operator == "=":
            rows = [row for row in rows if row.get(field) == value]
        elif operator == "!=":
            rows = [row for row in rows if row.get(field) != value]
        elif operator == "in":
            rows = [row for row in rows if row.get(field) in value]
    return rows


class FakeData:
    def __init__(self, records=None, child=None):
        self.records: dict[str, list[dict[str, Any]]] = records or {}
        self.child: dict[str, list[dict[str, Any]]] = child or {}
        self.can_submit = True
        self.permission_calls: list[tuple] = []

    def fetch_records(self, doctype, fields, filters=(), *, sort=(), page_length=None, require_complete=True):
        rows = _apply(list(self.records.get(doctype, [])), filters)
        return [{field: row.get(field) for field in fields} for row in rows]

    def fetch_by_names(self, doctype, names, fields, filters=()):
        return self.fetch_records(doctype, fields, [("name", "in", list(names)), *filters])

    def fetch_child_records(self, child_doctype, parent_doctype, parent_names, fields, filters=()):
        rows = [row for row in self.child.get(child_doctype, []) if row.get("parent") in parent_names]
        return [{field: row.get(field) for field in fields} for row in _apply(rows, filters)]

    def has_permission(self, doctype, ptype, values=None):
        self.permission_calls.append((doctype, ptype, dict(values or {})))
        return self.can_submit

    def available_fields(self, doctype):
        return {"name", "docstatus", "supplier", "company", "bill_no", "bill_date", "is_return"}

    def queryable_fields(self, doctype):
        return self.available_fields(doctype)

    def child_doctype(self, parent, table):
        return {"items": "Purchase Invoice Item", "taxes": "Purchase Taxes and Charges"}[table]

    def user_roles(self):
        return {"Accounts User"}


def _assignment(code: str):
    for definition in pilot.RULE_SETS:
        for item, override in definition["rules"]:
            if item["rule_code"] == code:
                return item, override or {}
    raise KeyError(code)


def _run(code, payload, data, *, confirmations=(), options=None, execution_result=None, operation="Create"):
    item, override = _assignment(code)
    definition = RuleDefinition(
        rule_code=code, rule_name=item["rule_name"], description=item["description"],
        rule_category=item["rule_category"], evaluator_key=item["evaluator_key"],
        execution_stage=item["execution_stage"], severity=item["default_severity"],
        is_blocking=bool(item["is_blocking"]),
        parameters=resolve_parameters(item["default_parameters"], override, code), sequence=10,
    )
    context = EvaluationContext(
        rule=definition, target_doctype="Purchase Invoice", operation=operation,
        stage=item["execution_stage"], payload=payload, data=data,
        confirmations=frozenset(confirmations), execution_options=options or {},
        execution_result=execution_result or {}, today="2026-06-01",
    )
    raw = REGISTRY.get(item["evaluator_key"])(context)
    return validate_result(raw, rule_code=code, severity=definition.severity, is_blocking=definition.is_blocking)


# ----------------------------------------------------------------- fixtures
def _po(**extra):
    return {
        "name": "PO-1", "docstatus": 1, "workflow_state": "Approved", "status": "To Receive and Bill",
        "supplier": "SUP", "company": "CO", "custom_type": "B2B", "custom_is_brand_fulfilled": 0,
        "apply_tds": 0, "tax_withholding_category": None, **extra,
    }


def _line(name="L1", **extra):
    return {
        "parent": "PO-1", "name": name, "idx": 1, "item_code": "ITEM-A", "qty": 10, "rate": 100,
        "amount": 1000, "base_amount": 1000, "billed_amt": 0, "received_qty": 10, **extra,
    }


def _data(po=None, lines=None, items=None, **records):
    return FakeData(
        records={
            "Purchase Order": [po or _po()],
            "Item": items or [{"name": "ITEM-A", "is_stock_item": 1, "gst_hsn_code": "3304"}],
            "Supplier": [{"name": "SUP", "disabled": 0, "is_internal_supplier": 0, "gst_category": "Registered Regular", "gstin": "07ABC"}],
            **records,
        },
        child={"Purchase Order Item": lines if lines is not None else [_line()]},
    )


def _payload(**extra):
    row = {"item_code": "ITEM-A", "qty": 10, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}
    rows = extra.pop("items", [row])
    return {"supplier": "SUP", "company": "CO", "bill_no": "INV-9", "bill_date": "2026-05-30", "items": rows, **extra}


def _return_payload(**extra):
    row = {"item_code": "ITEM-A", "qty": -2, "rate": 100, "po_detail": "L1", "purchase_invoice_item": "PII-1"}
    extra.setdefault("return_against", "PI-1")
    return _payload(is_return=1, items=extra.pop("items", [row]), **extra)


def _return_data(source=None, invoices=None, child_rows=None):
    data = _data()
    data.records["Purchase Invoice"] = invoices or [
        {"name": "PI-1", "docstatus": 1, "is_return": 0, "supplier": "SUP", "company": "CO", "return_against": None}
    ]
    data.child["Purchase Invoice Item"] = child_rows or [
        source or {"parent": "PI-1", "name": "PII-1", "item_code": "ITEM-A", "qty": 5, "po_detail": "L1", "purchase_invoice_item": None}
    ]
    return data


# =========================================================================
class TestDefinitions(unittest.TestCase):
    def test_every_evaluator_key_is_registered(self):
        for item in pilot_common.all_rules(pilot.RULE_SETS):
            self.assertIn(item["evaluator_key"], REGISTRY, item["rule_code"])

    def test_every_new_evaluator_is_used(self):
        used = {item["evaluator_key"] for item in pilot_common.all_rules(pilot.RULE_SETS)}
        self.assertEqual(set(purchase_invoice.EVALUATORS) - used, set())

    def test_overrides_only_use_declared_parameters(self):
        for definition in pilot.RULE_SETS:
            for item, override in definition["rules"]:
                resolve_parameters(item["default_parameters"], override or {}, item["rule_code"])

    def test_every_set_has_all_three_stages(self):
        for definition in pilot.RULE_SETS:
            stages = {item["execution_stage"] for item, _ in definition["rules"]}
            self.assertEqual(stages, {c.PRE_EXECUTION, c.PRE_COMMIT, c.POST_EXECUTION}, definition["name"])

    def test_codes_are_prefixed_and_unique_across_pilots(self):
        codes = [item["rule_code"] for item in pilot_common.all_rules(pilot.RULE_SETS)]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertTrue(all(code.startswith("PI_") and code.isupper() for code in codes))
        others = {item["rule_code"] for item in purchase_order_create.RULES}
        others |= {item["rule_code"] for item in sales_fulfilment.all_rules()}
        others |= {item["rule_code"] for item in brand_create.RULES}
        self.assertEqual(set(codes) & others, set())

    def test_site_values_are_not_in_rule_defaults(self):
        for item in pilot_common.all_rules(pilot.RULE_SETS):
            text = str(item["default_parameters"])
            self.assertNotIn("DPL", text, item["rule_code"])
            self.assertNotIn("DN-B2C-", text, item["rule_code"])

    def test_tax_override_matches_purchase_order_pilot(self):
        po_override = purchase_order_create._SITE_OVERRIDES["PO_TAX_TREATMENT_RESOLVED"]
        _item, override = _assignment("PI_TAX_TREATMENT")
        self.assertEqual(override, po_override)

    def test_seed_function_exists(self):
        self.assertTrue(callable(pilot.seed_purchase_invoice_rule_sets))


# =========================================================================
class TestCreateGenericRules(unittest.TestCase):
    def test_supplier_resolves(self):
        self.assertEqual(_run("PI_SUPPLIER_RESOLVES_ONE", _payload(), _data())["status"], c.PASS)
        self.assertEqual(_run("PI_SUPPLIER_ENABLED", _payload(), _data())["status"], c.PASS)

    def test_internal_supplier_fails(self):
        data = _data()
        data.records["Supplier"][0]["is_internal_supplier"] = 1
        self.assertEqual(_run("PI_SUPPLIER_NOT_INTERNAL", _payload(), data)["status"], c.FAIL)
        self.assertEqual(_run("PI_SUPPLIER_NOT_INTERNAL", _payload(), _data())["status"], c.PASS)

    def test_channel(self):
        self.assertEqual(_run("PI_CHANNEL_ALLOWED", _payload(custom_type="B2C"), _data())["status"], c.FAIL)
        self.assertEqual(_run("PI_CHANNEL_ALLOWED", _payload(custom_type="B2B"), _data())["status"], c.PASS)
        self.assertEqual(_run("PI_CHANNEL_ALLOWED", _payload(), _data())["status"], c.PASS)

    def test_bill_reference_needs_input(self):
        result = _run("PI_BILL_REFERENCE_PRESENT", _payload(bill_no="", bill_date=None), _data())
        self.assertEqual(result["status"], c.NEEDS_INPUT)
        self.assertEqual(result["required_inputs"], ["bill_no", "bill_date"])

    def test_bill_date_after_posting_fails(self):
        result = _run("PI_BILL_DATE_ORDER", _payload(bill_date="2026-06-02", posting_date="2026-06-01"), _data())
        self.assertEqual(result["status"], c.FAIL)

    def test_duplicate_bill_no(self):
        data = _data()
        data.records["Purchase Invoice"] = [{"name": "PI-OLD", "supplier": "SUP", "bill_no": "INV-9", "docstatus": 1}]
        result = _run("PI_DUPLICATE_BILL_NO", _payload(), data)
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(result["details"]["evidence"]["tag"], "U")
        data.records["Purchase Invoice"][0]["docstatus"] = 2
        self.assertEqual(_run("PI_DUPLICATE_BILL_NO", _payload(), data)["status"], c.PASS)

    def test_forbidden_fields(self):
        self.assertEqual(_run("PI_FORBIDDEN_PAYLOAD_FIELDS", _payload(), _data())["status"], c.PASS)
        for bad in ({"update_stock": 1}, {"outstanding_amount": 5}, {"grand_total": 1}, {"is_paid": 1}, {"base_total": 1}):
            self.assertEqual(_run("PI_FORBIDDEN_PAYLOAD_FIELDS", _payload(**bad), _data())["status"], c.FAIL, bad)
        self.assertEqual(_run("PI_FORBIDDEN_PAYLOAD_FIELDS", _payload(update_stock=0), _data())["status"], c.PASS)
        self.assertEqual(
            _run("PI_FORBIDDEN_PAYLOAD_FIELDS", _payload(), _data(), options={"submit": True})["status"], c.FAIL
        )

    def test_gst_notice_warns(self):
        result = _run("PI_GST_COMPLIANCE_NOT_VERIFIED", _payload(), _data())
        self.assertEqual(result["status"], c.WARNING)
        self.assertFalse(result["is_blocking"])

    def test_tax_treatment_reuses_po_evaluator(self):
        data = _data()
        data.records["Supplier"][0]["gstin"] = "07ABC"
        data.records["Purchase Taxes and Charges Template"] = [{"name": "Input GST In-state - DPL", "disabled": 0}]
        data.child["Purchase Taxes and Charges"] = [
            {"parent": "Input GST In-state - DPL", "account_head": "CGST", "rate": 9, "charge_type": "On Net Total",
             "category": "Total", "add_deduct_tax": "Add", "description": "CGST"},
        ]
        tax = {"account_head": "CGST", "rate": 9, "charge_type": "On Net Total", "category": "Total",
               "add_deduct_tax": "Add", "description": "CGST", "included_in_print_rate": 0}
        payload = _payload(place_of_supply="07-Delhi", taxes_and_charges="Input GST In-state - DPL", taxes=[tax])
        self.assertEqual(_run("PI_TAX_TREATMENT", payload, data)["status"], c.PASS)
        payload["taxes_and_charges"] = "Input GST Out-state - DPL"
        self.assertEqual(_run("PI_TAX_TREATMENT", payload, data)["status"], c.FAIL)

    def test_readback(self):
        data = _data()
        data.records["Purchase Invoice"] = [{"name": "PI-NEW", "docstatus": 0, "supplier": "SUP", "company": "CO",
                                             "bill_no": "INV-9", "bill_date": "2026-05-30"}]
        data.child["Purchase Invoice Item"] = [{"parent": "PI-NEW", "parentfield": "items"}]
        result = _run("PI_POST_CREATION_READBACK", _payload(), data, execution_result={"name": "PI-NEW"})
        self.assertEqual(result["status"], c.PASS, result)
        data.child["Purchase Invoice Item"] = []
        self.assertEqual(_run("PI_POST_CREATION_READBACK", _payload(), data, execution_result={"name": "PI-NEW"})["status"], c.FAIL)


# =========================================================================
class TestDebitNoteNotManual(unittest.TestCase):
    def test_normal_invoice_passes(self):
        self.assertEqual(_run("PI_DEBIT_NOTE_NOT_MANUAL", _payload(), _data())["status"], c.PASS)
        self.assertEqual(_run("PI_DEBIT_NOTE_NOT_MANUAL", _return_payload(custom_type="B2B"), _data())["status"], c.PASS)

    def test_b2c_return_fails(self):
        self.assertEqual(_run("PI_DEBIT_NOTE_NOT_MANUAL", _return_payload(custom_type="B2C"), _data())["status"], c.FAIL)

    def test_job_prefix_fails(self):
        for bill in ("DN-B2C-PO-1-2026", "DN-WH-PO-1-2026"):
            self.assertEqual(_run("PI_DEBIT_NOTE_NOT_MANUAL", _payload(bill_no=bill), _data())["status"], c.FAIL)


class TestSourcePo(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(), _data())["status"], c.PASS)

    def test_return_not_applicable(self):
        result = _run("PI_SOURCE_PO_VALID", _return_payload(), _data())
        self.assertEqual(result["details"]["applicable"], False)

    def test_missing_links_fail(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "rate": 100, "purchase_order": "PO-1"}])
        self.assertEqual(_run("PI_SOURCE_PO_VALID", payload, _data())["status"], c.FAIL)
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "rate": 100}])
        self.assertEqual(_run("PI_SOURCE_PO_VALID", payload, _data())["status"], c.FAIL)

    def test_two_orders_fail(self):
        rows = [{"item_code": "ITEM-A", "qty": 1, "rate": 100, "purchase_order": po, "po_detail": "L1"} for po in ("PO-1", "PO-2")]
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(items=rows), _data())["status"], c.FAIL)

    def test_states_fail(self):
        for extra in ({"docstatus": 0, "workflow_state": "Draft", "status": "Draft"}, {"status": "Closed"},
                      {"status": "On Hold"}, {"workflow_state": "Pending Approval"}, {"custom_type": "B2C"},
                      {"docstatus": 2, "status": "Cancelled", "workflow_state": "Cancelled"}):
            self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(), _data(po=_po(**extra)))["status"], c.FAIL, extra)

    def test_status_to_bill_passes(self):
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(), _data(po=_po(status="To Bill")))["status"], c.PASS)

    def test_supplier_company_match(self):
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(supplier="OTHER"), _data())["status"], c.FAIL)
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(company="X"), _data())["status"], c.FAIL)
        payload = _payload()
        del payload["company"]
        result = _run("PI_SOURCE_PO_VALID", payload, _data())
        self.assertEqual(result["status"], c.NEEDS_INPUT)
        self.assertEqual(result["required_inputs"], ["company"])

    def test_unknown_po_fails(self):
        data = _data()
        data.records["Purchase Order"] = []
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(), data)["status"], c.FAIL)

    def test_no_items_needs_input(self):
        self.assertEqual(_run("PI_SOURCE_PO_VALID", _payload(items=[]), _data())["status"], c.NEEDS_INPUT)


class TestRowLinkage(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(_run("PI_ROW_LINKAGE", _payload(), _data())["status"], c.PASS)

    def test_foreign_line_fails(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "rate": 100, "purchase_order": "PO-1", "po_detail": "NOPE"}])
        self.assertEqual(_run("PI_ROW_LINKAGE", payload, _data())["status"], c.FAIL)

    def test_line_of_other_po_fails(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "rate": 100, "purchase_order": "PO-2", "po_detail": "L1"}])
        self.assertEqual(_run("PI_ROW_LINKAGE", payload, _data())["status"], c.FAIL)

    def test_other_item_fails(self):
        payload = _payload(items=[{"item_code": "ITEM-B", "qty": 1, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_ROW_LINKAGE", payload, _data())["status"], c.FAIL)

    def test_unreadable_po_is_reported_once(self):
        data = _data(lines=[])
        result = _run("PI_ROW_LINKAGE", _payload(), data)
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(len(result["details"]["issues"]["failures"]), 1)

    def test_missing_item_needs_input(self):
        payload = _payload(items=[{"qty": 1, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_ROW_LINKAGE", payload, _data())["status"], c.NEEDS_INPUT)


class TestUnbilledAmount(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(_run("PI_UNBILLED_AMOUNT_AVAILABLE", _payload(), _data())["status"], c.PASS)

    def test_over_billing_fails(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 11, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_UNBILLED_AMOUNT_AVAILABLE", payload, _data())["status"], c.FAIL)

    def test_partly_billed_line(self):
        data = _data(lines=[_line(billed_amt=600)])
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 4, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_UNBILLED_AMOUNT_AVAILABLE", payload, data)["status"], c.PASS)
        payload["items"][0]["qty"] = 5
        self.assertEqual(_run("PI_UNBILLED_AMOUNT_AVAILABLE", payload, data)["status"], c.FAIL)

    def test_split_rows_are_summed(self):
        row = {"item_code": "ITEM-A", "qty": 6, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}
        self.assertEqual(_run("PI_UNBILLED_AMOUNT_AVAILABLE", _payload(items=[row, dict(row)]), _data())["status"], c.FAIL)

    def test_missing_rate_needs_input(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_UNBILLED_AMOUNT_AVAILABLE", payload, _data())["status"], c.NEEDS_INPUT)

    def test_return_not_applicable(self):
        self.assertFalse(_run("PI_UNBILLED_AMOUNT_AVAILABLE", _return_payload(), _data())["details"]["applicable"])


class TestPrices(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(_run("PI_PRICES_MATCH_PO", _payload(), _data())["status"], c.PASS)

    def test_difference_asks_then_warns(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "rate": 90, "purchase_order": "PO-1", "po_detail": "L1"}])
        result = _run("PI_PRICES_MATCH_PO", payload, _data())
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(result["details"]["confirmation_keys"], ["price_differs_from_po_confirmed"])
        confirmed = _run("PI_PRICES_MATCH_PO", payload, _data(), confirmations={"price_differs_from_po_confirmed"})
        self.assertEqual(confirmed["status"], c.WARNING)

    def test_missing_rate_needs_input(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_PRICES_MATCH_PO", payload, _data())["status"], c.NEEDS_INPUT)

    def test_return_not_applicable(self):
        self.assertEqual(_run("PI_PRICES_MATCH_PO", _return_payload(), _data())["status"], c.PASS)


class TestReceivedBeforeBilled(unittest.TestCase):
    def test_received_passes(self):
        self.assertEqual(_run("PI_RECEIVED_BEFORE_BILLED", _payload(), _data())["status"], c.PASS)

    def test_not_received_asks(self):
        data = _data(lines=[_line(received_qty=0)])
        result = _run("PI_RECEIVED_BEFORE_BILLED", _payload(), data)
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        confirmed = _run("PI_RECEIVED_BEFORE_BILLED", _payload(), data, confirmations={"billing_before_receipt_confirmed"})
        self.assertEqual(confirmed["status"], c.WARNING)

    def test_already_billed_counts(self):
        data = _data(lines=[_line(received_qty=10, billed_amt=500)])
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 6, "rate": 100, "purchase_order": "PO-1", "po_detail": "L1"}])
        self.assertEqual(_run("PI_RECEIVED_BEFORE_BILLED", payload, data)["status"], c.NEEDS_CONFIRMATION)

    def test_non_stock_item_passes(self):
        data = _data(lines=[_line(received_qty=0)], items=[{"name": "ITEM-A", "is_stock_item": 0}])
        self.assertEqual(_run("PI_RECEIVED_BEFORE_BILLED", _payload(), data)["status"], c.PASS)


class TestBrandPo(unittest.TestCase):
    def test_normal_passes(self):
        self.assertEqual(_run("PI_BRAND_PO_STOP", _payload(), _data())["status"], c.PASS)

    def test_brand_asks(self):
        data = _data(po=_po(custom_is_brand_fulfilled=1))
        self.assertEqual(_run("PI_BRAND_PO_STOP", _payload(), data)["status"], c.NEEDS_CONFIRMATION)
        confirmed = _run("PI_BRAND_PO_STOP", _payload(), data, confirmations={"brand_fulfilled_po_confirmed"})
        self.assertEqual(confirmed["status"], c.WARNING)


class TestReturns(unittest.TestCase):
    def test_source_not_applicable_for_invoice(self):
        self.assertFalse(_run("PI_RETURN_SOURCE_ELIGIBLE", _payload(), _data())["details"]["applicable"])
        self.assertFalse(_run("PI_RETURN_QUANTITY_VALID", _payload(), _data())["details"]["applicable"])

    def test_source_eligible(self):
        self.assertEqual(_run("PI_RETURN_SOURCE_ELIGIBLE", _return_payload(), _return_data())["status"], c.PASS)

    def test_source_missing(self):
        payload = _return_payload()
        del payload["return_against"]
        self.assertEqual(_run("PI_RETURN_SOURCE_ELIGIBLE", payload, _return_data())["status"], c.NEEDS_INPUT)
        self.assertEqual(_run("PI_RETURN_SOURCE_ELIGIBLE", _return_payload(return_against="NOPE"), _return_data())["status"], c.FAIL)

    def test_source_states_fail(self):
        for extra in ({"docstatus": 0}, {"is_return": 1}, {"supplier": "OTHER"}):
            invoice = {"name": "PI-1", "docstatus": 1, "is_return": 0, "supplier": "SUP", "company": "CO", **extra}
            self.assertEqual(
                _run("PI_RETURN_SOURCE_ELIGIBLE", _return_payload(), _return_data(invoices=[invoice]))["status"], c.FAIL, extra
            )

    def test_quantity_valid(self):
        self.assertEqual(_run("PI_RETURN_QUANTITY_VALID", _return_payload(), _return_data())["status"], c.PASS)

    def test_positive_quantity_fails(self):
        payload = _return_payload(items=[{"item_code": "ITEM-A", "qty": 2, "purchase_invoice_item": "PII-1"}])
        self.assertEqual(_run("PI_RETURN_QUANTITY_VALID", payload, _return_data())["status"], c.FAIL)

    def test_over_return_fails(self):
        payload = _return_payload(items=[{"item_code": "ITEM-A", "qty": -6, "purchase_invoice_item": "PII-1"}])
        self.assertEqual(_run("PI_RETURN_QUANTITY_VALID", payload, _return_data())["status"], c.FAIL)

    def test_earlier_returns_count(self):
        invoices = [
            {"name": "PI-1", "docstatus": 1, "is_return": 0, "supplier": "SUP", "company": "CO"},
            {"name": "PI-R1", "docstatus": 1, "is_return": 1, "return_against": "PI-1"},
        ]
        rows = [
            {"parent": "PI-1", "name": "PII-1", "item_code": "ITEM-A", "qty": 5, "po_detail": "L1"},
            {"parent": "PI-R1", "name": "PII-R1", "item_code": "ITEM-A", "qty": -4, "purchase_invoice_item": "PII-1"},
        ]
        result = _run("PI_RETURN_QUANTITY_VALID", _return_payload(), _return_data(invoices=invoices, child_rows=rows))
        self.assertEqual(result["status"], c.FAIL)

    def test_match_by_po_detail_or_unique_item(self):
        by_po = _return_payload(items=[{"item_code": "ITEM-A", "qty": -1, "po_detail": "L1"}])
        self.assertEqual(_run("PI_RETURN_QUANTITY_VALID", by_po, _return_data())["status"], c.PASS)
        by_item = _return_payload(items=[{"item_code": "ITEM-A", "qty": -1}])
        self.assertEqual(_run("PI_RETURN_QUANTITY_VALID", by_item, _return_data())["status"], c.PASS)
        unknown = _return_payload(items=[{"item_code": "ITEM-Z", "qty": -1}])
        self.assertEqual(_run("PI_RETURN_QUANTITY_VALID", unknown, _return_data())["status"], c.FAIL)


class TestTds(unittest.TestCase):
    def test_no_tds_passes(self):
        self.assertEqual(_run("PI_TDS_RESOLVED", _payload(), _data())["status"], c.PASS)

    def test_po_tds_missing_on_invoice_asks(self):
        data = _data(po=_po(apply_tds=1, tax_withholding_category="194C"))
        result = _run("PI_TDS_RESOLVED", _payload(), data)
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(_run("PI_TDS_RESOLVED", _payload(apply_tds=1, tax_withholding_category="194J"), data)["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(_run("PI_TDS_RESOLVED", _payload(apply_tds=1, tax_withholding_category="194C"), data)["status"], c.PASS)
        self.assertEqual(_run("PI_TDS_RESOLVED", _payload(), data, confirmations={"tds_treatment_confirmed"})["status"], c.WARNING)

    def test_invoice_tds_without_po_tds_asks(self):
        self.assertEqual(_run("PI_TDS_RESOLVED", _payload(apply_tds=1), _data())["status"], c.NEEDS_CONFIRMATION)


class TestHsn(unittest.TestCase):
    def test_no_hsn_or_same_hsn_passes(self):
        self.assertEqual(_run("PI_HSN_MASTER_OVERWRITE", _payload(), _data())["status"], c.PASS)
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "gst_hsn_code": "3304"}])
        self.assertEqual(_run("PI_HSN_MASTER_OVERWRITE", payload, _data())["status"], c.PASS)

    def test_different_hsn_asks(self):
        payload = _payload(items=[{"item_code": "ITEM-A", "qty": 1, "gst_hsn_code": "9999"}])
        result = _run("PI_HSN_MASTER_OVERWRITE", payload, _data())
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertIn("ITEM-A", result["message"])
        self.assertEqual(result["details"]["changes"][0]["invoice_hsn"], "9999")
        confirmed = _run("PI_HSN_MASTER_OVERWRITE", payload, _data(), confirmations={"item_hsn_overwrite_confirmed"})
        self.assertEqual(confirmed["status"], c.WARNING)


# =========================================================================
def _submit_data(invoice=None, rows=None, taxes=None, po_lines=None):
    data = _data(lines=po_lines)
    data.records["Purchase Invoice"] = [invoice or {
        "name": "PI-1", "docstatus": 0, "is_return": 0, "grand_total": 1180, "supplier": "SUP", "company": "CO",
        "bill_no": "INV-9", "custom_type": "B2B",
    }]
    data.child["Purchase Invoice Item"] = rows if rows is not None else [
        {"parent": "PI-1", "idx": 1, "purchase_order": "PO-1", "po_detail": "L1", "amount": 1000}
    ]
    data.child["Purchase Taxes and Charges"] = taxes if taxes is not None else [{"parent": "PI-1", "idx": 1}]
    return data


def _invoice(**extra):
    return {"name": "PI-1", "docstatus": 0, "is_return": 0, "grand_total": 1180, "supplier": "SUP", "company": "CO",
            "bill_no": "INV-9", "custom_type": "B2B", **extra}


class TestSubmit(unittest.TestCase):
    def run_submit(self, code, data, **kwargs):
        return _run(code, {"name": "PI-1"}, data, operation="Submit", options={"submit": True}, **kwargs)

    def test_draft_ready(self):
        self.assertEqual(self.run_submit("PI_SUBMIT_DRAFT_READY", _submit_data())["status"], c.PASS)

    def test_draft_ready_failures(self):
        cases = [
            _submit_data(invoice=_invoice(docstatus=1)),
            _submit_data(rows=[{"parent": "PI-1", "idx": 1, "purchase_order": "PO-1", "po_detail": None}]),
            _submit_data(rows=[]),
            _submit_data(invoice=_invoice(grand_total=0)),
            _submit_data(invoice=_invoice(is_return=1, grand_total=100)),
            _submit_data(taxes=[]),
        ]
        for data in cases:
            self.assertEqual(self.run_submit("PI_SUBMIT_DRAFT_READY", data)["status"], c.FAIL)

    def test_return_draft_ready_without_po_detail(self):
        data = _submit_data(invoice=_invoice(is_return=1, grand_total=-100),
                            rows=[{"parent": "PI-1", "idx": 1, "purchase_order": "PO-1", "po_detail": None}])
        self.assertEqual(self.run_submit("PI_SUBMIT_DRAFT_READY", data)["status"], c.PASS)

    def test_untaxed_supplier_needs_no_tax_rows(self):
        data = _submit_data(taxes=[])
        data.records["Supplier"][0]["gst_category"] = "Overseas"
        self.assertEqual(self.run_submit("PI_SUBMIT_DRAFT_READY", data)["status"], c.PASS)

    def test_missing_name_needs_input(self):
        result = _run("PI_SUBMIT_DRAFT_READY", {}, _submit_data(), operation="Submit")
        self.assertEqual(result["status"], c.NEEDS_INPUT)

    def test_job_debit_note_asks(self):
        self.assertEqual(self.run_submit("PI_SUBMIT_JOB_DEBIT_NOTE_STOP", _submit_data())["status"], c.PASS)
        for extra in ({"bill_no": "DN-WH-PO-1-1"}, {"custom_type": "B2C"}):
            data = _submit_data(invoice=_invoice(is_return=1, grand_total=-5, **extra))
            self.assertEqual(self.run_submit("PI_SUBMIT_JOB_DEBIT_NOTE_STOP", data)["status"], c.NEEDS_CONFIRMATION)
            confirmed = self.run_submit("PI_SUBMIT_JOB_DEBIT_NOTE_STOP", data, confirmations={"job_debit_note_submit_confirmed"})
            self.assertEqual(confirmed["status"], c.WARNING)

    def test_permission(self):
        data = _submit_data()
        self.assertEqual(self.run_submit("PI_SUBMIT_PERMISSION", data)["status"], c.PASS)
        self.assertEqual(data.permission_calls[0][:2], ("Purchase Invoice", "submit"))
        self.assertEqual(data.permission_calls[0][2]["custom_type"], "B2B")
        data.can_submit = False
        self.assertEqual(self.run_submit("PI_SUBMIT_PERMISSION", data)["status"], c.FAIL)

    def test_explicit(self):
        self.assertEqual(self.run_submit("PI_SUBMIT_EXPLICIT", _submit_data())["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(self.run_submit("PI_SUBMIT_EXPLICIT", _submit_data(), confirmations={"submit_requested"})["status"], c.PASS)

    def test_readback_and_ledger(self):
        data = _submit_data(invoice=_invoice(docstatus=1))
        self.assertEqual(self.run_submit("PI_SUBMIT_READBACK", data, execution_result={"name": "PI-1"})["status"], c.PASS)
        data.records["GL Entry"] = [
            {"name": "G1", "voucher_type": "Purchase Invoice", "voucher_no": "PI-1", "is_cancelled": 0, "debit": 1180, "credit": 0},
            {"name": "G2", "voucher_type": "Purchase Invoice", "voucher_no": "PI-1", "is_cancelled": 0, "debit": 0, "credit": 1180},
        ]
        self.assertEqual(self.run_submit("PI_SUBMIT_LEDGER_POSTED", data)["status"], c.PASS)
        self.assertEqual(self.run_submit("PI_SUBMIT_READBACK", _submit_data())["status"], c.FAIL)

    def test_po_billing_updated(self):
        data = _submit_data(invoice=_invoice(docstatus=1), po_lines=[_line(billed_amt=1000)])
        self.assertEqual(self.run_submit("PI_SUBMIT_PO_BILLING_UPDATED", data)["status"], c.PASS)
        data = _submit_data(invoice=_invoice(docstatus=1), po_lines=[_line(billed_amt=0)])
        self.assertEqual(self.run_submit("PI_SUBMIT_PO_BILLING_UPDATED", data)["status"], c.FAIL)
        self.assertEqual(self.run_submit("PI_SUBMIT_PO_BILLING_UPDATED", _submit_data())["status"], c.FAIL)
        data = _submit_data(invoice=_invoice(docstatus=1, is_return=1, grand_total=-5))
        self.assertFalse(self.run_submit("PI_SUBMIT_PO_BILLING_UPDATED", data)["details"]["applicable"])
        data = _submit_data(invoice=_invoice(docstatus=1), rows=[{"parent": "PI-1", "idx": 1, "purchase_order": None, "po_detail": None, "amount": 5}])
        self.assertEqual(self.run_submit("PI_SUBMIT_PO_BILLING_UPDATED", data)["status"], c.FAIL)

    def test_gst_notice(self):
        self.assertEqual(self.run_submit("PI_SUBMIT_GST_NOT_VERIFIED", _submit_data())["status"], c.WARNING)


if __name__ == "__main__":
    unittest.main()
