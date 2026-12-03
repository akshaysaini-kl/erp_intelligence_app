"""Unit tests for the "Brand - Create" evaluators and rule definitions.

The evaluators read ERP data only through ``context.data``, so a fake data access is
enough and no site is needed.
"""

import unittest
from typing import Any

from erp_intelligence.services.business_rules import constants as c
from erp_intelligence.services.business_rules.context import EvaluationContext, RuleDefinition
from erp_intelligence.services.business_rules.errors import RuleConfigurationError, RuleDataError
from erp_intelligence.services.business_rules.evaluators import brand
from erp_intelligence.services.business_rules.parameters import resolve_parameters
from erp_intelligence.services.business_rules.pilots import brand_create
from erp_intelligence.services.business_rules.registry import get_default_registry
from erp_intelligence.services.business_rules.results import validate_result


class FakeData:
    def __init__(self, records: dict[str, list[dict[str, Any]]] | None = None, page: int = 500):
        self.records = records or {}
        self.page = page
        self.child: list[dict[str, Any]] = []
        self.can_create = True
        self.allowed_companies: set[str] | None = None

    def has_permission(self, doctype, ptype, values=None):
        if not self.can_create:
            return False
        if values is None or self.allowed_companies is None:
            return True
        return all(row.get("company") in self.allowed_companies for row in values.get("brand_defaults", []))

    def count_records(self, doctype, filters=()):
        return len(self.records.get(doctype, []))

    def fetch_records(self, doctype, fields, filters=(), *, sort=(), page_length=None, require_complete=True):
        rows = list(self.records.get(doctype, []))
        for field, operator, value in filters:
            if operator == "=":
                rows = [row for row in rows if row.get(field) == value]
            elif operator == ">=":
                rows = [row for row in rows if row.get(field) >= value]
        if sort:
            rows.sort(key=lambda row: tuple(row.get(field) for field, _ in sort))
        return [{field: row.get(field) for field in fields} for row in rows[: min(page_length or 100, self.page)]]

    def fetch_by_names(self, doctype, names, fields, filters=()):
        return [
            {field: row.get(field) for field in fields}
            for row in self.records.get(doctype, [])
            if row["name"] in names
        ]

    def fetch_child_records(self, child_doctype, parent_doctype, parent_names, fields, filters=()):
        return [{field: row.get(field) for field in fields} for row in self.child if row["parent"] in parent_names]


def _rule(code: str) -> dict[str, Any]:
    return next(rule for rule in brand_create.RULES if rule["rule_code"] == code)


def _context(code, payload, data, *, execution_result=None, confirmations=frozenset(), override=None):
    rule = _rule(code)
    if override is None:
        override = brand_create.OVERRIDES.get(code, {})
    definition = RuleDefinition(
        rule_code=code,
        rule_name=rule["rule_name"],
        description=rule["description"],
        rule_category=rule["rule_category"],
        evaluator_key=rule["evaluator_key"],
        execution_stage=rule["execution_stage"],
        severity=rule["default_severity"],
        is_blocking=True,
        parameters=resolve_parameters(rule["default_parameters"], override, code),
        sequence=10,
    )
    return EvaluationContext(
        rule=definition,
        target_doctype="Brand",
        operation="Create",
        stage=rule["execution_stage"],
        payload=payload,
        data=data,
        confirmations=frozenset(confirmations),
        execution_options={},
        execution_result=execution_result or {},
        today="2026-12-01",
    )


def _run(code, payload, data=None, **kwargs):
    context = _context(code, payload, data or FakeData(), **kwargs)
    evaluator = get_default_registry().get(context.rule.evaluator_key)
    return validate_result(evaluator(context), rule_code=code, severity=c.SEVERITY_CRITICAL, is_blocking=True)


def _brands(*names):
    return {
        "Brand": [
            {"name": name, "brand": name, "creation": f"2026-01-01 00:00:{index:02d}"}
            for index, name in enumerate(names)
        ]
    }


class TestRuleDefinitions(unittest.TestCase):
    def test_every_evaluator_is_registered(self):
        registry = get_default_registry()
        for rule in brand_create.RULES:
            self.assertIn(rule["evaluator_key"], registry, rule["rule_code"])

    def test_overrides_only_use_declared_parameters(self):
        for code, override in brand_create.OVERRIDES.items():
            resolve_parameters(_rule(code)["default_parameters"], override, code)

    def test_every_called_stage_has_a_rule(self):
        stages = {rule["execution_stage"] for rule in brand_create.RULES}
        self.assertEqual(stages, set(c.EXECUTION_STAGES))

    def test_rule_codes_unique_across_pilots(self):
        from erp_intelligence.services.business_rules.pilots import purchase_order_create, sales_fulfilment

        codes = [rule["rule_code"] for rule in brand_create.RULES]
        others = {rule["rule_code"] for rule in purchase_order_create.RULES + sales_fulfilment.all_rules()}
        self.assertEqual(len(codes), len(set(codes)))
        self.assertFalse(set(codes) & others)


class TestUserCanCreate(unittest.TestCase):
    def test_role_allows(self):
        self.assertEqual(_run("BRAND_USER_CAN_CREATE", {"brand": "X"})["status"], c.PASS)

    def test_role_denies(self):
        data = FakeData()
        data.can_create = False
        self.assertEqual(_run("BRAND_USER_CAN_CREATE", {"brand": "X"}, data)["status"], c.FAIL)

    def test_user_permission_on_company_denies(self):
        data = FakeData()
        data.allowed_companies = {"DPL"}
        payload = {"brand": "X", "brand_defaults": [{"company": "Other Co"}]}
        self.assertEqual(_run("BRAND_COMMIT_USER_CAN_CREATE", payload, data)["status"], c.FAIL)
        payload["brand_defaults"][0]["company"] = "DPL"
        self.assertEqual(_run("BRAND_COMMIT_USER_CAN_CREATE", payload, data)["status"], c.PASS)


class TestNameValid(unittest.TestCase):
    def test_missing_name_needs_input(self):
        result = _run("BRAND_NAME_VALID", {})
        self.assertEqual(result["status"], c.NEEDS_INPUT)
        self.assertEqual(result["required_inputs"], ["brand"])

    def test_clean_name_passes(self):
        self.assertEqual(_run("BRAND_NAME_VALID", {"brand": "Oshea Herbals"})["status"], c.PASS)

    def test_untrimmed_and_double_spaced_fail(self):
        for value in (" Oshea", "Oshea ", "Oshea  Herbals"):
            self.assertEqual(_run("BRAND_NAME_VALID", {"brand": value})["status"], c.FAIL, value)

    def test_special_characters_and_reserved_name_fail(self):
        self.assertEqual(_run("BRAND_NAME_VALID", {"brand": "A<B>"})["status"], c.FAIL)
        self.assertEqual(_run("BRAND_NAME_VALID", {"brand": "Brand"})["status"], c.FAIL)
        self.assertEqual(_run("BRAND_NAME_VALID", {"brand": "x" * 141})["status"], c.FAIL)


class TestNameNotDuplicate(unittest.TestCase):
    def test_new_name_passes(self):
        result = _run("BRAND_NAME_NOT_DUPLICATE", {"brand": "Totally New"}, FakeData(_brands("BOBI", "SuperYou")))
        self.assertEqual(result["status"], c.PASS)
        self.assertEqual(result["details"]["brands_compared"], 2)

    def test_exact_match_ignores_case_and_spacing(self):
        result = _run("BRAND_NAME_NOT_DUPLICATE", {"brand": "superyou"}, FakeData(_brands("SuperYou")))
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(result["details"]["existing"][0]["name"], "SuperYou")

    def test_similar_name_fails_with_candidates(self):
        result = _run("BRAND_NAME_NOT_DUPLICATE", {"brand": "Oshea Herbal"}, FakeData(_brands("Oshea Herbals", "BOBI")))
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual([item["name"] for item in result["details"]["similar"]], ["Oshea Herbals"])

    def test_word_order_counts_as_similar(self):
        result = _run("BRAND_NAME_NOT_DUPLICATE", {"brand": "Herbals Oshea"}, FakeData(_brands("Oshea Herbals")))
        self.assertEqual(result["status"], c.FAIL)

    def test_reads_every_page(self):
        names = [f"Brand Number {index:03d}" for index in range(12)]
        data = FakeData(_brands(*names), page=5)
        result = _run("BRAND_NAME_NOT_DUPLICATE", {"brand": "Zebra Cosmetics"}, data)
        self.assertEqual(result["details"]["brands_compared"], 12)

    def test_unconfigured_threshold_is_an_error(self):
        context = _context("BRAND_NAME_NOT_DUPLICATE", {"brand": "X"}, FakeData(), override={})
        with self.assertRaises(RuleConfigurationError):
            brand.name_not_duplicate(context)

    def test_stuck_paging_is_incomplete(self):
        rows = [{"name": f"B{index}", "brand": f"B{index}", "creation": "2026-01-01"} for index in range(6)]
        context = _context("BRAND_NAME_NOT_DUPLICATE", {"brand": "Zebra"}, FakeData({"Brand": rows}, page=3))
        with self.assertRaises(RuleDataError):
            brand.name_not_duplicate(context)


class TestDefaultsValid(unittest.TestCase):
    def setUp(self):
        self.data = FakeData(
            {
                "Company": [{"name": "DPL"}, {"name": "Other Co"}],
                "Warehouse": [
                    {"name": "Stores - DPL", "company": "DPL", "is_group": 0, "disabled": 0},
                    {"name": "All - DPL", "company": "DPL", "is_group": 1, "disabled": 0},
                    {"name": "Stores - OC", "company": "Other Co", "is_group": 0, "disabled": 0},
                ],
                "Supplier": [{"name": "Acme", "disabled": 1}],
                "Price List": [{"name": "Standard Buying", "enabled": 1}],
            }
        )

    def test_no_defaults_is_not_applicable(self):
        result = _run("BRAND_DEFAULTS_VALID", {"brand": "X"}, self.data)
        self.assertEqual(result["status"], c.PASS)
        self.assertFalse(result["details"]["applicable"])

    def test_valid_row_passes(self):
        payload = {"brand": "X", "brand_defaults": [
            {"company": "DPL", "default_warehouse": "Stores - DPL", "default_price_list": "Standard Buying"}
        ]}
        self.assertEqual(_run("BRAND_DEFAULTS_VALID", payload, self.data)["status"], c.PASS)

    def test_wrong_company_group_disabled_and_duplicate_rows_fail(self):
        payload = {"brand": "X", "brand_defaults": [
            {"company": "DPL", "default_warehouse": "Stores - OC"},
            {"company": "DPL", "default_warehouse": "All - DPL", "default_supplier": "Acme"},
        ]}
        result = _run("BRAND_DEFAULTS_VALID", payload, self.data)
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(len(result["details"]["issues"]["failures"]), 4)

    def test_missing_company_needs_input(self):
        result = _run("BRAND_DEFAULTS_VALID", {"brand": "X", "brand_defaults": [{"default_warehouse": "Stores - DPL"}]}, self.data)
        self.assertEqual(result["status"], c.NEEDS_INPUT)


class TestForbiddenFields(unittest.TestCase):
    def test_clean_payload_passes(self):
        result = _run("BRAND_FORBIDDEN_PAYLOAD_FIELDS", {"brand": "X", "description": "d", "brand_defaults": [{"company": "DPL"}]})
        self.assertEqual(result["status"], c.PASS)

    def test_bypass_and_workflow_fields_fail(self):
        for field in ("__confirmed_duplicate", "workflow_state", "custom_disabled", "name"):
            result = _run("BRAND_FORBIDDEN_PAYLOAD_FIELDS", {"brand": "X", field: 1})
            self.assertEqual(result["status"], c.FAIL, field)


class TestReadback(unittest.TestCase):
    def _data(self, **state):
        row = {"name": "Zebra", "brand": "Zebra", "workflow_state": "Approved", "custom_disabled": 0,
               "custom_disable_by_rapid_fuzz": 0, **state}
        return FakeData({"Brand": [row]})

    def test_approved_brand_verifies(self):
        result = _run("BRAND_POST_CREATION_READBACK", {"brand": "Zebra"}, self._data(), execution_result={"name": "Zebra"})
        self.assertEqual(result["status"], c.PASS)
        self.assertEqual(result["details"]["verification"], "READ_BACK_COMPARED")

    def test_pending_approval_fails(self):
        data = self._data(workflow_state="Pending Approval", custom_disabled=1, custom_disable_by_rapid_fuzz=1)
        result = _run("BRAND_POST_CREATION_READBACK", {"brand": "Zebra"}, data, execution_result={"name": "Zebra"})
        self.assertEqual(result["status"], c.FAIL)

    def test_missing_name_needs_input(self):
        result = _run("BRAND_POST_CREATION_READBACK", {"brand": "Zebra"}, self._data())
        self.assertEqual(result["status"], c.NEEDS_INPUT)

    def test_unreadable_asks_then_warns(self):
        result = _run("BRAND_POST_CREATION_READBACK", {"brand": "Zebra"}, FakeData(), execution_result={"name": "Zebra"})
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        result = _run(
            "BRAND_POST_CREATION_READBACK", {"brand": "Zebra"}, FakeData(),
            execution_result={"name": "Zebra"}, confirmations={"readback_unverified_acknowledged"},
        )
        self.assertEqual(result["status"], c.WARNING)

    def test_defaults_compared(self):
        data = self._data()
        data.child = [{"parent": "Zebra", "company": "DPL", "default_warehouse": "Other - DPL"}]
        payload = {"brand": "Zebra", "brand_defaults": [{"company": "DPL", "default_warehouse": "Stores - DPL"}]}
        result = _run("BRAND_POST_CREATION_READBACK", payload, data, execution_result={"name": "Zebra"})
        self.assertEqual(result["status"], c.FAIL)


if __name__ == "__main__":
    unittest.main()
