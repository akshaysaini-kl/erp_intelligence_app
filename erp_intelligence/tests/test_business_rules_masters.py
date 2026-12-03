"""Unit tests for the master-data evaluators and rule sets.

The evaluators read ERP data only through ``context.data``, so a fake data access is
enough and no site is needed.
"""

import unittest
from typing import Any

from erp_intelligence.services.business_rules import constants as c
from erp_intelligence.services.business_rules.context import EvaluationContext, RuleDefinition
from erp_intelligence.services.business_rules.errors import RuleConfigurationError, RuleDataError
from erp_intelligence.services.business_rules.evaluators import generic, masters, purchase_order
from erp_intelligence.services.business_rules.parameters import resolve_parameters
from erp_intelligence.services.business_rules.pilots import masters as pilot
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry
from erp_intelligence.services.business_rules.results import validate_result

TODAY = "2026-12-01"


def _registry() -> EvaluatorRegistry:
    registry = EvaluatorRegistry()
    generic.register_all(registry)
    purchase_order.register_all(registry)
    masters.register_all(registry)
    return registry


REGISTRY = _registry()
RULES = {rule["rule_code"]: rule for rule in pilot.all_rules()}
OVERRIDES = {item["rule_code"]: override for s in pilot.RULE_SETS for item, override in s["rules"] if override}
SET_OF: dict[str, dict[str, Any]] = {}
for _definition in pilot.RULE_SETS:
    for _item, _ in _definition["rules"]:
        SET_OF.setdefault(_item["rule_code"], _definition)  # the first set using the rule


def _match(row, field, operator, value):
    actual = row.get(field)
    if operator == "=":
        return str(actual).casefold() == str(value).casefold() if isinstance(actual, str) and isinstance(value, str) else actual == value
    if operator == "!=":
        return actual != value
    if operator == "in":
        return actual in value
    if operator == "is":
        return (actual not in (None, "")) == (value == "set")
    if actual is None:
        return False
    return {">=": actual >= value, "<=": actual <= value, "<": actual < value, ">": actual > value}[operator]


class FakeData:
    def __init__(self, records: dict[str, list[dict[str, Any]]] | None = None, child: dict[str, list[dict[str, Any]]] | None = None):
        self.records = records or {}
        self.child = child or {}
        self.roles: set[str] = set()
        self.denied: set[str] = set()          # ptypes refused at role level
        self.denied_values: dict[str, Any] = {}  # field -> value refused by User Permissions
        self.permission_values: list[dict[str, Any]] = []
        self.unreadable: set[str] = set()

    def available_fields(self, doctype):
        fields = {key for row in self.records.get(doctype, []) for key in row}
        return fields | {"disabled", "workflow_state", "custom_mrp", "custom_ean", "variant_of", "item_name", "brand",
                         "pan", "gstin", "territory", "custom_type", "country", "gst_category", "is_transporter",
                         "gst_transporter_id", "supplier_group", "price_list", "item_code", "uom", "price_list_rate",
                         "valid_from", "valid_upto", "custom_buying_price", "custom_fulfilled_by", "new_mrp",
                         "effective_from", "item_group", "is_stock_item", "has_variants", "customer", "batch_no",
                         "packing_unit", "custom_disable"}

    def has_permission(self, doctype, ptype, values=None):
        if ptype in self.denied:
            return False
        if values is not None:
            self.permission_values.append(dict(values))
            return not any(values.get(field) == value for field, value in self.denied_values.items())
        return True

    def user_roles(self):
        return set(self.roles)

    def count_records(self, doctype, filters=()):
        return len(self.records.get(doctype, []))

    def fetch_records(self, doctype, fields, filters=(), *, sort=(), page_length=None, require_complete=True):
        if doctype in self.unreadable:
            raise RuleDataError("unreadable", code="unresolved")
        rows = [row for row in self.records.get(doctype, []) if all(_match(row, *f) for f in filters)]
        for field, direction in reversed(list(sort)):
            rows.sort(key=lambda row: (row.get(field) is None, row.get(field)), reverse=direction == "desc")
        rows = rows[: page_length or 100]
        return [{field: row.get(field) for field in fields} for row in rows]

    def fetch_by_names(self, doctype, names, fields, filters=()):
        return [{field: row.get(field) for field in fields} for row in self.records.get(doctype, []) if row["name"] in names]

    def fetch_child_records(self, child_doctype, parent_doctype, parent_names, fields, filters=()):
        if child_doctype in self.unreadable:
            raise RuleDataError("Single DocType plans are not supported", code="request_invalid")
        return [{field: row.get(field) for field in fields} for row in self.child.get(child_doctype, []) if row["parent"] in parent_names]

    def fetch_parents_by_child(self, parent_doctype, child_doctype, child_field, value, fields, filters=(), *, limit=200):
        parents = sorted({row["parent"] for row in self.child.get(child_doctype, []) if row.get(child_field) == value})
        return [{"name": name} for name in parents]


def _context(code, payload, data, *, operation=None, execution_result=None, confirmations=(), options=None, override=None):
    rule = RULES[code]
    definition = RuleDefinition(
        rule_code=code, rule_name=rule["rule_name"], description=rule["description"],
        rule_category=rule["rule_category"], evaluator_key=rule["evaluator_key"],
        execution_stage=rule["execution_stage"], severity=rule["default_severity"],
        is_blocking=bool(rule["is_blocking"]),
        parameters=resolve_parameters(rule["default_parameters"], OVERRIDES.get(code, {}) if override is None else override, code),
        sequence=10,
    )
    owner = SET_OF[code]
    return EvaluationContext(
        rule=definition, target_doctype=owner["doctype"], operation=operation or owner["operation"],
        stage=rule["execution_stage"], payload=payload, data=data, confirmations=frozenset(confirmations),
        execution_options=options or {}, execution_result=execution_result or {}, today=TODAY,
    )


def run(code, payload, data=None, **kwargs):
    context = _context(code, payload, data or FakeData(), **kwargs)
    result = REGISTRY.get(context.rule.evaluator_key)(context)
    return validate_result(result, rule_code=code, severity=context.rule.severity, is_blocking=context.rule.is_blocking)


def status(code, payload, data=None, **kwargs):
    return run(code, payload, data, **kwargs)["status"]


# ----------------------------------------------------------------- definitions


class TestDefinitions(unittest.TestCase):
    def test_every_evaluator_is_registered(self):
        for code, rule in RULES.items():
            self.assertIn(rule["evaluator_key"], REGISTRY, code)
        for key in masters.EVALUATORS:
            self.assertTrue(key.startswith("masters."))

    def test_overrides_only_use_declared_parameters(self):
        for definition in pilot.RULE_SETS:
            for item, override in definition["rules"]:
                if override:
                    resolve_parameters(item["default_parameters"], override, item["rule_code"])

    def test_every_set_has_all_three_stages(self):
        self.assertEqual(len(pilot.RULE_SETS), 14)
        for definition in pilot.RULE_SETS:
            stages = {item["execution_stage"] for item, _ in definition["rules"]}
            self.assertEqual(stages, set(c.EXECUTION_STAGES), definition["name"])

    def test_codes_unique_and_prefixed(self):
        from erp_intelligence.services.business_rules.pilots import brand_create, purchase_order_create, sales_fulfilment
        codes = [rule["rule_code"] for rule in pilot.all_rules()]
        self.assertEqual(len(codes), len(set(codes)))
        others = {rule["rule_code"] for rule in purchase_order_create.RULES + sales_fulfilment.all_rules() + brand_create.RULES}
        self.assertFalse(set(codes) & others)
        prefixes = ("IP_", "IM_", "IT_", "CU_", "SU_", "WH_", "IG_", "CG_", "SG_")
        self.assertTrue(all(code.startswith(prefixes) and code == code.upper() for code in codes))

    def test_one_stage_per_rule_and_set_names(self):
        for definition in pilot.RULE_SETS:
            self.assertEqual(definition["name"], f"{definition['doctype']} - {definition['operation']}")
            self.assertEqual(len({item['rule_code'] for item, _ in definition["rules"]}), len(definition["rules"]))

    def test_create_sets_forbid_name_update_sets_do_not(self):
        for definition in pilot.RULE_SETS:
            forbidden = [item for item, _ in definition["rules"] if item["evaluator_key"] == "generic.forbidden_payload_fields"]
            self.assertTrue(forbidden, definition["name"])
            names = {"name" in item["default_parameters"]["forbidden_fields"] for item in forbidden}
            self.assertEqual(names, {definition["operation"] == "Create"}, definition["name"])

    def test_site_values_are_overrides(self):
        for code in ("IT_EAN_FORMAT", "IT_MRP_NOT_DIRECT_EDIT", "IP_FOREIGN_CURRENCY", "IG_NAME_NOT_DUPLICATE"):
            context = _context(code, {"item_group_name": "X", "custom_ean": "1", "custom_mrp": 1, "price_list": "P"}, FakeData(), override={})
            with self.assertRaises(RuleConfigurationError):
                REGISTRY.get(context.rule.evaluator_key)(context)

    def test_seed_function_exported(self):
        self.assertTrue(callable(pilot.seed_masters_rule_sets))


# ------------------------------------------------------------------- shared


class TestUserCan(unittest.TestCase):
    def test_create_role_and_user_permission(self):
        data = FakeData()
        self.assertEqual(status("IT_USER_CAN_CREATE", {"item_name": "X"}, data), c.PASS)
        data.denied_values = {"brand": "Blocked"}
        self.assertEqual(status("IT_USER_CAN_CREATE", {"brand": "Blocked"}, data), c.FAIL)
        data.denied = {"create"}
        self.assertEqual(status("IT_USER_CAN_CREATE", {"item_name": "X"}, data), c.FAIL)

    def test_update_checks_stored_values_with_changes(self):
        data = FakeData({"Supplier": [{"name": "S1", "custom_type": "B2B", "supplier_group": "G"}]})
        self.assertEqual(status("SU_UPDATE_USER_CAN_WRITE", {"name": "S1", "pan": "ABCDE1234F"}, data), c.PASS)
        self.assertEqual(data.permission_values[-1]["custom_type"], "B2B")
        self.assertEqual(data.permission_values[-1]["pan"], "ABCDE1234F")
        self.assertEqual(status("SU_UPDATE_USER_CAN_WRITE", {"name": "Missing"}, data), c.FAIL)
        self.assertEqual(status("SU_UPDATE_USER_CAN_WRITE", {}, data), c.NEEDS_INPUT)

    def test_role_side_effect(self):
        data = FakeData()
        self.assertEqual(status("IP_MANAGER_AUTO_APPROVAL", {}, data), c.PASS)
        data.roles = {"Purchase Manager"}
        self.assertEqual(status("IP_MANAGER_AUTO_APPROVAL", {}, data), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IP_MANAGER_AUTO_APPROVAL", {}, data, confirmations={"item_price_auto_approval_acknowledged"}), c.PASS)


# --------------------------------------------------------------------- trees


def _groups(*names):
    return {"Item Group": [{"name": n, "item_group_name": n, "creation": f"2026-01-01 00:00:{i:02d}", "is_group": 0} for i, n in enumerate(names)]}


class TestTrees(unittest.TestCase):
    def test_name_valid(self):
        self.assertEqual(status("IG_NAME_VALID", {}), c.NEEDS_INPUT)
        self.assertEqual(status("IG_NAME_VALID", {"item_group_name": "Face Care"}), c.PASS)
        for bad in (" Face", "Face  Care", "A<b", "Item Group", "x" * 141):
            self.assertEqual(status("IG_NAME_VALID", {"item_group_name": bad}), c.FAIL, bad)

    def test_duplicates(self):
        data = FakeData(_groups("Face Sunscreen", "Wax"))
        self.assertEqual(status("IG_NAME_NOT_DUPLICATE", {"item_group_name": "Hair Oil"}, data), c.PASS)
        result = run("IG_NAME_NOT_DUPLICATE", {"item_group_name": "face sunscreens"}, data)
        self.assertEqual(result["status"], c.FAIL)
        self.assertEqual(result["details"]["similar"][0]["name"], "Face Sunscreen")
        self.assertEqual(status("IG_COMMIT_NAME_NOT_DUPLICATE", {"item_group_name": "WAX"}, data), c.FAIL)

    def test_detection_disabled_keeps_exact_check(self):
        data = FakeData(_groups("Face Sunscreen"))
        override = {"similarity_threshold": 80, "detection_enabled": 0}
        self.assertEqual(status("IG_NAME_NOT_DUPLICATE", {"item_group_name": "Face Sunscreens"}, data, override=override), c.PASS)
        self.assertEqual(status("IG_NAME_NOT_DUPLICATE", {"item_group_name": "face sunscreen"}, data, override=override), c.FAIL)

    def test_incomplete_paging_is_an_error(self):
        data = FakeData(_groups("A"))
        data.count_records = lambda doctype, filters=(): 5
        context = _context("IG_NAME_NOT_DUPLICATE", {"item_group_name": "B"}, data)
        with self.assertRaises(RuleDataError):
            masters.tree_name_not_duplicate(context)


# ---------------------------------------------------------------------- Item


def _item_data():
    return FakeData(
        {"Item": [
            {"name": "MPL1", "item_name": "Rose Water", "brand": "Boond", "custom_ean": "8809695677250", "variant_of": None,
             "custom_mrp": 999, "item_group": "RoseWater", "is_stock_item": 1, "has_variants": 0, "custom_fulfilled_by": "Brand"},
            {"name": "TPL", "item_name": "Tee", "brand": "B", "custom_ean": "4006381333931", "variant_of": None, "has_variants": 1},
            {"name": "VAR1", "item_name": "Tee Red", "brand": "B", "custom_ean": "4006381333931", "variant_of": "TPL", "has_variants": 0},
            {"name": "BADEAN", "item_name": "Bad", "custom_ean": "No EAN", "is_stock_item": 1, "item_group": "G"},
        ]},
        {
            "Item Supplier": [{"parent": "MPL1", "parentfield": "supplier_items", "supplier": "Sup A", "supplier_part_no": "SKU1", "custom_default_supplier": 1}],
            "Item Customer Detail": [{"parent": "MPL1", "parentfield": "customer_items", "customer_name": "Cust A", "ref_code": "R1"}],
            "Item Variant Attribute": [{"parent": "TPL", "attribute": "Colour"}],
            "Prohibited Words": [{"parent": "Prohibited Words in Item Name", "word": "Fake"}],
        },
    )


class TestItem(unittest.TestCase):
    def setUp(self):
        self.data = _item_data()

    def test_ean_mandatory(self):
        self.assertEqual(status("IT_EAN_MANDATORY", {"item_group": "G"}, self.data), c.NEEDS_INPUT)
        self.assertEqual(status("IT_EAN_MANDATORY", {"item_group": "G", "custom_ean": "1"}, self.data), c.PASS)
        for payload in ({"item_group": "Service Items"}, {"item_group": "G", "has_variants": 1}, {"item_group": "G", "is_stock_item": 0}):
            self.assertTrue(run("IT_EAN_MANDATORY", payload, self.data)["details"].get("applicable") is False, payload)
        self.assertEqual(status("IT_EAN_MANDATORY", {"name": "MPL1", "custom_ean": ""}, self.data, operation="Update"), c.NEEDS_INPUT)

    def test_ean_format(self):
        self.assertTrue(masters.ean_check_digit_ok("8809695677250"))
        self.assertEqual(status("IT_EAN_FORMAT", {"custom_ean": "8809695677250"}), c.PASS)
        self.assertEqual(status("IT_EAN_FORMAT", {"custom_ean": "96385074"}), c.PASS)
        for bad in ("8809695677251", "12345", "880969567725A"):
            self.assertEqual(status("IT_EAN_FORMAT", {"custom_ean": bad}), c.FAIL, bad)
        self.assertEqual(status("IT_EAN_FORMAT", {"custom_ean": "12345"}, override={"enable_ean_validation": 0}), c.PASS)
        result = run("IT_EAN_FORMAT", {"name": "BADEAN", "description": "x"}, self.data, operation="Update")
        self.assertEqual(result["status"], c.FAIL)
        self.assertIn("stored EAN", result["message"])

    def test_ean_unique_with_variant_exemptions(self):
        self.assertEqual(status("IT_EAN_UNIQUE", {"custom_ean": "8809695677250"}, self.data), c.FAIL)
        self.assertEqual(status("IT_EAN_UNIQUE", {"custom_ean": "4006381333931", "variant_of": "TPL"}, self.data), c.PASS)
        self.assertEqual(status("IT_EAN_UNIQUE", {"name": "TPL", "item_name": "x"}, self.data, operation="Update"), c.PASS)
        self.assertEqual(status("IT_EAN_UNIQUE", {"name": "MPL1", "item_name": "x"}, self.data, operation="Update"), c.PASS)
        self.assertEqual(status("IT_COMMIT_EAN_UNIQUE", {"custom_ean": "4006381333931"}, self.data), c.FAIL)

    def test_brand_name_unique(self):
        self.assertEqual(status("IT_BRAND_NAME_UNIQUE", {"brand": "Boond", "item_name": "rose  water"}, self.data), c.FAIL)
        self.assertEqual(status("IT_BRAND_NAME_UNIQUE", {"brand": "Other", "item_name": "Rose Water"}, self.data), c.PASS)
        self.assertEqual(status("IT_BRAND_NAME_UNIQUE", {"name": "MPL1", "custom_mrp": 1}, self.data, operation="Update"), c.PASS)

    def test_prohibited_words(self):
        self.assertEqual(status("IT_PROHIBITED_WORDS", {"item_name": "Not-FAKE cream"}, self.data), c.FAIL)
        self.assertEqual(status("IT_PROHIBITED_WORDS", {"item_name": "Fakers cream"}, self.data), c.PASS)
        self.data.unreadable = {"Prohibited Words"}
        self.assertEqual(status("IT_PROHIBITED_WORDS", {"item_name": "Fake"}, self.data), c.WARNING)

    def test_supplier_rows(self):
        ok = {"supplier_items": [{"supplier": "Sup B", "supplier_part_no": "SKU1"}]}
        self.assertEqual(status("IT_SUPPLIER_ROWS_VALID", ok, self.data), c.PASS)
        cases = [
            {"supplier_items": [{"supplier": "Sup A", "supplier_part_no": "SKU1"}]},
            {"supplier_items": [{"supplier": "Sup B"}, {"supplier": "Sup B"}]},
            {"supplier_items": [{"supplier": "Sup B", "custom_default_supplier": 1}, {"supplier": "Sup C", "custom_default_supplier": 1}]},
        ]
        for payload in cases:
            self.assertEqual(status("IT_SUPPLIER_ROWS_VALID", payload, self.data), c.FAIL, payload)
        self.assertEqual(status("IT_SUPPLIER_ROWS_VALID", {"supplier_items": [{"supplier": "Sup A", "supplier_part_no": "0"}]}, self.data), c.PASS)
        # Update without the table re-checks the stored rows; the item's own rows do not clash.
        self.assertEqual(status("IT_SUPPLIER_ROWS_VALID", {"name": "MPL1", "item_name": "x"}, self.data, operation="Update"), c.PASS)

    def test_customer_rows(self):
        self.assertEqual(status("IT_CUSTOMER_ROWS_VALID", {"customer_items": [{"customer_name": "Cust A", "ref_code": "R1"}]}, self.data), c.FAIL)
        self.assertEqual(status("IT_CUSTOMER_ROWS_VALID", {"customer_items": [{"customer_name": "Cust B", "ref_code": "R1"}]}, self.data), c.PASS)
        self.assertEqual(status("IT_CUSTOMER_ROWS_VALID", {"customer_items": [{"customer_name": "Cust B"}, {"customer_name": "Cust B"}]}, self.data), c.FAIL)
        self.assertEqual(status("IT_CUSTOMER_ROWS_VALID", {"customer_items": [{"customer_name": "Cust A", "ref_code": "0"}]}, self.data), c.PASS)

    def test_variant(self):
        self.assertEqual(status("IT_VARIANT_VALID", {"variant_of": "TPL", "attributes": [{"attribute": "Colour"}]}, self.data), c.PASS)
        self.assertEqual(status("IT_VARIANT_VALID", {"variant_of": "TPL", "attributes": [{"attribute": "Size"}]}, self.data), c.FAIL)
        self.assertEqual(status("IT_VARIANT_VALID", {"variant_of": "VAR1"}, self.data), c.FAIL)
        self.assertEqual(status("IT_VARIANT_VALID", {"variant_of": "MPL1"}, self.data), c.FAIL)
        self.assertEqual(status("IT_VARIANT_VALID", {"variant_of": "Nope"}, self.data), c.FAIL)

    def test_brand_fulfilment(self):
        self.assertEqual(status("IT_BRAND_FULFILMENT", {"custom_fulfilled_by": "Brand"}, self.data), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IT_BRAND_FULFILMENT", {"custom_fulfilled_by": "Brand", "supplier_items": [{"supplier": "S"}]}, self.data), c.PASS)
        self.assertEqual(status("IT_BRAND_FULFILMENT", {"custom_fulfilled_by": "Brand"}, self.data,
                                confirmations={"brand_item_without_supplier_acknowledged"}), c.PASS)
        self.assertEqual(status("IT_BRAND_FULFILMENT", {"name": "MPL1", "description": "x"}, self.data, operation="Update"), c.PASS)  # not triggered
        self.assertEqual(status("IT_BRAND_FULFILMENT", {"name": "MPL1", "supplier_items": []}, self.data, operation="Update"), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IT_BRAND_FULFILMENT", {"name": "MPL1", "custom_fulfilled_by": "Brand"}, self.data, operation="Update"), c.PASS)

    def test_mrp_not_edited(self):
        self.assertEqual(status("IT_MRP_NOT_DIRECT_EDIT", {"name": "MPL1", "custom_mrp": 1099}, self.data), c.FAIL)
        self.assertEqual(status("IT_MRP_NOT_DIRECT_EDIT", {"name": "MPL1", "custom_mrp": 999}, self.data), c.PASS)
        self.assertEqual(status("IT_MRP_NOT_DIRECT_EDIT", {"name": "MPL1", "item_name": "x"}, self.data), c.PASS)
        self.assertEqual(status("IT_MRP_NOT_DIRECT_EDIT", {"name": "MPL1", "custom_mrp": 1099}, self.data, override={"allow_mrp_edit": 1}), c.PASS)

    def test_forbidden_fields(self):
        for field in ("name", "item_code", "custom_supplier_skus", "custom_cs_cart_product_code", "__confirmed_duplicate"):
            self.assertEqual(status("IT_FORBIDDEN_PAYLOAD_FIELDS", {"item_name": "X", field: "v"}), c.FAIL, field)
        self.assertEqual(status("IT_UPDATE_FORBIDDEN_PAYLOAD_FIELDS", {"name": "MPL1", "item_name": "X"}), c.PASS)


# --------------------------------------------------------------- Item Price


def _price_data():
    return FakeData(
        {
            "Item": [{"name": "MPL1", "has_variants": 0, "disabled": 0, "stock_uom": "Pcs", "custom_mrp": 2499},
                     {"name": "TPL", "has_variants": 1, "disabled": 0, "stock_uom": "Pcs"}],
            "Price List": [{"name": "Oshea", "buying": 1, "selling": 0, "currency": "INR", "enabled": 1},
                           {"name": "Zepto", "buying": 1, "selling": 0, "currency": "INR", "enabled": 1},
                           {"name": "Free", "buying": 1, "selling": 0, "currency": "INR", "enabled": 1},
                           {"name": "Retail", "buying": 0, "selling": 1, "currency": "INR", "enabled": 1},
                           {"name": "USD List", "buying": 1, "selling": 0, "currency": "USD", "enabled": 1}],
            "Supplier": [{"name": "Oshea Herbals", "default_price_list": "Oshea"},
                         {"name": "Z1", "default_price_list": "Zepto"}, {"name": "Z2", "default_price_list": "Zepto"}],
            "Item Price": [{"name": "IP1", "item_code": "MPL1", "price_list": "Oshea", "uom": "Pcs", "valid_from": "2026-11-01",
                            "valid_upto": None, "customer": None, "batch_no": None, "packing_unit": 0, "workflow_state": "Approved",
                            "custom_disable": 0, "price_list_rate": 1500, "custom_buying_price": 2499, "buying": 1, "selling": 0,
                            "currency": "INR", "supplier": "Oshea Herbals", "custom_conversion_rate": 1,
                            "custom_price_list_ratecompany_currency": 1500}],
        },
        {"UOM Conversion Detail": [{"parent": "MPL1", "uom": "Pcs"}]},
    )


_PRICE = {"item_code": "MPL1", "price_list": "Oshea", "uom": "Pcs", "price_list_rate": 1400, "custom_buying_price": 2499,
          "valid_from": "2026-12-01"}


class TestItemPrice(unittest.TestCase):
    def setUp(self):
        self.data = _price_data()

    def test_item_valid(self):
        self.assertEqual(status("IP_ITEM_VALID", _PRICE, self.data), c.PASS)
        self.assertEqual(status("IP_ITEM_VALID", {**_PRICE, "item_code": "TPL"}, self.data), c.FAIL)
        self.assertEqual(status("IP_ITEM_VALID", {**_PRICE, "uom": "Box"}, self.data), c.FAIL)
        self.assertEqual(status("IP_ITEM_VALID", {**_PRICE, "uom": None}, self.data), c.NEEDS_INPUT)
        self.assertEqual(status("IP_ITEM_VALID", {**_PRICE, "item_code": "Nope"}, self.data), c.FAIL)
        self.assertEqual(status("IP_ITEM_VALID", {"name": "IP1", "price_list_rate": 1}, self.data, operation="Update"), c.PASS)

    def test_dates_on_merged_record(self):
        self.assertEqual(status("IP_VALIDITY_RANGE", {**_PRICE, "valid_upto": "2026-11-30"}, self.data), c.FAIL)
        self.assertEqual(status("IP_VALIDITY_RANGE", {"valid_upto": "2026-11-30"}, self.data), c.FAIL)  # valid_from defaults to today
        self.assertEqual(status("IP_VALIDITY_RANGE", {"name": "IP1", "valid_upto": "2026-10-01"}, self.data, operation="Update"), c.FAIL)
        self.assertEqual(status("IP_VALIDITY_RANGE", {"name": "IP1", "valid_upto": "2026-12-31"}, self.data, operation="Update"), c.PASS)

    def test_overlap_and_duplicate(self):
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", _PRICE, self.data), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", _PRICE, self.data, confirmations={"item_price_overlap_acknowledged"}), c.PASS)
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", {**_PRICE, "valid_from": "2026-11-01"}, self.data), c.FAIL)
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", {**_PRICE, "uom": "Box"}, self.data), c.PASS)
        self.data.records["Item Price"][0]["workflow_state"] = "Rejected"
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", _PRICE, self.data), c.PASS)

    def test_overlap_on_update_triggers(self):
        self.data.records["Item Price"].append({**self.data.records["Item Price"][0], "name": "IP2", "valid_from": "2026-12-05", "workflow_state": "Pending"})
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", {"name": "IP2", "note": "x"}, self.data, operation="Update"), c.PASS)
        self.assertEqual(status("IP_NO_DUPLICATE_OR_OVERLAP", {"name": "IP2"}, self.data, operation="Update",
                                options={"workflow_action": "Approve"}), c.NEEDS_CONFIRMATION)

    def test_supplier_mapping(self):
        result = run("IP_SUPPLIER_MAPPING", _PRICE, self.data)
        self.assertEqual((result["status"], result["details"]["suppliers"]), (c.PASS, ["Oshea Herbals"]))
        self.assertEqual(status("IP_SUPPLIER_MAPPING", {**_PRICE, "price_list": "Zepto"}, self.data), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IP_SUPPLIER_MAPPING", {**_PRICE, "price_list": "Free"}, self.data), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IP_SUPPLIER_MAPPING", {**_PRICE, "price_list": "Retail"}, self.data), c.PASS)

    def test_currency(self):
        self.assertEqual(status("IP_FOREIGN_CURRENCY", _PRICE, self.data), c.PASS)
        self.assertEqual(status("IP_FOREIGN_CURRENCY", {**_PRICE, "price_list": "USD List"}, self.data), c.NEEDS_CONFIRMATION)

    def test_margin(self):
        self.assertEqual(status("IP_MARGIN_REVIEW", _PRICE, self.data), c.PASS)
        self.assertEqual(status("IP_MARGIN_REVIEW", {**_PRICE, "price_list_rate": 3000}, self.data), c.NEEDS_CONFIRMATION)
        override = {"company_currency": "INR", "min_margin": 50}
        self.assertEqual(status("IP_MARGIN_REVIEW", _PRICE, self.data, override=override), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IP_MARGIN_REVIEW", {**_PRICE, "price_list": "USD List", "price_list_rate": 9999}, self.data), c.PASS)
        self.assertEqual(status("IP_MARGIN_REVIEW", {**_PRICE, "custom_buying_price": None}, self.data), c.PASS)

    def test_amounts_and_discount(self):
        self.assertEqual(status("IP_AMOUNTS_VALID", {**_PRICE, "price_list_rate": 0}), c.FAIL)
        self.assertEqual(status("IP_AMOUNTS_VALID", {**_PRICE, "custom_discount_percentage": 120}), c.FAIL)
        self.assertEqual(status("IP_DISCOUNT_ON_VALID", {"custom_discount_on": "Cost"}), c.FAIL)
        self.assertEqual(status("IP_DISCOUNT_ON_VALID", {"custom_discount_on": "MRP"}), c.PASS)

    def test_forbidden(self):
        for field in ("supplier", "workflow_state", "custom_margin", "currency", "buying", "name"):
            self.assertEqual(status("IP_FORBIDDEN_PAYLOAD_FIELDS", {**_PRICE, field: "x"}), c.FAIL, field)
        self.assertEqual(status("IP_UPDATE_FORBIDDEN_PAYLOAD_FIELDS", {"name": "IP1", "price_list_rate": 1}), c.PASS)

    def test_workflow_action_without_docstatus(self):
        data = self.data
        data.records["Item Price"].append({"name": "IP3", "workflow_state": "Draft"})
        data.available_fields = lambda doctype: {"workflow_state", "price_list_rate"}  # no docstatus, like Item Price
        data.roles = {"Purchase User"}
        self.assertEqual(status("IP_UPDATE_ACTION_ALLOWED", {"name": "IP3"}, data, options={"workflow_action": "Submit"}), c.PASS)
        self.assertEqual(status("IP_UPDATE_ACTION_ALLOWED", {"name": "IP3"}, data, options={"workflow_action": "Approve"}), c.FAIL)
        self.assertEqual(status("IP_UPDATE_ACTION_ALLOWED", {"name": "IP3", "price_list_rate": 1}, data), c.PASS)
        self.assertEqual(status("IP_UPDATE_ACTION_ALLOWED", {"name": "IP1"}, data, options={"workflow_action": "Approve"}), c.FAIL)

    def test_approved_immutable(self):
        self.assertEqual(status("IP_UPDATE_APPROVED_IMMUTABLE", {"name": "IP1", "price_list_rate": 1300}, self.data), c.FAIL)
        self.assertEqual(status("IP_UPDATE_APPROVED_IMMUTABLE", {"name": "IP1", "price_list_rate": 1500}, self.data), c.PASS)
        self.assertEqual(status("IP_UPDATE_APPROVED_IMMUTABLE", {"name": "IP1", "valid_upto": "2026-12-31"}, self.data), c.PASS)
        self.data.records["Item Price"][0]["workflow_state"] = "Draft"
        self.assertEqual(status("IP_UPDATE_APPROVED_IMMUTABLE", {"name": "IP1", "price_list_rate": 1300}, self.data), c.PASS)

    def test_computed_readback(self):
        self.data.roles = {"Purchase Manager"}
        self.assertEqual(status("IP_POST_COMPUTED_FIELDS", _PRICE, self.data, execution_result={"name": "IP1"}), c.PASS)
        self.data.roles = set()
        self.assertEqual(status("IP_POST_COMPUTED_FIELDS", _PRICE, self.data, execution_result={"name": "IP1"}), c.FAIL)
        self.assertEqual(status("IP_POST_COMPUTED_FIELDS", {"name": "IP1"}, self.data, operation="Update"), c.PASS)
        self.data.records["Item Price"][0]["supplier"] = None
        self.assertEqual(status("IP_POST_COMPUTED_FIELDS", {"name": "IP1"}, self.data, operation="Update"), c.FAIL)
        self.assertEqual(status("IP_POST_COMPUTED_FIELDS", _PRICE, self.data, execution_result={"name": "Gone"}), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IP_POST_COMPUTED_FIELDS", _PRICE, self.data), c.NEEDS_INPUT)


# ------------------------------------------------------------------ Item MRP


def _mrp_data():
    return FakeData({
        "Item": [{"name": "MPL1", "custom_mrp": 2499, "disabled": 0}],
        "Item MRP": [{"name": "MRP-1", "item_code": "MPL1", "new_mrp": 2599, "old_mrp": 2499, "effective_from": "2026-12-05",
                      "status": "Pending", "docstatus": 0},
                     {"name": "MRP-2", "item_code": "MPL1", "new_mrp": 2699, "old_mrp": 2499, "effective_from": "2026-11-30",
                      "status": "Pending", "docstatus": 0}],
        "Item Price": [{"name": "IP1", "item_code": "MPL1", "custom_buying_price": 2499, "valid_upto": None},
                       {"name": "IP0", "item_code": "MPL1", "custom_buying_price": 2499, "valid_upto": "2026-01-01"}],
    })


class TestItemMrp(unittest.TestCase):
    def setUp(self):
        self.data = _mrp_data()

    def test_new_value(self):
        self.assertEqual(status("IM_NEW_MRP_VALID", {"item_code": "MPL1", "new_mrp": 2599}, self.data), c.PASS)
        self.assertEqual(status("IM_NEW_MRP_VALID", {"item_code": "MPL1", "new_mrp": 2499}, self.data), c.FAIL)
        self.assertEqual(status("IM_NEW_MRP_VALID", {"item_code": "MPL1", "new_mrp": 0}, self.data), c.FAIL)
        self.assertEqual(status("IM_NEW_MRP_VALID", {"item_code": "MPL1"}, self.data), c.NEEDS_INPUT)
        self.assertEqual(status("IM_NEW_MRP_VALID", {"name": "MRP-1"}, self.data, operation="Submit"), c.PASS)

    def test_duplicate_schedule(self):
        self.assertEqual(status("IM_NO_DUPLICATE_SCHEDULE", {"item_code": "MPL1", "effective_from": "2026-12-05"}, self.data), c.FAIL)
        self.assertEqual(status("IM_NO_DUPLICATE_SCHEDULE", {"item_code": "MPL1", "effective_from": "2026-12-06"}, self.data), c.PASS)

    def test_submit_effect(self):
        self.assertEqual(status("IM_SUBMIT_IMMEDIATE_EFFECT", {"name": "MRP-1"}, self.data), c.PASS)
        result = run("IM_SUBMIT_IMMEDIATE_EFFECT", {"name": "MRP-2"}, self.data)
        self.assertEqual(result["status"], c.NEEDS_CONFIRMATION)
        self.assertEqual(result["details"]["item_prices_ended"], ["IP1"])
        self.assertEqual(status("IM_SUBMIT_IMMEDIATE_EFFECT", {"name": "MRP-2"}, self.data,
                                confirmations={"item_mrp_immediate_apply_acknowledged"}), c.PASS)

    def test_readbacks(self):
        payload = {"item_code": "MPL1", "new_mrp": 2599, "effective_from": "2026-12-05"}
        self.assertEqual(status("IM_POST_CREATION_READBACK", payload, self.data, execution_result={"name": "MRP-1"}), c.PASS)
        self.data.records["Item MRP"][0]["old_mrp"] = 0
        self.assertEqual(status("IM_POST_CREATION_READBACK", payload, self.data, execution_result={"name": "MRP-1"}), c.FAIL)
        self.data.records["Item MRP"][0].update(docstatus=1)
        self.assertEqual(status("IM_SUBMIT_READBACK", {"name": "MRP-1"}, self.data), c.PASS)
        self.data.records["Item MRP"][1].update(docstatus=1, status="Pending")
        self.assertEqual(status("IM_SUBMIT_READBACK", {"name": "MRP-2"}, self.data), c.FAIL)
        self.data.records["Item MRP"][1]["status"] = "Applied"
        self.data.records["Item"][0]["custom_mrp"] = 2699
        self.assertEqual(status("IM_SUBMIT_READBACK", {"name": "MRP-2"}, self.data), c.PASS)
        self.assertEqual(status("IM_SUBMIT_READBACK", {"name": "Gone"}, self.data), c.NEEDS_CONFIRMATION)

    def test_forbidden_and_explicit(self):
        self.assertEqual(status("IM_FORBIDDEN_PAYLOAD_FIELDS", {"item_code": "MPL1", "old_mrp": 1}), c.FAIL)
        self.assertEqual(status("IM_FORBIDDEN_PAYLOAD_FIELDS", {"item_code": "MPL1"}, options={"submit": True}), c.FAIL)
        self.assertEqual(status("IM_SUBMIT_EXPLICIT", {"name": "MRP-1"}), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("IM_SUBMIT_EXPLICIT", {"name": "MRP-1"}, confirmations={"item_mrp_submit_instructed"}), c.PASS)


# -------------------------------------------------------- Customer / Supplier


GSTIN = "29ABBCA0241N1ZP"


def _party_data():
    return FakeData({
        "Customer": [{"name": "Apollo BLR", "customer_name": "Apollo BLR", "pan": "ABBCA0241N", "gstin": GSTIN,
                      "territory": None, "custom_type": "B2B", "gst_category": "Registered Regular", "disabled": 0}],
        "Supplier": [{"name": "3AM", "supplier_name": "3AM", "pan": "AAIFL3580G", "gstin": "36AAIFL3580G1Z7", "country": "India",
                      "custom_type": "B2B", "is_transporter": 0, "gst_transporter_id": None, "supplier_group": None, "disabled": 0}],
    })


class TestParties(unittest.TestCase):
    def setUp(self):
        self.data = _party_data()

    def test_gstin(self):
        self.assertTrue(masters.gstin_check_digit_ok(GSTIN))
        self.assertEqual(status("CU_GSTIN_VALID", {"gstin": GSTIN, "gst_category": "Registered Regular"}), c.PASS)
        self.assertEqual(status("CU_GSTIN_VALID", {"gstin": GSTIN[:-1] + "Q", "gst_category": "Registered Regular"}), c.FAIL)
        self.assertEqual(status("CU_GSTIN_VALID", {"gstin": "29ABBCA0241N1Z", "gst_category": "Registered Regular"}), c.FAIL)
        self.assertEqual(status("CU_GSTIN_VALID", {"gstin": GSTIN, "gst_category": "Unregistered"}), c.FAIL)
        self.assertEqual(status("CU_GSTIN_VALID", {"gst_category": "Registered Regular"}), c.FAIL)
        self.assertEqual(status("CU_GSTIN_VALID", {"gst_category": "Overseas"}), c.PASS)
        self.assertEqual(status("CU_GSTIN_VALID", {"name": "Apollo BLR", "custom_alias": "x"}, self.data, operation="Update"), c.PASS)

    def test_pan(self):
        self.assertEqual(status("CU_PAN_REQUIRED", {"gstin": GSTIN, "pan": "AAAAA1111A"}), c.FAIL)
        self.assertEqual(status("CU_PAN_REQUIRED", {"pan": "abc"}), c.FAIL)
        self.assertEqual(status("CU_PAN_REQUIRED", {"territory": "India", "custom_type": "B2B"}), c.NEEDS_INPUT)
        self.assertEqual(status("CU_PAN_REQUIRED", {"territory": "India", "custom_type": "B2C"}), c.PASS)
        self.assertEqual(status("CU_PAN_REQUIRED", {"territory": "India", "custom_type": "B2B", "gstin": GSTIN}), c.PASS)
        self.assertEqual(status("CU_PAN_REQUIRED", {"custom_type": "B2B"}), c.PASS)  # territory not India
        self.assertEqual(status("SU_PAN_REQUIRED", {"country": "India"}), c.NEEDS_INPUT)
        self.assertEqual(status("SU_PAN_REQUIRED", {"country": "India", "gst_transporter_id": "29ABBCA0241N1ZP"}), c.PASS)
        self.assertEqual(status("SU_PAN_REQUIRED", {"country": "India", "pan": "AAAAA1111A", "gst_transporter_id": GSTIN}), c.FAIL)
        self.assertEqual(status("SU_PAN_REQUIRED", {"country": "Korea"}), c.PASS)

    def test_pan_unique(self):
        self.assertEqual(status("CU_PAN_UNIQUE", {"gstin": "33ABBCA0241N1Z0"}, self.data), c.FAIL)
        self.assertEqual(status("CU_PAN_UNIQUE", {"pan": "ZZZZZ9999Z"}, self.data), c.PASS)
        self.assertEqual(status("CU_PAN_UNIQUE", {"name": "Apollo BLR", "custom_alias": "x"}, self.data, operation="Update"), c.PASS)
        self.assertEqual(status("SU_COMMIT_PAN_UNIQUE", {"pan": "aaifl3580g"}, self.data), c.FAIL)
        self.assertEqual(status("CU_PAN_UNIQUE", {}, self.data), c.PASS)

    def test_transporter(self):
        self.assertEqual(status("SU_TRANSPORTER_RULES", {"is_transporter": 1}), c.NEEDS_INPUT)
        self.assertEqual(status("SU_TRANSPORTER_RULES", {"is_transporter": 1, "gstin": GSTIN}), c.PASS)
        self.assertEqual(status("SU_TRANSPORTER_RULES", {"is_transporter": 1, "gst_transporter_id": "123"}), c.FAIL)
        self.assertEqual(status("SU_TRANSPORTER_RULES", {"is_transporter": 1, "gstin": GSTIN, "supplier_group": "Local"}), c.FAIL)
        self.assertEqual(status("SU_TRANSPORTER_RULES", {"is_transporter": 1, "gstin": GSTIN, "gst_transporter_id": "29AAAAA1111A1ZP"}), c.FAIL)
        self.assertEqual(status("SU_TRANSPORTER_RULES", {"supplier_group": "Local"}), c.PASS)

    def test_name_duplicate_and_flags(self):
        self.assertEqual(status("CU_NAME_NOT_DUPLICATE", {"customer_name": "apollo blr"}, self.data), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("SU_NAME_NOT_DUPLICATE", {"supplier_name": "3AM"}, self.data), c.FAIL)
        self.assertEqual(status("CU_INTERNAL_PARTY_STOP", {"is_internal_customer": 1}), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("CU_PRICE_LIST_SET", {}), c.NEEDS_CONFIRMATION)
        self.assertEqual(status("SU_CONTACT_EMAIL", {}), c.WARNING)
        self.assertEqual(status("CU_UPDATE_TARGET_READABLE", {"name": "Apollo BLR"}, self.data), c.PASS)
        self.assertEqual(status("CU_FORBIDDEN_PAYLOAD_FIELDS", {"customer_name": "X", "naming_series": "C-"}), c.FAIL)


# ------------------------------------------------------------------ Warehouse


def _wh_data():
    return FakeData({"Warehouse": [
        {"name": "All Warehouses - DPL", "is_group": 1, "company": "DPL", "lft": 1, "rgt": 20, "custom_warehouse_suffix": "DPL", "disabled": 0},
        {"name": "Zone", "is_group": 1, "company": "DPL", "lft": 2, "rgt": 9, "custom_warehouse_suffix": None, "disabled": 0,
         "parent_warehouse": "All Warehouses - DPL"},
        {"name": "Store", "is_group": 1, "company": "DPL", "lft": 10, "rgt": 15, "custom_warehouse_suffix": "STR", "disabled": 0,
         "parent_warehouse": "All Warehouses - DPL"},
        {"name": "Dock - DPL", "is_group": 0, "company": "DPL", "lft": 3, "rgt": 4, "parent_warehouse": "Zone", "custom_is_qc_warehouse": 1},
        {"name": "Bin", "is_group": 0, "company": "Other", "lft": 5, "rgt": 6, "parent_warehouse": "Zone"},
    ]})


class TestWarehouse(unittest.TestCase):
    def setUp(self):
        self.data = _wh_data()

    def test_parent_and_name(self):
        result = run("WH_PARENT_VALID", {"warehouse_name": "Rack 1", "parent_warehouse": "Zone", "company": "DPL"}, self.data)
        self.assertEqual((result["status"], result["details"]["expected_name"]), (c.PASS, "Rack 1 - DPL"))
        result = run("WH_PARENT_VALID", {"warehouse_name": "Rack 1", "parent_warehouse": "Store", "company": "DPL"}, self.data)
        self.assertEqual(result["details"]["expected_name"], "Rack 1 - STR")
        self.assertEqual(status("WH_PARENT_VALID", {"warehouse_name": "Dock", "parent_warehouse": "Zone", "company": "DPL"}, self.data), c.FAIL)
        self.assertEqual(status("WH_PARENT_VALID", {"warehouse_name": "X", "parent_warehouse": "Bin", "company": "DPL"}, self.data), c.FAIL)
        self.assertEqual(status("WH_PARENT_VALID", {"warehouse_name": "X", "parent_warehouse": "Zone", "company": "Other"}, self.data), c.FAIL)
        self.assertEqual(status("WH_PARENT_VALID", {"warehouse_name": "X", "parent_warehouse": "Nope"}, self.data), c.FAIL)
        self.assertEqual(status("WH_COMMIT_PARENT_VALID", {"warehouse_name": "X"}, self.data), c.NEEDS_INPUT)

    def test_flags(self):
        self.assertEqual(status("WH_FLAGS_CONSISTENT", {"parent_warehouse": "Zone"}, self.data), c.PASS)
        self.assertEqual(status("WH_FLAGS_CONSISTENT", {"parent_warehouse": "Zone", "custom_is_qc_warehouse": 1}, self.data), c.FAIL)
        self.assertEqual(status("WH_FLAGS_CONSISTENT", {"parent_warehouse": "Store", "custom_is_qc_warehouse": 1}, self.data), c.PASS)
        self.assertEqual(status("WH_FLAGS_CONSISTENT", {"parent_warehouse": "Store", "custom_is_qc_warehouse": 1, "is_rejected_warehouse": 1}, self.data), c.FAIL)

    def test_name_readback(self):
        payload = {"warehouse_name": "Rack 1", "parent_warehouse": "Zone"}
        self.assertEqual(status("WH_POST_NAME_DERIVED", payload, self.data, execution_result={"name": "Rack 1 - DPL"}), c.PASS)
        self.assertEqual(status("WH_POST_NAME_DERIVED", payload, self.data, execution_result={"name": "Rack 1"}), c.FAIL)
        self.assertEqual(status("WH_POST_NAME_DERIVED", payload, self.data), c.NEEDS_INPUT)
        self.assertEqual(status("WH_FORBIDDEN_PAYLOAD_FIELDS", {**payload, "name": "x"}), c.FAIL)


if __name__ == "__main__":
    unittest.main()
