"""Unit tests for the Purchase Receipt and Stock Entry (putaway) rule sets.

The evaluators read ERP data only through ``context.data``, so a fake data access is
enough and no site is needed.
"""

import copy
import unittest
from typing import Any

from erp_intelligence.services.business_rules import constants as c
from erp_intelligence.services.business_rules.context import EvaluationContext, RuleDefinition
from erp_intelligence.services.business_rules.evaluators import generic, purchase_order, stock_flow
from erp_intelligence.services.business_rules.parameters import resolve_parameters
from erp_intelligence.services.business_rules.pilots import stock_flow as pilot
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry
from erp_intelligence.services.business_rules.results import validate_result

COMPANY = "Deltacma Private Limited"


def _match(row: dict[str, Any], filters) -> bool:
    for field, operator, value in filters:
        actual = row.get(field)
        if operator == "=" and actual != value:
            return False
        if operator == "!=" and actual == value:
            return False
        if operator == "in" and actual not in value:
            return False
        if operator == "not in" and actual in value:
            return False
        if operator == "like" and str(value).strip("%").lower() not in str(actual or "").lower():
            return False
    return True


class FakeData:
    """Records per DocType. Child rows carry ``parent``; ``CHILD_OF`` names their parent DocType."""

    def __init__(self, records: dict[str, list[dict[str, Any]]] | None = None, roles=("Warehouse User",)):
        self.records = copy.deepcopy(records or {})
        self.roles = set(roles)

    @staticmethod
    def _project(row, fields):
        return {field: row.get(field) for field in fields}

    def available_fields(self, doctype):
        return {key for row in self.records.get(doctype, []) for key in row} | {"name", "docstatus", "workflow_state"}

    def require_fields(self, doctype, fields):
        return None

    def user_roles(self):
        return set(self.roles)

    def child_doctype(self, parent_doctype, table_field):
        return {"Purchase Receipt": "Purchase Receipt Item", "Stock Entry": "Stock Entry Detail"}[parent_doctype]

    def has_permission(self, doctype, ptype, values=None):
        return True

    def fetch_records(self, doctype, fields, filters=(), *, sort=(), page_length=None, require_complete=True):
        rows = [row for row in self.records.get(doctype, []) if _match(row, filters)]
        return [self._project(row, fields) for row in rows]

    def fetch_by_names(self, doctype, names, fields, filters=()):
        return self.fetch_records(doctype, fields, [("name", "in", list(names)), *filters])

    def fetch_child_records(self, child_doctype, parent_doctype, parent_names, fields, filters=()):
        rows = [row for row in self.records.get(child_doctype, []) if row.get("parent") in parent_names]
        return [self._project(row, fields) for row in rows if _match(row, filters)]

    def fetch_parents_by_child(self, parent_doctype, child_doctype, child_field, value, fields, filters=(), *, limit=200):
        parents = {row["parent"] for row in self.records.get(child_doctype, []) if row.get(child_field) == value}
        rows = [row for row in self.records.get(parent_doctype, []) if row["name"] in parents and _match(row, filters)]
        return [self._project(row, ["name", *fields]) for row in rows]


def _registry() -> EvaluatorRegistry:
    registry = EvaluatorRegistry()
    generic.register_all(registry)
    purchase_order.register_all(registry)
    stock_flow.register_all(registry)
    return registry


REGISTRY = _registry()


def _assignment(code):
    for definition in pilot.RULE_SETS:
        for rule, override in definition["rules"]:
            if rule["rule_code"] == code:
                return definition, rule, override
    raise KeyError(code)


def _run(code, payload, data=None, *, options=None, confirmations=(), execution_result=None, operation=None):
    definition, rule, override = _assignment(code)
    blocking = bool(rule["is_blocking"])
    rule_definition = RuleDefinition(
        rule_code=code,
        rule_name=rule["rule_name"],
        description=rule["description"],
        rule_category=rule["rule_category"],
        evaluator_key=rule["evaluator_key"],
        execution_stage=rule["execution_stage"],
        severity=rule["default_severity"],
        is_blocking=blocking,
        parameters=resolve_parameters(rule["default_parameters"], override, code),
        sequence=10,
    )
    context = EvaluationContext(
        rule=rule_definition,
        target_doctype=definition["doctype"],
        operation=operation or definition["operation"],
        stage=rule["execution_stage"],
        payload=payload,
        data=data or FakeData(),
        confirmations=frozenset(confirmations),
        execution_options=options or {},
        execution_result=execution_result or {},
        today="2026-05-01",
    )
    raw = REGISTRY.get(rule["evaluator_key"])(context)
    return validate_result(raw, rule_code=code, severity=rule["default_severity"], is_blocking=blocking)


# ------------------------------------------------------------------------ fixtures


def receipt_world(**overrides) -> dict[str, list[dict[str, Any]]]:
    world = {
        "Supplier": [
            {"name": "Care N Class", "supplier_name": "Care N Class", "disabled": 0, "is_internal_supplier": 0},
            {"name": "Sister Co", "supplier_name": "Sister Co", "disabled": 0, "is_internal_supplier": 1},
        ],
        "Purchase Order": [
            {"name": "PO-1", "docstatus": 1, "workflow_state": "Approved", "status": "To Receive and Bill",
             "supplier": "Care N Class", "company": COMPANY, "custom_is_brand_fulfilled": 0},
            {"name": "PO-2", "docstatus": 1, "workflow_state": "Approved", "status": "Completed",
             "supplier": "Other", "company": COMPANY, "custom_is_brand_fulfilled": 1},
        ],
        "Purchase Order Item": [
            {"name": "L1", "parent": "PO-1", "item_code": "ITEM-A", "qty": 100, "received_qty": 40, "delivered_by_supplier": 0},
            {"name": "L2", "parent": "PO-1", "item_code": "ITEM-B", "qty": 10, "received_qty": 0, "delivered_by_supplier": 1},
            {"name": "L9", "parent": "PO-2", "item_code": "ITEM-A", "qty": 10, "received_qty": 0, "delivered_by_supplier": 0},
        ],
        "Warehouse": [
            {"name": "DOCK - DPL", "is_group": 0, "disabled": 0, "company": COMPANY, "custom_is_qc_warehouse": 1, "is_rejected_warehouse": 0},
            {"name": "REJ - DPL", "is_group": 0, "disabled": 0, "company": COMPANY, "custom_is_qc_warehouse": 0, "is_rejected_warehouse": 1},
            {"name": "Stores - DPL", "is_group": 0, "disabled": 0, "company": COMPANY, "custom_is_qc_warehouse": 0, "is_rejected_warehouse": 0},
            {"name": "All - DPL", "is_group": 1, "disabled": 0, "company": COMPANY, "custom_is_qc_warehouse": 1, "is_rejected_warehouse": 0},
            {"name": "RACK-1", "is_group": 0, "disabled": 0, "company": COMPANY, "custom_is_qc_warehouse": 0, "is_rejected_warehouse": 0},
            {"name": "Old - DPL", "is_group": 0, "disabled": 1, "company": COMPANY, "custom_is_qc_warehouse": 0, "is_rejected_warehouse": 0},
        ],
        "Item": [
            {"name": "ITEM-A", "has_batch_no": 1, "has_serial_no": 1},
            {"name": "ITEM-B", "has_batch_no": 0, "has_serial_no": 0},
        ],
        "Purchase Receipt": [
            {"name": "GRN-DRAFT", "docstatus": 0, "workflow_state": "Pending QC", "is_return": 0, "supplier": "Care N Class",
             "company": COMPANY, "rejected_warehouse": "REJ - DPL", "set_warehouse": "DOCK - DPL"},
            {"name": "GRN-PP", "docstatus": 1, "workflow_state": "Pending Putaway", "is_return": 0, "supplier": "Care N Class",
             "company": COMPANY, "rejected_warehouse": "REJ - DPL", "set_warehouse": "DOCK - DPL"},
            {"name": "GRN-RET", "docstatus": 0, "workflow_state": "Pending QC", "is_return": 1, "supplier": "Care N Class",
             "company": COMPANY, "rejected_warehouse": None, "set_warehouse": None},
        ],
        "Purchase Receipt Item": [
            {"name": "R1", "parent": "GRN-DRAFT", "idx": 1, "item_code": "ITEM-A", "qty": 8, "rejected_qty": 2, "received_qty": 10,
             "warehouse": "DOCK - DPL", "rejected_warehouse": "REJ - DPL", "batch_no": None, "purchase_order": "PO-1",
             "purchase_order_item": "L1", "serial_no": None, "rejected_serial_no": None},
            {"name": "P1", "parent": "GRN-PP", "idx": 1, "item_code": "ITEM-A", "qty": 10, "stock_qty": 10, "rejected_qty": 0,
             "received_qty": 10, "returned_qty": 2, "warehouse": "DOCK - DPL", "batch_no": "B1", "conversion_factor": 1},
            {"name": "P2", "parent": "GRN-PP", "idx": 2, "item_code": "ITEM-B", "qty": 5, "stock_qty": 5, "rejected_qty": 0,
             "received_qty": 5, "returned_qty": 0, "warehouse": "DOCK - DPL", "batch_no": None, "conversion_factor": 1},
            {"name": "X1", "parent": "GRN-RET", "idx": 1, "item_code": "ITEM-A", "qty": -2, "rejected_qty": 0, "received_qty": -2,
             "serial_no": "SN1\nSN2", "rejected_serial_no": ""},
        ],
        "Stock Entry": [],
        "Stock Entry Detail": [],
        "Batch": [
            {"name": "B1", "item": "ITEM-A", "custom_batch_no": "B1"},
            {"name": "B1-B", "item": "ITEM-B", "custom_batch_no": "B1"},
        ],
        "Bin": [
            {"item_code": "ITEM-A", "warehouse": "DOCK - DPL", "actual_qty": 10},
            {"item_code": "ITEM-B", "warehouse": "DOCK - DPL", "actual_qty": 5},
        ],
        "Serial and Batch Bundle": [],
        "Serial and Batch Entry": [],
    }
    for key, value in overrides.items():
        world[key] = value
    return world


def receipt_payload(**fields) -> dict[str, Any]:
    payload = {
        "supplier": "Care N Class",
        "company": COMPANY,
        "set_warehouse": "DOCK - DPL",
        "rejected_warehouse": "REJ - DPL",
        "items": [{"item_code": "ITEM-A", "qty": 50, "rejected_qty": 0, "purchase_order": "PO-1", "purchase_order_item": "L1",
                   "batch_no": "B1"}],
    }
    payload.update(fields)
    return payload


def putaway_payload(rows=None, **fields) -> dict[str, Any]:
    payload = {
        "purpose": "Material Transfer",
        "company": COMPANY,
        "items": rows if rows is not None else [
            {"item_code": "ITEM-A", "qty": 10, "s_warehouse": "DOCK - DPL", "t_warehouse": "RACK-1", "batch_no": "B1",
             "reference_purchase_receipt": "GRN-PP"},
            {"item_code": "ITEM-B", "qty": 5, "s_warehouse": "DOCK - DPL", "t_warehouse": "RACK-1",
             "reference_purchase_receipt": "GRN-PP"},
        ],
    }
    payload.update(fields)
    return payload


def with_entry(world, name, docstatus, state, rows, **header):
    world["Stock Entry"].append({"name": name, "docstatus": docstatus, "workflow_state": state, "custom_skip_barcode_scanning": 0,
                                 "apply_putaway_rule": 0, "purpose": "Material Transfer", "company": COMPANY, **header})
    for idx, row in enumerate(rows, start=1):
        world["Stock Entry Detail"].append({"parent": name, "idx": idx, "conversion_factor": 1, **row})
    return world


# ---------------------------------------------------------------------- definitions


class TestDefinitions(unittest.TestCase):
    def test_every_evaluator_key_is_registered(self):
        for rule in pilot.all_rules():
            self.assertIn(rule["evaluator_key"], REGISTRY, rule["rule_code"])

    def test_overrides_only_use_declared_parameters(self):
        for definition in pilot.RULE_SETS:
            for rule, override in definition["rules"]:
                resolve_parameters(rule["default_parameters"], override, rule["rule_code"])

    def test_every_set_covers_all_stages(self):
        for definition in pilot.RULE_SETS:
            stages = {rule["execution_stage"] for rule, _ in definition["rules"]}
            self.assertEqual(stages, set(c.EXECUTION_STAGES), definition["name"])

    def test_codes_unique_and_new(self):
        from erp_intelligence.services.business_rules.pilots import brand_create, purchase_order_create, sales_fulfilment

        codes = [rule["rule_code"] for rule in pilot.all_rules()]
        self.assertEqual(len(codes), len(set(codes)))
        others = {rule["rule_code"] for rule in purchase_order_create.RULES + sales_fulfilment.all_rules() + brand_create.RULES}
        self.assertFalse(set(codes) & others)
        for code in codes:
            self.assertTrue(code.startswith(("PR_", "SE_")), code)

    def test_each_rule_has_one_stage_and_set_names(self):
        names = {definition["name"] for definition in pilot.RULE_SETS}
        self.assertEqual(len(names), 8)
        for definition in pilot.RULE_SETS:
            self.assertEqual(definition["name"], f"{definition['doctype']} - {definition['operation']}")
            self.assertIn(definition["operation"], ("Create", "Update", "Submit", "Cancel"))

    def test_create_forbids_name_and_others_do_not(self):
        for definition in pilot.RULE_SETS:
            forbidden = [rule for rule, _ in definition["rules"] if rule["evaluator_key"] == "generic.forbidden_payload_fields"]
            if not forbidden:
                continue
            fields = forbidden[0]["default_parameters"]["forbidden_fields"]
            self.assertEqual("name" in fields, definition["operation"] == "Create", definition["name"])

    def test_seed_function_exists(self):
        self.assertTrue(callable(pilot.seed_stock_flow_rule_sets))


# ------------------------------------------------------------------ Purchase Receipt


class TestReceiptPoLinks(unittest.TestCase):
    code = "PR_PO_LINKS_VALID"

    def test_valid_links_pass(self):
        self.assertEqual(_run(self.code, receipt_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_missing_links_need_input(self):
        payload = receipt_payload(items=[{"item_code": "ITEM-A", "qty": 1}])
        result = _run(self.code, payload, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.NEEDS_INPUT)
        self.assertIn("items[0].purchase_order_item", result["required_inputs"])

    def test_no_items_needs_input(self):
        self.assertEqual(_run(self.code, receipt_payload(items=[]), FakeData(receipt_world()))["status"], c.NEEDS_INPUT)

    def test_bad_order_fails(self):
        payload = receipt_payload(items=[{"item_code": "ITEM-A", "qty": 1, "purchase_order": "PO-2", "purchase_order_item": "L9"}])
        result = _run(self.code, payload, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.FAIL)
        text = str(result["details"]["issues"])
        self.assertIn("brand-fulfilled", text)
        self.assertIn("status", text)
        self.assertIn("supplier", text)

    def test_two_orders_fail(self):
        payload = receipt_payload()
        payload["items"].append({"item_code": "ITEM-A", "qty": 1, "purchase_order": "PO-2", "purchase_order_item": "L9"})
        self.assertIn("one receipt per Purchase Order", _run(self.code, payload, FakeData(receipt_world()))["message"])

    def test_unapproved_and_unknown_fail(self):
        world = receipt_world()
        world["Purchase Order"][0]["workflow_state"] = "Pending Approval"
        world["Purchase Order"][0]["docstatus"] = 0
        self.assertEqual(_run(self.code, receipt_payload(), FakeData(world))["status"], c.FAIL)
        payload = receipt_payload(items=[{"item_code": "ITEM-A", "purchase_order": "PO-X", "purchase_order_item": "L1"}])
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.FAIL)

    def test_line_mismatch_and_drop_ship_fail(self):
        payload = receipt_payload(items=[
            {"item_code": "ITEM-B", "qty": 1, "purchase_order": "PO-1", "purchase_order_item": "L1"},
            {"item_code": "ITEM-B", "qty": 1, "purchase_order": "PO-1", "purchase_order_item": "L2"},
            {"item_code": "ITEM-A", "qty": 1, "purchase_order": "PO-1", "purchase_order_item": "L9"},
        ])
        result = _run(self.code, payload, FakeData(receipt_world()))
        self.assertEqual(len(result["details"]["issues"]["failures"]), 3)

    def test_return_not_applicable(self):
        result = _run(self.code, receipt_payload(is_return=1, items=[{"item_code": "ITEM-A"}]), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.PASS)
        self.assertFalse(result["details"]["applicable"])


class TestSubmitPoStillOpen(unittest.TestCase):
    def test_stored_links_checked(self):
        world = receipt_world()
        self.assertEqual(_run("PR_SUBMIT_PO_STILL_OPEN", {"name": "GRN-DRAFT"}, FakeData(world))["status"], c.PASS)
        world["Purchase Order"][0]["docstatus"] = 2
        self.assertEqual(_run("PR_SUBMIT_PO_STILL_OPEN", {"name": "GRN-DRAFT"}, FakeData(world))["status"], c.FAIL)
        self.assertFalse(_run("PR_SUBMIT_PO_STILL_OPEN", {"name": "GRN-RET"}, FakeData(world))["details"]["applicable"])


class TestReceiptQty(unittest.TestCase):
    code = "PR_QTY_WITHIN_PENDING"

    def test_within_pending_passes(self):
        payload = receipt_payload(items=[{"item_code": "ITEM-A", "qty": 50, "rejected_qty": 10, "purchase_order": "PO-1", "purchase_order_item": "L1"}])
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.PASS)

    def test_over_pending_fails_summed(self):
        payload = receipt_payload(items=[
            {"item_code": "ITEM-A", "qty": 40, "rejected_qty": 0, "purchase_order": "PO-1", "purchase_order_item": "L1"},
            {"item_code": "ITEM-A", "qty": 20, "rejected_qty": 1, "purchase_order": "PO-1", "purchase_order_item": "L1"},
        ])
        result = _run(self.code, payload, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("only 60", result["message"])

    def test_negative_fails(self):
        payload = receipt_payload(items=[{"item_code": "ITEM-A", "qty": -1, "purchase_order": "PO-1", "purchase_order_item": "L1"}])
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.FAIL)

    def test_item_allowance_applies(self):
        world = receipt_world()
        world["Item"][0]["over_delivery_receipt_allowance"] = 10  # 100 x 1.1 - 40 = 70
        payload = receipt_payload(items=[{"item_code": "ITEM-A", "qty": 70, "purchase_order": "PO-1", "purchase_order_item": "L1"}])
        self.assertEqual(_run(self.code, payload, FakeData(world))["status"], c.PASS)
        payload["items"][0]["qty"] = 71
        self.assertEqual(_run(self.code, payload, FakeData(world))["status"], c.FAIL)

    def test_submit_checks_stored_rows(self):
        world = receipt_world()
        self.assertEqual(_run("PR_SUBMIT_QTY_WITHIN_PENDING", {"name": "GRN-DRAFT"}, FakeData(world))["status"], c.PASS)
        world["Purchase Order Item"][0]["received_qty"] = 95
        self.assertIn("over limit", _run("PR_SUBMIT_QTY_WITHIN_PENDING", {"name": "GRN-DRAFT"}, FakeData(world))["message"])
        self.assertFalse(_run("PR_SUBMIT_QTY_WITHIN_PENDING", {"name": "GRN-RET"}, FakeData(world))["details"]["applicable"])

    def test_no_items_needs_input(self):
        self.assertEqual(_run(self.code, receipt_payload(items=None), FakeData(receipt_world()))["status"], c.NEEDS_INPUT)


class TestReceiptWarehouses(unittest.TestCase):
    code = "PR_WAREHOUSES_VALID"

    def test_qc_warehouse_passes(self):
        self.assertEqual(_run(self.code, receipt_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_non_qc_group_disabled_fail(self):
        payload = receipt_payload(set_warehouse=None, items=[
            {"item_code": "ITEM-A", "warehouse": "Stores - DPL"},
            {"item_code": "ITEM-A", "warehouse": "All - DPL"},
            {"item_code": "ITEM-A", "warehouse": "Old - DPL"},
            {"item_code": "ITEM-A", "warehouse": "Nowhere"},
        ])
        result = _run(self.code, payload, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(len(result["details"]["issues"]["failures"]), 5)

    def test_other_company_fails(self):
        self.assertEqual(_run(self.code, receipt_payload(company="Other Co"), FakeData(receipt_world()))["status"], c.FAIL)

    def test_missing_warehouse_needs_input(self):
        result = _run(self.code, receipt_payload(set_warehouse=None), FakeData(receipt_world()))
        self.assertEqual(result["required_inputs"], ["set_warehouse", "items[0].warehouse"])

    def test_set_warehouse_mandatory_even_with_row_warehouse(self):
        payload = receipt_payload(set_warehouse=None)
        payload["items"][0]["warehouse"] = "DOCK - DPL"
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["required_inputs"], ["set_warehouse"])

    def test_return_does_not_need_qc(self):
        payload = receipt_payload(is_return=1, set_warehouse="Stores - DPL")
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.PASS)


class TestRejectedQty(unittest.TestCase):
    code = "PR_REJECTED_QTY_CONSISTENT"

    def _payload(self, **row):
        return receipt_payload(rejected_warehouse=None, items=[{"item_code": "ITEM-A", "qty": 8, "rejected_qty": 2,
                                                                 "rejected_warehouse": "REJ - DPL", **row}])

    def test_no_items_not_applicable(self):
        result = _run(self.code, {"name": "GRN-DRAFT"}, FakeData(receipt_world()))
        self.assertFalse(result["details"]["applicable"])

    def test_consistent_passes(self):
        self.assertEqual(_run(self.code, self._payload(received_qty=10), FakeData(receipt_world()))["status"], c.PASS)

    def test_missing_rejected_warehouse_needs_input(self):
        result = _run(self.code, self._payload(rejected_warehouse=None), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.NEEDS_INPUT)

    def test_received_mismatch_same_and_unflagged_fail(self):
        world = FakeData(receipt_world())
        self.assertIn("Received Qty must be equal", _run(self.code, self._payload(received_qty=11), world)["message"])
        self.assertIn("cannot be same", _run(self.code, self._payload(rejected_warehouse="DOCK - DPL"), world)["message"])
        self.assertIn("not flagged", _run(self.code, self._payload(rejected_warehouse="Stores - DPL"), world)["message"])
        self.assertEqual(_run(self.code, self._payload(rejected_qty=-1), world)["status"], c.FAIL)

    def test_update_overlays_stored_rows(self):
        data = FakeData(receipt_world())
        # Stored row: qty 8, rejected 2, received 10. Changing rejected only breaks received.
        result = _run(self.code, {"name": "GRN-DRAFT", "items": [{"name": "R1", "rejected_qty": 5}]}, data, operation="Update")
        self.assertEqual(result["status"], c.FAIL)
        result = _run(self.code, {"name": "GRN-DRAFT", "items": [{"name": "R1", "qty": 5, "rejected_qty": 5}]}, data, operation="Update")
        self.assertEqual(result["status"], c.PASS)


class TestBatch(unittest.TestCase):
    def test_create_warns(self):
        payload = receipt_payload(items=[{"item_code": "ITEM-A"}, {"item_code": "ITEM-B"}])
        result = _run("PR_BATCH_NEEDED_LATER", payload, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.WARNING)
        self.assertEqual(result["severity"], c.SEVERITY_WARNING)

    def test_create_with_batch_passes(self):
        self.assertEqual(_run("PR_BATCH_NEEDED_LATER", receipt_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_submit_fails_on_stored_rows(self):
        result = _run("PR_SUBMIT_BATCH_MANDATORY", {"name": "GRN-DRAFT"}, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("Batch Number is mandatory", result["message"])
        self.assertEqual(_run("PR_SUBMIT_BATCH_MANDATORY", {"name": "GRN-PP"}, FakeData(receipt_world()))["status"], c.PASS)

    def test_submit_needs_name(self):
        self.assertEqual(_run("PR_SUBMIT_BATCH_MANDATORY", {}, FakeData(receipt_world()))["status"], c.NEEDS_INPUT)


class TestInternalSupplier(unittest.TestCase):
    code = "PR_INTERNAL_SUPPLIER_STOP"

    def test_external_passes(self):
        self.assertEqual(_run(self.code, receipt_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_internal_asks_then_warns(self):
        payload = receipt_payload(supplier="Sister Co", inter_company_reference="DN-1")
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.NEEDS_CONFIRMATION)
        result = _run(self.code, payload, FakeData(receipt_world()), confirmations={"internal_supplier_receipt_acknowledged"})
        self.assertEqual(result["status"], c.WARNING)

    def test_missing_supplier_needs_input(self):
        self.assertEqual(_run(self.code, receipt_payload(supplier=None), FakeData(receipt_world()))["status"], c.NEEDS_INPUT)


class TestDuplicateReceipt(unittest.TestCase):
    code = "PR_DUPLICATE_RECEIPT_GUARD"

    def test_open_receipt_on_same_line_asks(self):
        result = _run(self.code, receipt_payload(), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertIn("GRN-DRAFT", result["details"]["existing"])
        result = _run(self.code, receipt_payload(), FakeData(receipt_world()), confirmations={"duplicate_receipt_acknowledged"})
        self.assertEqual(result["status"], c.WARNING)

    def test_other_line_or_submitted_passes(self):
        world = receipt_world()
        world["Purchase Receipt"][0]["docstatus"] = 1
        self.assertEqual(_run(self.code, receipt_payload(), FakeData(world))["status"], c.PASS)
        payload = receipt_payload(items=[{"item_code": "ITEM-B", "purchase_order": "PO-1", "purchase_order_item": "L2"}])
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.PASS)

    def test_no_lines_not_applicable(self):
        result = _run(self.code, receipt_payload(items=[{"item_code": "ITEM-A"}]), FakeData(receipt_world()))
        self.assertFalse(result["details"]["applicable"])


class TestReturns(unittest.TestCase):
    def _payload(self, **row):
        return receipt_payload(is_return=1, return_against="GRN-PP",
                               items=[{"item_code": "ITEM-A", "qty": -3, "purchase_receipt_item": "P1", **row}])

    def test_rules_not_applicable_to_receipts(self):
        for code in ("PR_RETURN_SOURCE_ELIGIBLE", "PR_RETURN_QTY_VALID", "PR_RETURN_ROW_LINKAGE"):
            result = _run(code, receipt_payload(), FakeData(receipt_world()))
            self.assertFalse(result["details"]["applicable"], code)

    def test_source_eligible(self):
        data = FakeData(receipt_world())
        self.assertEqual(_run("PR_RETURN_SOURCE_ELIGIBLE", self._payload(), data)["status"], c.PASS)
        self.assertEqual(_run("PR_RETURN_SOURCE_ELIGIBLE", self._payload() | {"return_against": None}, data)["status"], c.NEEDS_INPUT)
        result = _run("PR_RETURN_SOURCE_ELIGIBLE", self._payload() | {"return_against": "GRN-RET", "supplier": "Other"}, data)
        self.assertEqual(len(result["details"]["issues"]["failures"]), 3)
        self.assertEqual(_run("PR_RETURN_SOURCE_ELIGIBLE", self._payload() | {"return_against": "NOPE"}, data)["status"], c.FAIL)

    def test_return_qty(self):
        data = FakeData(receipt_world())
        self.assertEqual(_run("PR_RETURN_QTY_VALID", self._payload(), data)["status"], c.PASS)
        self.assertEqual(_run("PR_RETURN_QTY_VALID", self._payload(qty=2), data)["status"], c.FAIL)
        # Source row: received 10, already returned 2 -> 8 returnable.
        self.assertIn("only 8", _run("PR_RETURN_QTY_VALID", self._payload(qty=-9), data)["message"])
        self.assertEqual(_run("PR_RETURN_QTY_VALID", self._payload(qty=-3, custom_total_returnable_qty=2), data)["status"], c.FAIL)
        self.assertIn("every row is 0", _run("PR_RETURN_QTY_VALID", self._payload(qty=0), data)["message"])

    def test_row_linkage(self):
        data = FakeData(receipt_world())
        self.assertEqual(_run("PR_RETURN_ROW_LINKAGE", self._payload(), data)["status"], c.PASS)
        self.assertEqual(_run("PR_RETURN_ROW_LINKAGE", self._payload(purchase_receipt_item=None), data)["status"], c.NEEDS_INPUT)
        self.assertEqual(_run("PR_RETURN_ROW_LINKAGE", self._payload(purchase_receipt_item="R1"), data)["status"], c.FAIL)
        self.assertEqual(_run("PR_RETURN_ROW_LINKAGE", self._payload(purchase_receipt_item="P2"), data)["status"], c.FAIL)


class TestReturnSerialsLocked(unittest.TestCase):
    code = "PR_SUBMIT_RETURN_SERIALS_NOT_LOCKED"

    def _world(self, state):
        world = with_entry(receipt_world(), "SE-9", 1, state, [{"item_code": "ITEM-A", "qty": 1}])
        world["Serial and Batch Bundle"] = [{"name": "BND-1", "voucher_no": "SE-9", "voucher_type": "Stock Entry"}]
        world["Serial and Batch Entry"] = [{"parent": "BND-1", "serial_no": "SN2"}]
        return world

    def test_not_a_return(self):
        self.assertFalse(_run(self.code, {"name": "GRN-DRAFT"}, FakeData(receipt_world()))["details"]["applicable"])

    def test_locked_serial_fails(self):
        result = _run(self.code, {"name": "GRN-RET"}, FakeData(self._world("Pending Scanning")))
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(result["details"]["locked"], {"SE-9": ["SN2"]})

    def test_completed_entry_passes(self):
        self.assertEqual(_run(self.code, {"name": "GRN-RET"}, FakeData(self._world("Completed")))["status"], c.PASS)


class TestQcOutcome(unittest.TestCase):
    code = "PR_SUBMIT_QC_OUTCOME_STATED"

    def test_asks_with_quantities(self):
        result = _run(self.code, {"name": "GRN-DRAFT"}, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertIn("accepted 8, rejected 2", result["message"])
        self.assertEqual(result["details"]["confirmation_keys"], ["qc_quantities_confirmed"])

    def test_confirmed_passes(self):
        result = _run(self.code, {"name": "GRN-DRAFT"}, FakeData(receipt_world()), confirmations={"qc_quantities_confirmed"})
        self.assertEqual(result["status"], c.PASS)

    def test_mismatch_fails(self):
        world = receipt_world()
        world["Purchase Receipt Item"][0]["received_qty"] = 9
        self.assertEqual(_run(self.code, {"name": "GRN-DRAFT"}, FakeData(world))["status"], c.FAIL)

    def test_all_zero_fails_and_some_zero_warns(self):
        world = receipt_world()
        world["Purchase Receipt Item"][0].update(qty=0, rejected_qty=0, received_qty=0)
        result = _run(self.code, {"name": "GRN-DRAFT"}, FakeData(world), confirmations={"qc_quantities_confirmed"})
        self.assertIn("no stock is posted", result["message"])
        world["Purchase Receipt Item"].append(dict(world["Purchase Receipt Item"][0], name="R2", idx=2, qty=1, received_qty=1))
        result = _run(self.code, {"name": "GRN-DRAFT"}, FakeData(world), confirmations={"qc_quantities_confirmed"})
        self.assertEqual(result["status"], c.WARNING)


class TestReceiptGenericRules(unittest.TestCase):
    def test_update_action_only_submit_for_qc(self):
        data = FakeData(receipt_world())
        world_draft = receipt_world()
        world_draft["Purchase Receipt"][0]["workflow_state"] = "Draft"
        result = _run("PR_UPDATE_ACTION_ALLOWED", {"name": "GRN-DRAFT"}, FakeData(world_draft), options={"workflow_action": "Submit for QC"})
        self.assertEqual(result["status"], c.PASS)
        result = _run("PR_UPDATE_ACTION_ALLOWED", {"name": "GRN-DRAFT"}, data, options={"workflow_action": "Complete QC"})
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(_run("PR_UPDATE_ACTION_ALLOWED", {"name": "GRN-DRAFT"}, data)["status"], c.PASS)

    def test_complete_qc_role(self):
        result = _run("PR_SUBMIT_ACTION_ALLOWED", {"name": "GRN-DRAFT"}, FakeData(receipt_world(), roles=("Accounts User",)),
                      options={"workflow_action": "Complete QC"})
        self.assertEqual(result["status"], c.FAIL)

    def test_forbidden_fields(self):
        payload = receipt_payload()
        self.assertEqual(_run("PR_FORBIDDEN_PAYLOAD_FIELDS", payload)["status"], c.PASS)
        # Filled by kindlife's purchase-return mapper, so allowed on Create.
        payload["items"][0]["custom_total_returnable_qty"] = 3
        self.assertEqual(_run("PR_FORBIDDEN_PAYLOAD_FIELDS", payload)["status"], c.PASS)
        payload["items"][0]["serial_and_batch_bundle"] = "SABB-1"
        self.assertEqual(_run("PR_FORBIDDEN_PAYLOAD_FIELDS", payload)["status"], c.FAIL)
        self.assertEqual(_run("PR_FORBIDDEN_PAYLOAD_FIELDS", receipt_payload(workflow_state="Completed"))["status"], c.FAIL)
        self.assertEqual(_run("PR_UPDATE_FORBIDDEN_FIELDS", {"name": "GRN-DRAFT", "items": [{"name": "R1", "qty": 1}]})["status"], c.PASS)

    def test_cancel_blocked_by_submitted_putaway(self):
        world = with_entry(receipt_world(), "SE-1", 1, "Completed", [{"item_code": "ITEM-A", "qty": 10, "reference_purchase_receipt": "GRN-PP"}])
        world["Purchase Invoice"], world["Purchase Invoice Item"] = [], []
        self.assertEqual(_run("PR_CANCEL_NO_SUBMITTED_PUTAWAY", {"name": "GRN-PP"}, FakeData(world))["status"], c.FAIL)
        world["Stock Entry"][0]["docstatus"] = 2
        self.assertEqual(_run("PR_CANCEL_NO_SUBMITTED_PUTAWAY", {"name": "GRN-PP"}, FakeData(world))["status"], c.PASS)


# ----------------------------------------------------------------------- Stock Entry


class TestPurpose(unittest.TestCase):
    def test_type_required_and_limited(self):
        self.assertEqual(_run("SE_PURPOSE_SUPPORTED", putaway_payload())["status"], c.NEEDS_INPUT)
        self.assertEqual(_run("SE_PURPOSE_SUPPORTED", putaway_payload(stock_entry_type="Material Transfer"))["status"], c.PASS)
        payload = putaway_payload(stock_entry_type="Material Issue", purpose="Material Issue")
        self.assertEqual(_run("SE_PURPOSE_SUPPORTED", payload)["status"], c.FAIL)

    def test_type_stands_in_for_purpose(self):
        payload = putaway_payload(stock_entry_type="Material Transfer")
        payload.pop("purpose")
        self.assertEqual(_run("SE_PUTAWAY_RECEIPT_VALID", payload, FakeData(receipt_world()))["status"], c.PASS)


class TestPutawayReceipt(unittest.TestCase):
    code = "SE_PUTAWAY_RECEIPT_VALID"

    def test_valid_passes(self):
        self.assertEqual(_run(self.code, putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_plain_transfer_not_applicable(self):
        payload = putaway_payload([{"item_code": "ITEM-A", "qty": 1, "s_warehouse": "DOCK - DPL", "t_warehouse": "RACK-1"}])
        self.assertFalse(_run(self.code, payload, FakeData(receipt_world()))["details"]["applicable"])

    def test_mixed_and_bad_receipts_fail(self):
        data = FakeData(receipt_world())
        rows = putaway_payload()["items"]
        rows[1]["reference_purchase_receipt"] = "GRN-DRAFT"
        result = _run(self.code, putaway_payload(rows), data)
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("several receipts", result["message"])
        rows = putaway_payload()["items"]
        rows[0]["reference_purchase_receipt"] = None
        self.assertIn("only row 1", _run(self.code, putaway_payload(rows), data)["message"])
        rows = [dict(putaway_payload()["items"][0], reference_purchase_receipt="GRN-RET")]
        self.assertEqual(len(_run(self.code, putaway_payload(rows), data)["details"]["issues"]["failures"]), 3)
        self.assertEqual(_run(self.code, putaway_payload(purpose="Material Receipt"), data)["status"], c.FAIL)

    def test_unused_header_reference_warns(self):
        result = _run(self.code, putaway_payload(purchase_receipt_no="GRN-DRAFT"), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.WARNING)


class TestPutawaySource(unittest.TestCase):
    code = "SE_SOURCE_IS_RECEIPT_WAREHOUSE"

    def test_receipt_warehouse_passes(self):
        self.assertEqual(_run(self.code, putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_wrong_source_or_item_fails(self):
        rows = putaway_payload()["items"]
        rows[0]["s_warehouse"] = "Stores - DPL"
        rows[1]["item_code"] = "ITEM-Z"
        result = _run(self.code, putaway_payload(rows), FakeData(receipt_world()))
        self.assertEqual(len(result["details"]["issues"]["failures"]), 2)

    def test_other_batch_warns(self):
        rows = putaway_payload()["items"]
        rows[0]["batch_no"] = "B9"
        self.assertEqual(_run(self.code, putaway_payload(rows), FakeData(receipt_world()))["status"], c.WARNING)


class TestEntryRows(unittest.TestCase):
    code = "SE_ROWS_VALID"

    def test_valid_passes(self):
        self.assertEqual(_run(self.code, putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_header_defaults_fill_rows(self):
        payload = putaway_payload([{"item_code": "ITEM-A", "qty": 1}], from_warehouse="DOCK - DPL", to_warehouse="RACK-1")
        self.assertEqual(_run(self.code, payload, FakeData(receipt_world()))["status"], c.PASS)

    def test_missing_warehouses_need_input(self):
        result = _run(self.code, putaway_payload([{"item_code": "ITEM-A", "qty": 1}]), FakeData(receipt_world()))
        self.assertEqual(result["required_inputs"], ["items[0].s_warehouse", "items[0].t_warehouse"])

    def test_bad_rows_fail(self):
        rows = [
            {"item_code": "ITEM-A", "qty": 0, "s_warehouse": "DOCK - DPL", "t_warehouse": "RACK-1"},
            {"item_code": "ITEM-A", "qty": 1, "s_warehouse": "RACK-1", "t_warehouse": "RACK-1"},
            {"item_code": "ITEM-A", "qty": 1, "s_warehouse": "DOCK - DPL", "t_warehouse": "All - DPL"},
            {"item_code": "ITEM-A", "qty": 1, "s_warehouse": "DOCK - DPL", "t_warehouse": "REJ - DPL",
             "reference_purchase_receipt": "GRN-PP"},
        ]
        result = _run(self.code, putaway_payload(rows), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(len(result["details"]["issues"]["failures"]), 4)


class TestPutawayQty(unittest.TestCase):
    code = "SE_PUTAWAY_QTY_WITHIN_RECEIPT"

    def test_within_passes(self):
        self.assertEqual(_run(self.code, putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_over_after_submitted_entry_fails(self):
        world = with_entry(receipt_world(), "SE-1", 1, "Completed",
                           [{"item_code": "ITEM-A", "qty": 4, "transfer_qty": 4, "reference_purchase_receipt": "GRN-PP"}])
        result = _run(self.code, putaway_payload(), FakeData(world))
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("only 6", result["message"])

    def test_draft_entry_warns(self):
        world = with_entry(receipt_world(), "SE-2", 0, "Draft",
                           [{"item_code": "ITEM-A", "qty": 4, "reference_purchase_receipt": "GRN-PP"}])
        result = _run(self.code, putaway_payload(), FakeData(world))
        self.assertEqual(result["status"], c.WARNING)
        self.assertEqual(result["details"]["draft_entries"], ["SE-2"])

    def test_mixed_receipts_need_input(self):
        rows = putaway_payload()["items"]
        rows[1]["reference_purchase_receipt"] = "GRN-DRAFT"
        self.assertEqual(_run(self.code, putaway_payload(rows), FakeData(receipt_world()))["status"], c.NEEDS_INPUT)


class TestBatchBelongs(unittest.TestCase):
    def test_create_warns_with_suggestion(self):
        rows = putaway_payload()["items"]
        rows[1]["batch_no"] = "B1"
        result = _run("SE_BATCH_BELONGS_TO_ITEM", putaway_payload(rows), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.WARNING)
        self.assertEqual(result["details"]["mismatches"][0]["fix"], "use existing batch B1-B")

    def test_create_passes_and_unknown_fails(self):
        self.assertEqual(_run("SE_BATCH_BELONGS_TO_ITEM", putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)
        rows = putaway_payload()["items"]
        rows[0]["batch_no"] = "NOPE"
        self.assertEqual(_run("SE_BATCH_BELONGS_TO_ITEM", putaway_payload(rows), FakeData(receipt_world()))["status"], c.FAIL)

    def test_no_batch_not_applicable(self):
        payload = putaway_payload([{"item_code": "ITEM-B", "qty": 1}])
        self.assertFalse(_run("SE_BATCH_BELONGS_TO_ITEM", payload, FakeData(receipt_world()))["details"]["applicable"])

    def test_submit_fails_on_stored_rows(self):
        world = with_entry(receipt_world(), "SE-1", 0, "Draft", [{"item_code": "ITEM-B", "qty": 1, "batch_no": "B1"}])
        result = _run("SE_SUBMIT_BATCH_MATCH", {"name": "SE-1"}, FakeData(world))
        self.assertEqual(result["status"], c.FAIL)


class TestDuplicateRows(unittest.TestCase):
    code = "SE_NO_DUPLICATE_ROWS"

    def _rows(self):
        row = {"item_code": "ITEM-A", "qty": 1, "batch_no": "B1", "s_warehouse": "DOCK - DPL", "t_warehouse": "RACK-1",
               "reference_purchase_receipt": "GRN-PP"}
        return [dict(row), dict(row)]

    def test_duplicate_fails(self):
        result = _run(self.code, putaway_payload(self._rows()), FakeData(receipt_world()))
        self.assertIn("Multiple rows found for Item ITEM-A", result["message"])

    def test_putaway_rule_skips(self):
        result = _run(self.code, putaway_payload(self._rows(), apply_putaway_rule=1), FakeData(receipt_world()))
        self.assertFalse(result["details"]["applicable"])

    def test_distinct_rows_pass(self):
        self.assertEqual(_run(self.code, putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)


class TestStockAvailable(unittest.TestCase):
    def test_enough_stock_passes(self):
        self.assertEqual(_run("SE_STOCK_AVAILABLE", putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_short_fails_summed(self):
        rows = putaway_payload()["items"] + [dict(putaway_payload()["items"][1], qty=1)]
        result = _run("SE_STOCK_AVAILABLE", putaway_payload(rows), FakeData(receipt_world()))
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("ITEM-B in DOCK - DPL: needs 6", result["message"])

    def test_receipt_entry_not_applicable(self):
        payload = putaway_payload([{"item_code": "ITEM-A", "qty": 1, "t_warehouse": "RACK-1"}], purpose="Material Receipt")
        self.assertFalse(_run("SE_STOCK_AVAILABLE", payload, FakeData(receipt_world()))["details"]["applicable"])

    def test_submit_reads_stored_rows(self):
        world = with_entry(receipt_world(), "SE-1", 0, "Draft", [{"item_code": "ITEM-A", "qty": 11, "transfer_qty": 11,
                                                                 "s_warehouse": "DOCK - DPL"}])
        self.assertEqual(_run("SE_SUBMIT_STOCK_AVAILABLE", {"name": "SE-1"}, FakeData(world))["status"], c.FAIL)


class TestPartialPutaway(unittest.TestCase):
    code = "SE_PARTIAL_PUTAWAY_CONFIRM"

    def test_full_putaway_passes(self):
        self.assertEqual(_run(self.code, putaway_payload(), FakeData(receipt_world()))["status"], c.PASS)

    def test_partial_asks_then_warns(self):
        payload = putaway_payload(putaway_payload()["items"][:1])
        result = _run(self.code, payload, FakeData(receipt_world()))
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertIn("ITEM-B 0 of 5", result["message"])
        result = _run(self.code, payload, FakeData(receipt_world()), confirmations={"partial_putaway_confirmed"})
        self.assertEqual(result["status"], c.WARNING)

    def test_rest_after_earlier_putaway_passes(self):
        world = with_entry(receipt_world(), "SE-1", 1, "Completed",
                           [{"item_code": "ITEM-B", "qty": 5, "transfer_qty": 5, "reference_purchase_receipt": "GRN-PP"}])
        payload = putaway_payload(putaway_payload()["items"][:1])
        self.assertEqual(_run(self.code, payload, FakeData(world))["status"], c.PASS)

    def test_skip_scanning_flag_asks(self):
        self.assertEqual(_run("SE_SKIP_SCANNING_FLAG", putaway_payload(custom_skip_barcode_scanning=1))["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(_run("SE_SKIP_SCANNING_FLAG", putaway_payload())["status"], c.PASS)


class TestScanning(unittest.TestCase):
    def _world(self, scanned, skip=0, bundle=None, item="ITEM-A"):
        return with_entry(receipt_world(), "SE-1", 0, "Draft",
                          [{"item_code": item, "qty": 3, "custom_scanned_qty": scanned, "serial_and_batch_bundle": bundle}],
                          custom_skip_barcode_scanning=skip)

    def test_complete_passes(self):
        self.assertEqual(_run("SE_SUBMIT_SCANNING_COMPLETE", {"name": "SE-1"}, FakeData(self._world(3)))["status"], c.PASS)

    def test_incomplete_fails(self):
        result = _run("SE_SUBMIT_SCANNING_COMPLETE", {"name": "SE-1"}, FakeData(self._world(1)))
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("1/3", result["message"])

    def test_skip_flag_and_non_serial(self):
        self.assertFalse(_run("SE_SUBMIT_SCANNING_COMPLETE", {"name": "SE-1"}, FakeData(self._world(0, skip=1)))["details"]["applicable"])
        self.assertEqual(_run("SE_SUBMIT_SCANNING_COMPLETE", {"name": "SE-1"}, FakeData(self._world(0, item="ITEM-B")))["status"], c.PASS)
        result = _run("SE_SUBMIT_SCANNING_COMPLETE", {"name": "SE-1"}, FakeData(self._world(0, bundle="BND", item="ITEM-B")))
        self.assertEqual(result["status"], c.FAIL)

    def test_update_rule_only_for_complete_scanning(self):
        data = FakeData(self._world(1))
        self.assertFalse(_run("SE_UPDATE_SCANNING_COMPLETE", {"name": "SE-1"}, data)["details"]["applicable"])
        result = _run("SE_UPDATE_SCANNING_COMPLETE", {"name": "SE-1"}, data, options={"workflow_action": "Complete Scanning"})
        self.assertEqual(result["status"], c.FAIL)
        self.assertFalse(result["is_blocking"])


class TestEntryUpdateGeneric(unittest.TestCase):
    def test_field_edit_only_on_draft(self):
        world = with_entry(receipt_world(), "SE-1", 1, "Pending Scanning", [])
        data = FakeData(world)
        self.assertEqual(_run("SE_UPDATE_FIELD_EDIT_DRAFT_ONLY", {"name": "SE-1", "remarks": "x"}, data)["status"], c.FAIL)
        result = _run("SE_UPDATE_FIELD_EDIT_DRAFT_ONLY", {"name": "SE-1"}, data, options={"workflow_action": "Complete Scanning"})
        self.assertFalse(result["details"]["applicable"])

    def test_explicit_only_for_complete_scanning(self):
        self.assertEqual(_run("SE_UPDATE_EXPLICIT", {"name": "SE-1"}, options={"workflow_action": "Complete Scanning"})["status"],
                         c.NEEDS_CONFIRMATION)
        self.assertEqual(_run("SE_UPDATE_EXPLICIT", {"name": "SE-1"})["status"], c.PASS)

    def test_forbidden_scanning_fields(self):
        rows = putaway_payload()["items"]
        rows[0]["custom_scanned_qty"] = 10
        self.assertEqual(_run("SE_FORBIDDEN_PAYLOAD_FIELDS", putaway_payload(rows))["status"], c.FAIL)
        self.assertEqual(_run("SE_FORBIDDEN_PAYLOAD_FIELDS", putaway_payload())["status"], c.PASS)


class TestReceiptCompleted(unittest.TestCase):
    code = "SE_SUBMIT_RECEIPT_COMPLETED"

    def _world(self, state, rows):
        world = with_entry(receipt_world(), "SE-1", 1, "Pending Scanning", rows)
        world["Purchase Receipt"][1]["workflow_state"] = state
        return world

    def test_completed_and_full_passes(self):
        rows = [{"item_code": "ITEM-A", "qty": 10, "transfer_qty": 10, "reference_purchase_receipt": "GRN-PP"},
                {"item_code": "ITEM-B", "qty": 5, "transfer_qty": 5, "reference_purchase_receipt": "GRN-PP"}]
        result = _run(self.code, {"name": "SE-1"}, FakeData(self._world("Completed", rows)))
        self.assertEqual(result["status"], c.PASS)

    def test_partial_and_wrong_state_warn(self):
        rows = [{"item_code": "ITEM-A", "qty": 10, "transfer_qty": 10, "reference_purchase_receipt": "GRN-PP"}]
        result = _run(self.code, {"name": "SE-1"}, FakeData(self._world("Pending Putaway", rows)))
        self.assertEqual(result["status"], c.WARNING)
        self.assertEqual(len(result["details"]["issues"]["warnings"]), 2)

    def test_no_reference_not_applicable(self):
        result = _run(self.code, {"name": "SE-1"}, FakeData(self._world("Completed", [{"item_code": "ITEM-A", "qty": 1}])))
        self.assertFalse(result["details"]["applicable"])


class TestRevertNotice(unittest.TestCase):
    code = "SE_CANCEL_RECEIPT_REVERT_NOTICE"

    def test_warns_and_names_other_putaways(self):
        world = with_entry(receipt_world(), "SE-1", 1, "Completed", [{"item_code": "ITEM-A", "qty": 5, "reference_purchase_receipt": "GRN-PP"}])
        with_entry(world, "SE-2", 1, "Completed", [{"item_code": "ITEM-A", "qty": 5, "reference_purchase_receipt": "GRN-PP"}])
        result = _run(self.code, {"name": "SE-1"}, FakeData(world))
        self.assertEqual(result["status"], c.WARNING)
        self.assertEqual(result["details"]["other_submitted_entries"], ["SE-2"])
        self.assertIn("back to Pending Putaway", result["message"])

    def test_no_reference_passes(self):
        world = with_entry(receipt_world(), "SE-1", 1, "Completed", [{"item_code": "ITEM-A", "qty": 5}])
        self.assertEqual(_run(self.code, {"name": "SE-1"}, FakeData(world))["status"], c.PASS)


if __name__ == "__main__":
    unittest.main()
