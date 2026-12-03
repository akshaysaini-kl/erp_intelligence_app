"""Unit tests for the order lifecycle rule sets and the generic evaluators they use."""

import unittest
from typing import Any

from erp_intelligence.services.business_rules import constants as c
from erp_intelligence.services.business_rules.context import EvaluationContext, RuleDefinition
from erp_intelligence.services.business_rules.parameters import resolve_parameters
from erp_intelligence.services.business_rules.pilots import common, order_lifecycle as pilot
from erp_intelligence.services.business_rules.registry import get_default_registry
from erp_intelligence.services.business_rules.results import validate_result


class FakeData:
    def __init__(self, records=None, children=None, roles=()):
        self.records = records or {}
        self.children = children or {}
        self.roles = set(roles)
        self.parents_by_child: dict[tuple, list] = {}

    def _match(self, row, filters):
        for field, op, value in filters:
            have = row.get(field)
            if op == "=" and have != value: return False
            if op == "!=" and have == value: return False
            if op == "in" and have not in value: return False
        return True

    def fetch_records(self, doctype, fields, filters=(), *, sort=(), page_length=None, require_complete=True):
        return [{f: r.get(f) for f in fields} for r in self.records.get(doctype, []) if self._match(r, filters)]

    def fetch_by_names(self, doctype, names, fields, filters=()):
        return [{f: r.get(f) for f in fields} for r in self.records.get(doctype, []) if r["name"] in names]

    def fetch_child_records(self, child, parent, names, fields, filters=()):
        return [{f: r.get(f) for f in fields} for r in self.children.get(child, []) if r["parent"] in names]

    def fetch_parents_by_child(self, parent, child, field, value, fields, filters=(), *, limit=200):
        return self.parents_by_child.get((parent, field, value), [])

    def user_roles(self):
        return self.roles

    def available_fields(self, doctype):
        return {"name", "docstatus", "workflow_state", "transaction_date", "schedule_date"}

    def queryable_fields(self, doctype):
        return self.available_fields(doctype)


def _rule(code):
    for definition in [*pilot.RULE_SETS, *pilot.ADDITIONS]:
        for item, override in definition["rules"]:
            if item["rule_code"] == code:
                doctype = definition.get("doctype") or definition["name"].split(" - ")[0]
                return item, override or {}, doctype
    raise KeyError(code)


def _run(code, payload, data, *, options=None, result=None, confirmations=()):
    item, override, doctype = _rule(code)
    definition = RuleDefinition(
        rule_code=code, rule_name=item["rule_name"], description="", rule_category=item["rule_category"],
        evaluator_key=item["evaluator_key"], execution_stage=item["execution_stage"],
        severity=item["default_severity"], is_blocking=bool(item["is_blocking"]),
        parameters=resolve_parameters(item["default_parameters"], override, code), sequence=10,
    )
    context = EvaluationContext(
        rule=definition, target_doctype=doctype, operation="Submit", stage=item["execution_stage"], payload=payload,
        data=data, confirmations=frozenset(confirmations), execution_options=options or {},
        execution_result=result or {}, today="2026-12-01",
    )
    raw = get_default_registry().get(item["evaluator_key"])(context)
    return validate_result(raw, rule_code=code, severity=definition.severity, is_blocking=definition.is_blocking)


def _po(state="Pending Approval", docstatus=0, **extra):
    return {"Purchase Order": [{"name": "PO-1", "workflow_state": state, "docstatus": docstatus, "supplier": "S1",
                                "buying_price_list": "Buy", "transaction_date": "2026-11-01", "contact_person": None,
                                "custom_type": "B2B", **extra}],
            "Supplier": [{"name": "S1", "disabled": 0}]}


class TestDefinitions(unittest.TestCase):
    def test_keys_registered_and_stages_covered(self):
        registry = get_default_registry()
        for definition in pilot.RULE_SETS:
            stages = {item["execution_stage"] for item, _ in definition["rules"]}
            self.assertEqual(stages, set(c.EXECUTION_STAGES), definition["name"])
            for item, override in definition["rules"]:
                self.assertIn(item["evaluator_key"], registry, item["rule_code"])
                resolve_parameters(item["default_parameters"], override or {}, item["rule_code"])
        common.all_rules(pilot.RULE_SETS, pilot.ADDITIONS)


class TestWorkflowAction(unittest.TestCase):
    def test_role_and_state(self):
        data = FakeData(_po(), roles={"Purchase Approve"})
        self.assertEqual(_run("PO_SUBMIT_ACTION_ALLOWED", {"name": "PO-1"}, data, options={"workflow_action": "Approve"})["status"], c.PASS)
        data.roles = {"Purchase User"}
        self.assertEqual(_run("PO_SUBMIT_ACTION_ALLOWED", {"name": "PO-1"}, data, options={"workflow_action": "Approve"})["status"], c.FAIL)

    def test_wrong_state_names_where_possible(self):
        data = FakeData(_po(state="Draft"), roles={"Purchase Approve"})
        result = _run("PO_SUBMIT_ACTION_ALLOWED", {"name": "PO-1"}, data, options={"workflow_action": "Approve"})
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("Pending Approval", result["message"])

    def test_submit_document_refused_and_action_needed(self):
        data = FakeData(_po(), roles={"Purchase Approve"})
        self.assertEqual(_run("PO_SUBMIT_ACTION_ALLOWED", {"name": "PO-1"}, data, options={"submit": True})["status"], c.FAIL)
        self.assertEqual(_run("PO_SUBMIT_ACTION_ALLOWED", {"name": "PO-1"}, data)["status"], c.NEEDS_INPUT)

    def test_optional_action_allows_field_edit(self):
        data = FakeData(_po(state="Draft"), roles={"Purchase User"})
        self.assertEqual(_run("PO_UPDATE_ACTION_ALLOWED", {"name": "PO-1", "schedule_date": "2026-12-10"}, data)["status"], c.PASS)

    def test_rejected_not_editable(self):
        data = FakeData(_po(state="Rejected"))
        self.assertEqual(_run("PO_UPDATE_TARGET_EDITABLE", {"name": "PO-1"}, data)["status"], c.FAIL)


class TestExplicitAndLinked(unittest.TestCase):
    def test_explicit_asks_then_passes(self):
        data = FakeData(_po())
        self.assertEqual(_run("PO_SUBMIT_EXPLICIT", {"name": "PO-1"}, data)["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(_run("PO_SUBMIT_EXPLICIT", {"name": "PO-1"}, data, confirmations={"approve_requested"})["status"], c.PASS)

    def test_reject_confirm_only_for_reject(self):
        data = FakeData(_po())
        self.assertEqual(_run("PO_UPDATE_REJECT_CONFIRM", {"name": "PO-1"}, data, options={"workflow_action": "Submit for approval"})["status"], c.PASS)
        self.assertEqual(_run("PO_UPDATE_REJECT_CONFIRM", {"name": "PO-1"}, data, options={"workflow_action": "Reject"})["status"], c.NEEDS_CONFIRMATION)

    def test_live_receipt_blocks_cancel(self):
        data = FakeData(_po(state="Approved", docstatus=1))
        self.assertEqual(_run("PO_CANCEL_NO_RECEIPTS", {"name": "PO-1"}, data)["status"], c.PASS)
        data.parents_by_child[("Purchase Receipt", "purchase_order", "PO-1")] = [{"name": "GRN-1", "docstatus": 1}]
        self.assertEqual(_run("PO_CANCEL_NO_RECEIPTS", {"name": "PO-1"}, data)["status"], c.FAIL)

    def test_linked_sales_orders_ask(self):
        data = FakeData(_po(state="Approved", docstatus=1))
        data.parents_by_child[("Sales Order", "purchase_order", "PO-1")] = [{"name": "SO-1", "docstatus": 1}]
        self.assertEqual(_run("PO_CANCEL_LINKED_SALES_ORDERS", {"name": "PO-1"}, data)["status"], c.NEEDS_CONFIRMATION)


class TestPurchaseOrderChecks(unittest.TestCase):
    def test_submit_ready(self):
        data = FakeData(_po(), {"Purchase Order Item": [{"parent": "PO-1", "idx": 1, "item_code": "A", "qty": 2, "rate": 10}]})
        self.assertEqual(_run("PO_SUBMIT_DRAFT_READY", {"name": "PO-1"}, data)["status"], c.PASS)
        data.children["Purchase Order Item"][0]["rate"] = 0
        self.assertEqual(_run("PO_SUBMIT_DRAFT_READY", {"name": "PO-1"}, data)["status"], c.FAIL)

    def test_price_change(self):
        records = _po()
        records["Item Price"] = [{"name": "IP-1", "item_code": "A", "uom": "Nos", "price_list_rate": 100, "valid_from": "2026-01-01",
                                  "valid_upto": None, "supplier": "S1", "price_list": "Buy", "workflow_state": "Approved", "custom_disable": 0}]
        rows = {"Purchase Order Item": [{"parent": "PO-1", "idx": 1, "item_code": "A", "uom": "Nos", "price_list_rate": 100.4}]}
        self.assertEqual(_run("PO_SUBMIT_PRICE_CHANGE_REVIEW", {"name": "PO-1"}, FakeData(records, rows))["status"], c.PASS)
        rows["Purchase Order Item"][0]["price_list_rate"] = 101
        self.assertEqual(_run("PO_SUBMIT_PRICE_CHANGE_REVIEW", {"name": "PO-1"}, FakeData(records, rows))["status"], c.NEEDS_CONFIRMATION)

    def test_notification_warns_without_contact(self):
        records = _po()
        records["Notification"] = [{"name": "PO B2B"}]
        self.assertEqual(_run("PO_SUBMIT_SUPPLIER_NOTIFICATION", {"name": "PO-1"}, FakeData(records))["status"], c.WARNING)
        records["Purchase Order"][0]["contact_person"] = "C1"
        records["Contact"] = [{"name": "C1", "email_id": "a@b.c"}]
        self.assertEqual(_run("PO_SUBMIT_SUPPLIER_NOTIFICATION", {"name": "PO-1"}, FakeData(records))["status"], c.PASS)


class TestSalesAndPickList(unittest.TestCase):
    def _so(self, **extra):
        return {"Sales Order": [{"name": "SO-1", "customer": "C", "customer_address": "A", "shipping_address_name": "A", **extra}]}

    def test_so_ready_and_brand(self):
        rows = {"Sales Order Item": [{"parent": "SO-1", "idx": 1, "item_code": "A", "qty": 1, "rate": 5, "delivery_date": "2026-12-05",
                                      "custom_fulfilled_by": "Brand", "purchase_order": None}]}
        data = FakeData(self._so(), rows)
        self.assertEqual(_run("SO_SUBMIT_DRAFT_READY", {"name": "SO-1"}, data)["status"], c.PASS)
        self.assertEqual(_run("SO_SUBMIT_BRAND_LINE_NO_AUTO_PO", {"name": "SO-1"}, data)["status"], c.NEEDS_CONFIRMATION)
        data = FakeData(self._so(customer="Roadskye Tradecom Pvt. Ltd."), rows)
        self.assertEqual(_run("SO_SUBMIT_BRAND_LINE_NO_AUTO_PO", {"name": "SO-1"}, data)["status"], c.PASS)

    def test_so_linked_pos(self):
        rows = {"Sales Order Item": [{"parent": "SO-1", "idx": 1, "item_code": "A", "purchase_order": "PO-9", "custom_b2c_linked_po": None}]}
        self.assertEqual(_run("SO_CANCEL_LINKED_PURCHASE_ORDERS", {"name": "SO-1"}, FakeData(self._so(), rows))["status"], c.NEEDS_CONFIRMATION)

    def test_pick_list(self):
        records = {"Pick List": [{"name": "PL-1"}], "Item": [{"name": "A", "has_batch_no": 1}]}
        rows = {"Pick List Item": [{"parent": "PL-1", "idx": 1, "item_code": "A", "qty": 2, "picked_qty": 2, "batch_no": None, "sales_order": "SO-1"}]}
        self.assertEqual(_run("PL_SUBMIT_READY", {"name": "PL-1"}, FakeData(records, rows))["status"], c.FAIL)
        rows["Pick List Item"][0]["batch_no"] = "B1"
        self.assertEqual(_run("PL_SUBMIT_READY", {"name": "PL-1"}, FakeData(records, rows))["status"], c.PASS)
        self.assertEqual(_run("PL_UPDATE_FULLY_PICKED", {"name": "PL-1"}, FakeData(records, rows))["status"], c.PASS)
        rows["Pick List Item"][0]["picked_qty"] = 1
        self.assertEqual(_run("PL_UPDATE_FULLY_PICKED", {"name": "PL-1"}, FakeData(records, rows))["status"], c.FAIL)


class TestAdditionsAndReadback(unittest.TestCase):
    def test_brand_fields_forbidden(self):
        self.assertEqual(_run("PO_BRAND_FIELDS_FORBIDDEN", {"supplier": "S1", "items": []}, FakeData())["status"], c.PASS)
        self.assertEqual(_run("PO_BRAND_FIELDS_FORBIDDEN", {"supplier": "S1", "custom_is_brand_fulfilled": 1}, FakeData())["status"], c.FAIL)

    def test_readback_after_action(self):
        data = FakeData(_po(state="Rejected"))
        result = _run("PO_UPDATE_READBACK", {"name": "PO-1"}, data, options={"workflow_action": "Reject"}, result={"name": "PO-1"})
        self.assertEqual(result["status"], c.PASS)
        result = _run("PO_UPDATE_READBACK", {"name": "PO-1"}, data, options={"workflow_action": "Submit for approval"}, result={"name": "PO-1"})
        self.assertEqual(result["status"], c.FAIL)


if __name__ == "__main__":
    unittest.main()
