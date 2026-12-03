"""Business Rule Sets for master data: Item Price, Item MRP, Item, Customer, Supplier,
Warehouse and the Item / Customer / Supplier Group trees.

Derived from the kindlife_app hooks (``custom_scripts/item.py``, ``item_price.py``,
``customer.py``, ``supplier.py``, ``warehouse.py``, ``doctype/item_mrp``,
``utils/validation_hooks.py``), ERPNext (``ItemPrice``, ``Customer.autoname``,
``Supplier.autoname``) and india_compliance (``overrides/party.py``, ``supplier.py``).
See ``evaluators/masters.py`` for the evidence of each check.

Every set has rules in all three stages. Create sets check permission, links, duplicates,
forbidden fields and read the record back; Update sets check the target, write
permission, the changed fields on the record as it will be saved, forbidden fields and
read back. Site values (Kindlife Settings, company currency) are in the overrides.
"""

from typing import Any

from erp_intelligence.services.business_rules.pilots import common
from erp_intelligence.services.business_rules.pilots.common import COMMIT, POST, PRE, WARNING, rule

# Values read from erp.localhost (Kindlife Settings, global default currency). Re-read
# them on another site before enabling the sets there.
SITE: dict[str, Any] = {
    "similarity_threshold": 80,
    "detection_enabled": {"Item Group": 1, "Customer Group": 1, "Supplier Group": 1},
    "enable_ean_validation": 1,
    "allow_mrp_edit": 0,
    "company_currency": "INR",
}

_SERVER = [*common.SERVER_FIELDS]
_CHILD_SERVER = ["name", "parent", "parenttype", "parentfield", "idx", "docstatus", "owner", "creation", "modified", "modified_by"]


# Header fields Frappe's User Permissions and permission hooks look at (links and the
# custom_type channel). On Update/Submit they are read from the stored record.
_PERMISSION_FIELDS = {
    "Item Price": ["item_code", "price_list", "customer", "supplier", "brand"],
    "Item MRP": ["item_code"],
    "Item": ["item_group", "brand", "custom_type", "variant_of"],
    "Customer": ["customer_group", "territory", "custom_type", "default_price_list", "custom_parent_customer"],
    "Supplier": ["supplier_group", "country", "custom_type", "default_price_list", "default_currency"],
}


def _user_can(code: str, ptype: str, doctype: str, stage: str = PRE) -> dict[str, Any]:
    return rule(
        code, f"The logged-in user may {ptype} the {doctype}", "Eligibility", stage, "masters.user_can",
        f"Checks {ptype} permission on {doctype} for the session user, then on the document values (stored record "
        "plus changes on an update) so User Permissions apply. The ERP checks again on save.",
        parameters={"ptype": ptype, "doctype": doctype, "permission_fields": _PERMISSION_FIELDS.get(doctype, [])},
    )


def _required(code: str, doctype: str, fields: list[str], **extra) -> dict[str, Any]:
    return rule(
        code, f"{doctype} required fields are present", "Other", PRE, "generic.required_fields",
        f"{', '.join(fields)} must come from the user; the assistant does not guess them.",
        parameters={"fields": fields, "mode": "input", "hint": "", "evidence": None, **extra},
    )


def _links(code: str, doctype: str, links: list[dict[str, Any]]) -> dict[str, Any]:
    return rule(
        code, f"{doctype} links name usable records", "Resolution", PRE, "generic.link_valid",
        "Each sent link names an exact existing record that meets its conditions: "
        + "; ".join(f"{link.get('table', '') + '.' if link.get('table') else ''}{link['field']} -> {link['doctype']}"
                    f"{' ' + str(link['conditions']) if link.get('conditions') else ''}" for link in links) + ".",
        parameters={"links": links, "evidence": None},
    )


def _values(code: str, doctype: str, fields: dict[str, list[str]], required: list[str] | None = None) -> dict[str, Any]:
    return rule(
        code, f"{doctype} select fields hold allowed values", "Eligibility", PRE, "generic.field_values",
        "Allowed values: " + "; ".join(f"{field} in {values}" for field, values in fields.items()) + ".",
        parameters={"fields": fields, "required": required or [], "evidence": None},
    )


def _target(code: str, doctype: str) -> dict[str, Any]:
    # These DocTypes are not submittable, so they have no docstatus field in their metadata.
    return common.state_is(
        code, f"The {doctype} exists and is readable", {"disabled": [0, 1]},
        explanation=f"Only an existing, readable {doctype} can be updated.",
    )


def _readback(code: str, doctype: str, *, expected=None, tables=None, ignore=None, after_action=None) -> dict[str, Any]:
    return common.readback(code, f"{doctype} read-back verification", expected=expected, tables=tables,
                           ignore_fields=ignore, expected_after_action=after_action)


# ================================================================= Item Price

_IP_TRANSITIONS = [
    {"from": "Draft", "action": "Submit", "to": "Pending", "roles": ["Purchase User"]},
    {"from": "Pending", "action": "Approve", "to": "Approved", "roles": ["Purchase Manager"]},
    {"from": "Pending", "action": "Reject", "to": "Rejected", "roles": ["Purchase Manager"]},
]
_IP_FORBIDDEN = [
    *_SERVER, *common.WORKFLOW_FIELDS, "custom_approved_by", "custom_approved_at", "custom_requested_by",
    "custom_conversion_rate", "custom_price_list_ratecompany_currency", "custom_margin", "custom_discount_amount",
    "supplier", "currency", "buying", "selling", "item_name", "item_description", "brand",
]

IP_USER_CAN_CREATE = _user_can("IP_USER_CAN_CREATE", "create", "Item Price")
IP_REQUIRED_FIELDS = _required("IP_REQUIRED_FIELDS", "Item Price", ["item_code", "price_list", "uom", "price_list_rate"])
IP_ITEM_VALID = rule(
    "IP_ITEM_VALID", "Item exists, is not a template, and the UOM is its own", "Eligibility", PRE,
    "masters.item_price_item_valid",
    "The exact Item exists and is enabled, is not a template ('Item Price cannot be created for the template "
    "item'), and the UOM is in the item's UOM table.",
    parameters={"update_triggers": ["item_code", "uom"]},
)
IP_PRICE_LIST_VALID = _links("IP_PRICE_LIST_VALID", "Item Price", [
    {"field": "price_list", "doctype": "Price List", "conditions": {"enabled": 1}},
    {"field": "customer", "doctype": "Customer", "conditions": {"disabled": 0}},
    {"field": "batch_no", "doctype": "Batch"},
])
IP_AMOUNTS_VALID = rule(
    "IP_AMOUNTS_VALID", "Rate, MRP and discount are within limits", "Pricing", PRE, "generic.number_range",
    "price_list_rate above 0, custom_buying_price (MRP) not negative, custom_discount_percentage 0-100.",
    parameters={"checks": [
        {"field": "price_list_rate", "min": 0, "min_exclusive": True},
        {"field": "custom_buying_price", "min": 0},
        {"field": "custom_discount_percentage", "min": 0, "max": 100},
        {"field": "packing_unit", "min": 0},
    ], "evidence": None},
)
IP_DISCOUNT_ON_VALID = _values("IP_DISCOUNT_ON_VALID", "Item Price", {"custom_discount_on": ["MRP", "Selling Price"]})
IP_VALIDITY_RANGE = rule(
    "IP_VALIDITY_RANGE", "valid_from is not after valid_upto", "Dates", PRE, "masters.merged_date_order",
    "ERPNext validate_from_to_dates on the price as it will be saved; valid_from defaults to today.",
    parameters={"pairs": [["valid_from", "valid_upto"]], "default_today": ["valid_from"]},
)
IP_NO_DUPLICATE_OR_OVERLAP = rule(
    "IP_NO_DUPLICATE_OR_OVERLAP", "No duplicate price; overlapping ranges need confirmation", "Duplicate Control",
    PRE, "masters.item_price_overlap",
    "Fails on an exact duplicate (ERPNext refuses it). An overlapping validity range of a live price is saved "
    "by the ERP (the newest valid_from wins once approved), so it needs confirmation. Also runs on Approve.",
    parameters={"excluded_states": ["Rejected"], "confirmation_key": "item_price_overlap_acknowledged",
                "update_triggers": ["item_code", "price_list", "uom", "valid_from", "valid_upto", "customer",
                                    "batch_no", "packing_unit"], "trigger_actions": ["Approve"]},
)
IP_SUPPLIER_MAPPING = rule(
    "IP_SUPPLIER_MAPPING", "Buying price supplier mapping is unambiguous", "Other", PRE,
    "masters.item_price_supplier_mapping",
    "On a buying list the server sets supplier from the Supplier whose default_price_list is this list. None "
    "or several: ask.",
    severity=WARNING,
    parameters={"confirmation_key": "item_price_supplier_mapping_acknowledged", "update_triggers": ["price_list"]},
)
IP_FOREIGN_CURRENCY = rule(
    "IP_FOREIGN_CURRENCY", "Foreign-currency price needs confirmation", "Pricing", PRE, "masters.item_price_currency",
    "A price list in another currency than the company's depends on an exchange-rate lookup that can fail silently.",
    severity=WARNING,
    parameters={"company_currency": None, "confirmation_key": "item_price_foreign_currency_acknowledged",
                "update_triggers": ["price_list"]},
)
IP_MARGIN_REVIEW = rule(
    "IP_MARGIN_REVIEW", "Negative or low margin needs confirmation", "Pricing", PRE, "masters.item_price_margin",
    "custom_margin = (custom_buying_price - company-currency rate) / custom_buying_price * 100. Negative (or below "
    "min_margin when set): ask.",
    severity=WARNING,
    parameters={"company_currency": None, "min_margin": None, "confirmation_key": "item_price_margin_acknowledged",
                "update_triggers": ["price_list_rate", "custom_buying_price", "price_list"]},
)
IP_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "IP_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Item Price fields are rejected", ["name", *_IP_FORBIDDEN], item_tables=[],
)
IP_COMMIT_USER_CAN_CREATE = _user_can("IP_COMMIT_USER_CAN_CREATE", "create", "Item Price", COMMIT)
IP_MANAGER_AUTO_APPROVAL = rule(
    "IP_MANAGER_AUTO_APPROVAL", "A Purchase Manager's new price is approved at once", "Eligibility", COMMIT,
    "masters.role_requires_confirmation",
    "set_wokflow_state (after_insert) moves a price created by a Purchase Manager from Draft to Pending to Approved, "
    "so it is live from valid_from without a second approver. Ask.",
    severity=WARNING,
    parameters={"roles": ["Purchase Manager"], "confirmation_key": "item_price_auto_approval_acknowledged",
                "message": "You hold Purchase Manager, so this price is approved and live immediately after it is "
                           "created, without a separate approval.",
                "else_message": "The price is created as Draft and must be submitted and approved.", "evidence": None},
)
IP_POST_CREATION_READBACK = _readback("IP_POST_CREATION_READBACK", "Item Price")
IP_POST_COMPUTED_FIELDS = rule(
    "IP_POST_COMPUTED_FIELDS", "Item Price computed fields and state are as expected", "Verification", POST,
    "masters.item_price_computed",
    "buying, selling and currency equal the price list's, supplier equals the mapped Supplier, the company-currency "
    "rate is right, and on Create the state is Approved (Purchase Manager) or Draft.",
    parameters={"company_currency": None, "manager_roles": ["Purchase Manager"], "manager_state": "Approved",
                "default_state": "Draft"},
)
IP_UPDATE_ACTION_ALLOWED = rule(
    "IP_UPDATE_ACTION_ALLOWED", "Item Price workflow action is allowed", "Eligibility", PRE,
    "masters.workflow_action_allowed",
    "The action must be one the Item Price Approval workflow offers from the current state, and the user must hold "
    "its role. No action means a plain field edit. (generic.workflow_action_allowed without docstatus, which Item "
    "Price does not have.)",
    parameters={"transitions": _IP_TRANSITIONS, "state_field": "workflow_state", "optional": True, "evidence": None},
)
IP_UPDATE_USER_CAN_WRITE = _user_can("IP_UPDATE_USER_CAN_WRITE", "write", "Item Price")
IP_UPDATE_APPROVED_IMMUTABLE = rule(
    "IP_UPDATE_APPROVED_IMMUTABLE", "An Approved or Rejected price is not re-priced in place", "Eligibility", PRE,
    "masters.item_price_locked",
    "Policy: price fields of an Approved (live) or Rejected (dead end) price are not edited; create a new Item Price "
    "with a new valid_from and end the old one with valid_upto. The ERP itself allows the edit.",
    parameters={"state_field": "workflow_state", "locked_states": ["Approved", "Rejected"], "locked_fields": [
        "item_code", "price_list", "uom", "price_list_rate", "custom_buying_price", "custom_discount_on",
        "custom_discount_percentage", "valid_from", "customer", "batch_no", "packing_unit"]},
)
IP_UPDATE_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "IP_UPDATE_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Item Price fields are rejected on update", _IP_FORBIDDEN,
    item_tables=[], options=["validate_only", "submit"],
)
IP_UPDATE_COMMIT_USER_CAN_WRITE = _user_can("IP_UPDATE_COMMIT_USER_CAN_WRITE", "write", "Item Price", COMMIT)
IP_UPDATE_READBACK = _readback("IP_UPDATE_READBACK", "Item Price", after_action={
    "Submit": {"workflow_state": "Pending"}, "Approve": {"workflow_state": "Approved"},
    "Reject": {"workflow_state": "Rejected"}})

_CURRENCY = {"company_currency": SITE["company_currency"]}

ITEM_PRICE_CREATE = [
    (IP_USER_CAN_CREATE, None), (IP_REQUIRED_FIELDS, None), (IP_ITEM_VALID, None), (IP_PRICE_LIST_VALID, None),
    (IP_AMOUNTS_VALID, None), (IP_DISCOUNT_ON_VALID, None), (IP_VALIDITY_RANGE, None),
    (IP_NO_DUPLICATE_OR_OVERLAP, None), (IP_SUPPLIER_MAPPING, None), (IP_FOREIGN_CURRENCY, _CURRENCY),
    (IP_MARGIN_REVIEW, _CURRENCY), (IP_FORBIDDEN_PAYLOAD_FIELDS, None), (IP_COMMIT_USER_CAN_CREATE, None),
    (IP_MANAGER_AUTO_APPROVAL, None), (IP_POST_CREATION_READBACK, None), (IP_POST_COMPUTED_FIELDS, _CURRENCY),
]
ITEM_PRICE_UPDATE = [
    (IP_UPDATE_ACTION_ALLOWED, None), (IP_UPDATE_USER_CAN_WRITE, None), (IP_UPDATE_APPROVED_IMMUTABLE, None),
    (IP_ITEM_VALID, None), (IP_PRICE_LIST_VALID, None), (IP_AMOUNTS_VALID, None), (IP_DISCOUNT_ON_VALID, None),
    (IP_VALIDITY_RANGE, None), (IP_NO_DUPLICATE_OR_OVERLAP, None), (IP_SUPPLIER_MAPPING, None),
    (IP_FOREIGN_CURRENCY, _CURRENCY), (IP_MARGIN_REVIEW, _CURRENCY), (IP_UPDATE_FORBIDDEN_PAYLOAD_FIELDS, None),
    (IP_UPDATE_COMMIT_USER_CAN_WRITE, None), (IP_UPDATE_READBACK, None), (IP_POST_COMPUTED_FIELDS, _CURRENCY),
]

# =================================================================== Item MRP

IM_USER_CAN_CREATE = _user_can("IM_USER_CAN_CREATE", "create", "Item MRP")
IM_REQUIRED_FIELDS = _required("IM_REQUIRED_FIELDS", "Item MRP", ["item_code", "new_mrp", "effective_from"])
IM_ITEM_RESOLVES = _links("IM_ITEM_RESOLVES", "Item MRP", [
    {"field": "item_code", "doctype": "Item", "required": True, "conditions": {"disabled": 0}}])
IM_NEW_MRP_VALID = rule(
    "IM_NEW_MRP_VALID", "New MRP is positive and differs from the current one", "Pricing", PRE,
    "masters.item_mrp_new_value",
    "'New MRP must be greater than zero'; a new MRP equal to Item.custom_mrp is refused.",
)
_IM_DUP = {"doctype": "Item MRP", "match_fields": ["item_code", "effective_from"], "static_filters": [],
           "live_docstatuses": [0, 1], "mode": "fail", "evidence": None,
           "message": "An MRP change ({existing}) is already scheduled for this item on that date."}
IM_NO_DUPLICATE_SCHEDULE = rule(
    "IM_NO_DUPLICATE_SCHEDULE", "No other MRP change for the item on that date", "Duplicate Control", PRE,
    "generic.no_duplicate_record", "Any non-cancelled Item MRP with the same item and effective_from blocks the save.",
    parameters=dict(_IM_DUP),
)
IM_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "IM_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Item MRP fields are rejected",
    ["name", *_SERVER, "old_mrp", "status", "item_name"], item_tables=[],
)
IM_COMMIT_NO_DUPLICATE_SCHEDULE = rule(
    "IM_COMMIT_NO_DUPLICATE_SCHEDULE", "No other MRP change for the item on that date at commit", "Duplicate Control",
    COMMIT, "generic.no_duplicate_record", "Repeats the schedule check right before the write.", parameters=dict(_IM_DUP),
)
IM_POST_CREATION_READBACK = rule(
    "IM_POST_CREATION_READBACK", "Item MRP read back as a Pending draft", "Verification", POST,
    "masters.item_mrp_readback", "The draft exists, is Pending, matches what was sent, and old_mrp is the item's MRP.",
    parameters={"mode": "create"},
)
IM_SUBMIT_DRAFT_READY = common.state_is(
    "IM_SUBMIT_DRAFT_READY", "The Item MRP is a draft", {"docstatus": 0},
    explanation="Only a draft Item MRP can be submitted.",
)
IM_SUBMIT_USER_CAN = _user_can("IM_SUBMIT_USER_CAN", "submit", "Item MRP")
IM_SUBMIT_IMMEDIATE_EFFECT = rule(
    "IM_SUBMIT_IMMEDIATE_EFFECT", "Immediate MRP application needs confirmation", "Pricing", PRE,
    "masters.item_mrp_submit_effect",
    "With effective_from today or earlier, submit writes Item.custom_mrp at once, ends Item Prices carrying the old "
    "MRP, syncs CS-Cart and commits. Ask. Later dates are applied by the daily job.",
    severity=WARNING, parameters={"confirmation_key": "item_mrp_immediate_apply_acknowledged"},
)
IM_SUBMIT_EXPLICIT = common.explicit(
    "IM_SUBMIT_EXPLICIT", "Submit only on the user's explicit instruction", "item_mrp_submit_instructed",
    "Submit Item MRP {name}? This schedules (or applies) the new MRP.",
)
IM_SUBMIT_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "IM_SUBMIT_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden fields are rejected on submit",
    [*_SERVER, "old_mrp", "status", "item_name", "workflow_state"], item_tables=[], options=["validate_only"],
)
IM_SUBMIT_READBACK = rule(
    "IM_SUBMIT_READBACK", "Item MRP submitted and applied or scheduled", "Verification", POST,
    "masters.item_mrp_readback",
    "docstatus 1; effective today or earlier: status Applied and Item.custom_mrp = new_mrp; later: Pending.",
    parameters={"mode": "submit"},
)

ITEM_MRP_CREATE = [
    (IM_USER_CAN_CREATE, None), (IM_REQUIRED_FIELDS, None), (IM_ITEM_RESOLVES, None), (IM_NEW_MRP_VALID, None),
    (IM_NO_DUPLICATE_SCHEDULE, None), (IM_FORBIDDEN_PAYLOAD_FIELDS, None), (IM_COMMIT_NO_DUPLICATE_SCHEDULE, None),
    (IM_POST_CREATION_READBACK, None),
]
ITEM_MRP_SUBMIT = [
    (IM_SUBMIT_DRAFT_READY, None), (IM_SUBMIT_USER_CAN, None), (IM_NEW_MRP_VALID, None),
    (IM_SUBMIT_IMMEDIATE_EFFECT, None), (IM_SUBMIT_EXPLICIT, None), (IM_SUBMIT_FORBIDDEN_PAYLOAD_FIELDS, None),
    (IM_SUBMIT_READBACK, None),
]

# ======================================================================= Item

_ITEM_TABLES = ["supplier_items", "customer_items", "uoms", "item_defaults", "taxes", "barcodes", "attributes", "reorder_levels"]
_ITEM_DERIVED = ["item_code", "custom_supplier_skus", "custom_cs_cart_product_code", "custom_b2c_product_id"]

IT_USER_CAN_CREATE = _user_can("IT_USER_CAN_CREATE", "create", "Item")
IT_REQUIRED_FIELDS = _required("IT_REQUIRED_FIELDS", "Item", ["item_name", "item_group", "stock_uom", "custom_mrp", "custom_type", "custom_fulfilled_by"])
IT_LINKS_VALID = _links("IT_LINKS_VALID", "Item", [
    {"field": "item_group", "doctype": "Item Group"},
    {"field": "brand", "doctype": "Brand", "conditions": {"custom_disabled": 0}},
    {"field": "stock_uom", "doctype": "UOM"},
    {"field": "supplier", "table": "supplier_items", "doctype": "Supplier", "conditions": {"disabled": 0}},
    {"field": "customer_name", "table": "customer_items", "doctype": "Customer", "conditions": {"disabled": 0}},
])
IT_FIELD_VALUES = _values("IT_FIELD_VALUES", "Item", {"custom_type": ["B2B", "B2C"], "custom_fulfilled_by": ["Brand", "Warehouse"]})
IT_MRP_POSITIVE = rule(
    "IT_MRP_POSITIVE", "MRP is above zero", "Pricing", PRE, "generic.number_range",
    "custom_mrp is mandatory on Item; a zero or negative MRP is refused (policy).",
    parameters={"checks": [{"field": "custom_mrp", "min": 0, "min_exclusive": True}], "evidence": None},
)
IT_EAN_MANDATORY = rule(
    "IT_EAN_MANDATORY", "Stock items have an EAN", "Eligibility", PRE, "masters.item_ean_mandatory",
    "'EAN is mandatory' for a stock item that is not a template and not in Service Items (independent of "
    "enable_ean_validation).",
    parameters={"exempt_item_groups": ["Service Items"], "default_is_stock_item": 1},
)
IT_EAN_FORMAT = rule(
    "IT_EAN_FORMAT", "EAN has a valid format", "Eligibility", PRE, "masters.item_ean_format",
    "Digits only, 8 or 13 long, valid check digit, when Kindlife Settings enable_ean_validation is on.",
    parameters={"enable_ean_validation": None},
)
IT_EAN_UNIQUE = rule(
    "IT_EAN_UNIQUE", "EAN is not used by another item", "Duplicate Control", PRE, "masters.item_ean_unique",
    "No other item has the EAN, except a template and its variants and sibling variants.",
)
IT_BRAND_NAME_UNIQUE = rule(
    "IT_BRAND_NAME_UNIQUE", "No other item of the brand has the same name", "Duplicate Control", PRE,
    "masters.item_brand_name_unique", "brand + whitespace-collapsed item_name is unique (case-insensitive).",
)
IT_PROHIBITED_WORDS = rule(
    "IT_PROHIBITED_WORDS", "Item name has no prohibited word", "Eligibility", PRE, "masters.item_prohibited_words",
    "Whole alphanumeric tokens of item_name against 'Prohibited Words in Item Name', case-insensitive.",
    parameters={"settings_doctype": "Prohibited Words in Item Name", "child_doctype": "Prohibited Words", "word_field": "word"},
)
IT_SUPPLIER_ROWS_VALID = rule(
    "IT_SUPPLIER_ROWS_VALID", "Supplier rows are valid", "Duplicate Control", PRE, "masters.item_supplier_rows",
    "No supplier twice; at most one default supplier; a supplier SKU is not used by the same supplier on another "
    "item ('0' exempt).",
)
IT_CUSTOMER_ROWS_VALID = rule(
    "IT_CUSTOMER_ROWS_VALID", "Customer rows are valid", "Duplicate Control", PRE, "masters.item_customer_rows",
    "No customer twice; a reference code is not used for the same customer on another item ('0' exempt).",
)
IT_VARIANT_VALID = rule(
    "IT_VARIANT_VALID", "A variant points at a template with its attributes", "Eligibility", PRE,
    "masters.item_variant_valid", "variant_of is a template (has_variants, not itself a variant); every attribute is declared on it.",
)
IT_BRAND_FULFILMENT = rule(
    "IT_BRAND_FULFILMENT", "A Brand-fulfilled item has a supplier row", "Eligibility", PRE,
    "masters.item_brand_fulfilment",
    "custom_fulfilled_by Brand without an Item Supplier row is skipped by the brand PO job: ask.",
    severity=WARNING,
    parameters={"brand_value": "Brand", "confirmation_key": "brand_item_without_supplier_acknowledged",
                "update_triggers": ["custom_fulfilled_by", "supplier_items"]},
)
IT_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "IT_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Item fields are rejected", ["name", *_SERVER, *_ITEM_DERIVED],
    item_fields=_CHILD_SERVER, item_tables=_ITEM_TABLES,
)
IT_COMMIT_EAN_UNIQUE = rule(
    "IT_COMMIT_EAN_UNIQUE", "EAN is not used by another item at commit", "Duplicate Control", COMMIT,
    "masters.item_ean_unique", "Repeats the EAN check right before the write.",
)
IT_COMMIT_BRAND_NAME_UNIQUE = rule(
    "IT_COMMIT_BRAND_NAME_UNIQUE", "Brand and item name are unique at commit", "Duplicate Control", COMMIT,
    "masters.item_brand_name_unique", "Repeats the brand + name check right before the write.",
)
_ITEM_UNQUERYABLE = ["description", "custom_supplier_skus", "image"]
IT_POST_CREATION_READBACK = _readback("IT_POST_CREATION_READBACK", "Item", tables=["supplier_items", "customer_items"], ignore=_ITEM_UNQUERYABLE)
IT_UPDATE_TARGET_READABLE = _target("IT_UPDATE_TARGET_READABLE", "Item")
IT_UPDATE_USER_CAN_WRITE = _user_can("IT_UPDATE_USER_CAN_WRITE", "write", "Item")
IT_MRP_NOT_DIRECT_EDIT = rule(
    "IT_MRP_NOT_DIRECT_EDIT", "MRP is changed through Item MRP, not on the Item", "Payload Safety", PRE,
    "masters.item_mrp_not_edited",
    "'MRP cannot be edited directly' unless Kindlife Settings allow_mrp_edit; use an Item MRP record.",
    parameters={"allow_mrp_edit": None},
)
IT_UPDATE_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "IT_UPDATE_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Item fields are rejected on update",
    [*_SERVER, *_ITEM_DERIVED, "naming_series"], item_fields=_CHILD_SERVER, item_tables=_ITEM_TABLES,
)
IT_UPDATE_COMMIT_USER_CAN_WRITE = _user_can("IT_UPDATE_COMMIT_USER_CAN_WRITE", "write", "Item", COMMIT)
IT_UPDATE_READBACK = _readback("IT_UPDATE_READBACK", "Item", tables=["supplier_items", "customer_items"], ignore=_ITEM_UNQUERYABLE)

_EAN = {"enable_ean_validation": SITE["enable_ean_validation"]}
_ITEM_CHECKS = [
    (IT_LINKS_VALID, None), (IT_FIELD_VALUES, None), (IT_MRP_POSITIVE, None), (IT_EAN_MANDATORY, None),
    (IT_EAN_FORMAT, _EAN), (IT_EAN_UNIQUE, None), (IT_BRAND_NAME_UNIQUE, None), (IT_PROHIBITED_WORDS, None),
    (IT_SUPPLIER_ROWS_VALID, None), (IT_CUSTOMER_ROWS_VALID, None), (IT_VARIANT_VALID, None),
    (IT_BRAND_FULFILMENT, None),
]
ITEM_CREATE = [
    (IT_USER_CAN_CREATE, None), (IT_REQUIRED_FIELDS, None), *_ITEM_CHECKS, (IT_FORBIDDEN_PAYLOAD_FIELDS, None),
    (IT_COMMIT_EAN_UNIQUE, None), (IT_COMMIT_BRAND_NAME_UNIQUE, None), (IT_POST_CREATION_READBACK, None),
]
ITEM_UPDATE = [
    (IT_UPDATE_TARGET_READABLE, None), (IT_UPDATE_USER_CAN_WRITE, None),
    (IT_MRP_NOT_DIRECT_EDIT, {"allow_mrp_edit": SITE["allow_mrp_edit"]}), *_ITEM_CHECKS,
    (IT_UPDATE_FORBIDDEN_PAYLOAD_FIELDS, None), (IT_UPDATE_COMMIT_USER_CAN_WRITE, None), (IT_UPDATE_READBACK, None),
]

# ============================================================ Customer / Supplier

_PARTY_FORBIDDEN = [*_SERVER, "naming_series", "workflow_state"]


def _gstin(code: str, doctype: str) -> dict[str, Any]:
    return rule(
        code, f"{doctype} GSTIN and GST category are consistent", "Tax", PRE, "masters.party_gstin_valid",
        "GSTIN 15 characters with a valid check digit; without a GSTIN the category is Unregistered or Overseas; "
        "with one it is not Unregistered (india_compliance validate_party).",
        parameters={"categories_without_gstin": ["Unregistered", "Overseas"]},
    )


def _pan_unique(code: str, doctype: str, label: str, stage: str = PRE) -> dict[str, Any]:
    return rule(
        code, f"No other {doctype} has the PAN", "Duplicate Control", stage, "masters.party_pan_unique",
        f"The PAN the server will store (from the GSTIN when present) is not used by another {doctype}. Name the "
        "existing one; do not create a second record for another branch.",
        parameters={"doctype": doctype, "label_field": label},
    )


CU_USER_CAN_CREATE = _user_can("CU_USER_CAN_CREATE", "create", "Customer")
CU_REQUIRED_FIELDS = _required("CU_REQUIRED_FIELDS", "Customer", ["customer_name", "customer_type", "custom_type", "custom_buyer_legal_name", "gst_category"])
CU_CHANNEL_SET = _values("CU_CHANNEL_SET", "Customer", {"custom_type": ["B2B", "B2C", "Both"], "customer_type": ["Company", "Individual", "Partnership"]})
CU_NAME_NOT_DUPLICATE = rule(
    "CU_NAME_NOT_DUPLICATE", "No customer with the same name", "Duplicate Control", PRE, "generic.no_duplicate_record",
    "The customer is named by customer_name; on a clash ERPNext appends ' - N' and creates a second customer. Ask.",
    severity=WARNING,
    parameters={"doctype": "Customer", "match_fields": ["customer_name"], "static_filters": [], "live_docstatuses": None,
                "mode": "confirm", "confirmation_key": "customer_name_exists_acknowledged", "evidence": None,
                "message": "Customer {existing} already has this name. Creating another one gets the name '<name> - N'. "
                           "Use the existing customer unless a second one is intended."},
)
CU_LINKS_VALID = _links("CU_LINKS_VALID", "Customer", [
    {"field": "customer_group", "doctype": "Customer Group", "conditions": {"is_group": 0}},
    {"field": "territory", "doctype": "Territory", "conditions": {"is_group": 0}},
    {"field": "default_price_list", "doctype": "Price List", "conditions": {"enabled": 1, "selling": 1}},
    {"field": "default_currency", "doctype": "Currency", "conditions": {"enabled": 1}},
    {"field": "custom_parent_customer", "doctype": "Customer"},
])
CU_GSTIN_VALID = _gstin("CU_GSTIN_VALID", "Customer")
CU_PAN_REQUIRED = rule(
    "CU_PAN_REQUIRED", "Customer PAN is valid and present where mandatory", "Eligibility", PRE, "masters.party_pan",
    "PAN equals GSTIN[2:12] (the server overwrites it); mandatory for non-B2C customers in territory India "
    "(territory is hidden and defaults to All Territories).",
    parameters={"required_when": {"territory": "India"}, "exempt_when": {"custom_type": "B2C"}},
)
CU_PAN_UNIQUE = _pan_unique("CU_PAN_UNIQUE", "Customer", "customer_name")
CU_PRICE_LIST_SET = rule(
    "CU_PRICE_LIST_SET", "Customer has a default price list", "Pricing", PRE, "generic.required_fields",
    "The sales rules price orders from the customer's own default_price_list. Missing: ask.",
    severity=WARNING,
    parameters={"fields": ["default_price_list"], "mode": "confirm", "confirmation_key": "customer_price_list_missing_acknowledged",
                "hint": "Sales Orders for this customer will stop at the price list rule.", "evidence": None},
)
CU_INTERNAL_PARTY_STOP = rule(
    "CU_INTERNAL_PARTY_STOP", "Internal customer needs explicit instruction", "Eligibility", PRE,
    "generic.flag_requires_confirmation",
    "is_internal_customer makes inter-company transactions; the sales sets stop on internal parties. Ask.",
    severity=WARNING,
    parameters={"when": {"is_internal_customer": True}, "confirmation_key": "internal_customer_instructed",
                "message": "This marks the customer as internal (inter-company). Confirm this is intended.", "evidence": None},
)
CU_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "CU_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Customer fields are rejected", ["name", *_PARTY_FORBIDDEN],
    item_fields=_CHILD_SERVER, item_tables=["accounts", "credit_limits", "sales_team", "companies"],
)
CU_COMMIT_PAN_UNIQUE = _pan_unique("CU_COMMIT_PAN_UNIQUE", "Customer", "customer_name", COMMIT)
_CU_UNQUERYABLE = ["email_id", "first_name", "last_name", "mobile_no", "image"]
CU_POST_CREATION_READBACK = _readback("CU_POST_CREATION_READBACK", "Customer", ignore=_CU_UNQUERYABLE)
CU_UPDATE_TARGET_READABLE = _target("CU_UPDATE_TARGET_READABLE", "Customer")
CU_UPDATE_USER_CAN_WRITE = _user_can("CU_UPDATE_USER_CAN_WRITE", "write", "Customer")
CU_UPDATE_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "CU_UPDATE_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Customer fields are rejected on update", _PARTY_FORBIDDEN,
    item_fields=_CHILD_SERVER, item_tables=["accounts", "credit_limits", "sales_team", "companies"],
)
CU_UPDATE_COMMIT_USER_CAN_WRITE = _user_can("CU_UPDATE_COMMIT_USER_CAN_WRITE", "write", "Customer", COMMIT)
CU_UPDATE_READBACK = _readback("CU_UPDATE_READBACK", "Customer", ignore=_CU_UNQUERYABLE)

CUSTOMER_CREATE = [
    (CU_USER_CAN_CREATE, None), (CU_REQUIRED_FIELDS, None), (CU_CHANNEL_SET, None), (CU_NAME_NOT_DUPLICATE, None),
    (CU_LINKS_VALID, None), (CU_GSTIN_VALID, None), (CU_PAN_REQUIRED, None), (CU_PAN_UNIQUE, None),
    (CU_PRICE_LIST_SET, None), (CU_INTERNAL_PARTY_STOP, None), (CU_FORBIDDEN_PAYLOAD_FIELDS, None),
    (CU_COMMIT_PAN_UNIQUE, None), (CU_POST_CREATION_READBACK, None),
]
CUSTOMER_UPDATE = [
    (CU_UPDATE_TARGET_READABLE, None), (CU_UPDATE_USER_CAN_WRITE, None), (CU_CHANNEL_SET, None),
    (CU_LINKS_VALID, None), (CU_GSTIN_VALID, None), (CU_PAN_REQUIRED, None), (CU_PAN_UNIQUE, None),
    (CU_INTERNAL_PARTY_STOP, None), (CU_UPDATE_FORBIDDEN_PAYLOAD_FIELDS, None),
    (CU_UPDATE_COMMIT_USER_CAN_WRITE, None), (CU_UPDATE_READBACK, None),
]

SU_USER_CAN_CREATE = _user_can("SU_USER_CAN_CREATE", "create", "Supplier")
SU_REQUIRED_FIELDS = _required("SU_REQUIRED_FIELDS", "Supplier", ["supplier_name", "supplier_group", "supplier_type", "country", "default_currency", "custom_type", "gst_category"])
SU_CHANNEL_SET = _values("SU_CHANNEL_SET", "Supplier", {"custom_type": ["B2B", "B2C", "Both"]})
SU_NAME_NOT_DUPLICATE = rule(
    "SU_NAME_NOT_DUPLICATE", "No supplier with the same name", "Duplicate Control", PRE, "generic.no_duplicate_record",
    "Suppliers are named by supplier_name (Buying Settings), so an existing name makes the insert fail.",
    parameters={"doctype": "Supplier", "match_fields": ["supplier_name"], "static_filters": [], "live_docstatuses": None,
                "mode": "fail", "evidence": None,
                "message": "Supplier {existing} already exists with this name. Use it."},
)
SU_LINKS_VALID = _links("SU_LINKS_VALID", "Supplier", [
    {"field": "supplier_group", "doctype": "Supplier Group", "conditions": {"is_group": 0}},
    {"field": "country", "doctype": "Country"},
    {"field": "default_currency", "doctype": "Currency", "conditions": {"enabled": 1}},
    {"field": "default_price_list", "doctype": "Price List", "conditions": {"enabled": 1, "buying": 1}},
])
SU_GSTIN_VALID = _gstin("SU_GSTIN_VALID", "Supplier")
SU_PAN_REQUIRED = rule(
    "SU_PAN_REQUIRED", "Supplier PAN is valid and present for Indian suppliers", "Eligibility", PRE, "masters.party_pan",
    "PAN equals GSTIN[2:12] and the GST Transporter ID's PAN; mandatory when country is India (derived from the "
    "GSTIN or a 15-character GST Transporter ID when not sent).",
    parameters={"required_when": {"country": "India"}, "exempt_when": None},
)
SU_PAN_UNIQUE = _pan_unique("SU_PAN_UNIQUE", "Supplier", "supplier_name")
SU_TRANSPORTER_RULES = rule(
    "SU_TRANSPORTER_RULES", "Transporter details are consistent", "Eligibility", PRE, "masters.supplier_transporter",
    "is_transporter requires gst_transporter_id (copied from the GSTIN when empty); supplier_group is forced to "
    "Transporter.",
    parameters={"transporter_group": "Transporter"},
)
SU_DEFAULT_PRICE_LIST_SET = rule(
    "SU_DEFAULT_PRICE_LIST_SET", "Supplier has a default price list", "Pricing", PRE, "generic.required_fields",
    "PO price rules and the Item Price supplier mapping use default_price_list. Missing: ask.",
    severity=WARNING,
    parameters={"fields": ["default_price_list"], "mode": "confirm", "confirmation_key": "supplier_price_list_missing_acknowledged",
                "hint": "Item Prices cannot be mapped to this supplier.", "evidence": None},
)
SU_PRICE_LIST_SHARED = rule(
    "SU_PRICE_LIST_SHARED", "Default price list is not shared with another supplier", "Duplicate Control", PRE,
    "generic.no_duplicate_record",
    "Item Price takes its supplier from the Supplier whose default_price_list is the list; two suppliers on one list "
    "make that arbitrary. Ask.",
    severity=WARNING,
    parameters={"doctype": "Supplier", "match_fields": ["default_price_list"], "static_filters": [], "live_docstatuses": None,
                "mode": "confirm", "confirmation_key": "supplier_price_list_shared_acknowledged", "evidence": None,
                "message": "Supplier {existing} already uses this default price list; Item Prices on it get an arbitrary supplier."},
)
SU_CONTACT_EMAIL = common.notice(
    "SU_CONTACT_EMAIL", "PO notification needs a contact email",
    "The PO notification is sent to the email of the PO's contact_person. Make sure the supplier has a contact "
    "with an email address.",
    stage=PRE,
)
SU_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "SU_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Supplier fields are rejected", ["name", *_PARTY_FORBIDDEN],
    item_fields=_CHILD_SERVER, item_tables=["accounts", "companies", "portal_users"],
)
SU_COMMIT_PAN_UNIQUE = _pan_unique("SU_COMMIT_PAN_UNIQUE", "Supplier", "supplier_name", COMMIT)
_SU_UNQUERYABLE = ["email_id", "mobile_no", "image"]
SU_POST_CREATION_READBACK = _readback("SU_POST_CREATION_READBACK", "Supplier", ignore=_SU_UNQUERYABLE)
SU_UPDATE_TARGET_READABLE = _target("SU_UPDATE_TARGET_READABLE", "Supplier")
SU_UPDATE_USER_CAN_WRITE = _user_can("SU_UPDATE_USER_CAN_WRITE", "write", "Supplier")
SU_UPDATE_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "SU_UPDATE_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Supplier fields are rejected on update", _PARTY_FORBIDDEN,
    item_fields=_CHILD_SERVER, item_tables=["accounts", "companies", "portal_users"],
)
SU_UPDATE_COMMIT_USER_CAN_WRITE = _user_can("SU_UPDATE_COMMIT_USER_CAN_WRITE", "write", "Supplier", COMMIT)
SU_UPDATE_READBACK = _readback("SU_UPDATE_READBACK", "Supplier", ignore=_SU_UNQUERYABLE)

SUPPLIER_CREATE = [
    (SU_USER_CAN_CREATE, None), (SU_REQUIRED_FIELDS, None), (SU_CHANNEL_SET, None), (SU_NAME_NOT_DUPLICATE, None),
    (SU_LINKS_VALID, None), (SU_GSTIN_VALID, None), (SU_PAN_REQUIRED, None), (SU_PAN_UNIQUE, None),
    (SU_TRANSPORTER_RULES, None), (SU_DEFAULT_PRICE_LIST_SET, None), (SU_PRICE_LIST_SHARED, None),
    (SU_CONTACT_EMAIL, None), (SU_FORBIDDEN_PAYLOAD_FIELDS, None), (SU_COMMIT_PAN_UNIQUE, None),
    (SU_POST_CREATION_READBACK, None),
]
SUPPLIER_UPDATE = [
    (SU_UPDATE_TARGET_READABLE, None), (SU_UPDATE_USER_CAN_WRITE, None), (SU_CHANNEL_SET, None),
    (SU_LINKS_VALID, None), (SU_GSTIN_VALID, None), (SU_PAN_REQUIRED, None), (SU_PAN_UNIQUE, None),
    (SU_TRANSPORTER_RULES, None), (SU_PRICE_LIST_SHARED, None), (SU_UPDATE_FORBIDDEN_PAYLOAD_FIELDS, None),
    (SU_UPDATE_COMMIT_USER_CAN_WRITE, None), (SU_UPDATE_READBACK, None),
]

# ================================================================== Warehouse

WH_USER_CAN_CREATE = _user_can("WH_USER_CAN_CREATE", "create", "Warehouse")
WH_REQUIRED_FIELDS = _required("WH_REQUIRED_FIELDS", "Warehouse", ["warehouse_name", "company", "parent_warehouse"])
WH_LINKS_VALID = _links("WH_LINKS_VALID", "Warehouse", [
    {"field": "company", "doctype": "Company"},
    {"field": "account", "doctype": "Account", "conditions": {"is_group": 0}},
    {"field": "default_in_transit_warehouse", "doctype": "Warehouse", "conditions": {"is_group": 0}},
    {"field": "warehouse_type", "doctype": "Warehouse Type"},
])
WH_PARENT_VALID = rule(
    "WH_PARENT_VALID", "Parent is a group of the same company and the derived name is free", "Eligibility", PRE,
    "masters.warehouse_parent",
    "parent_warehouse exists, is an enabled group of the same company; the name '<warehouse_name> - <suffix>' from "
    "the nearest ancestor custom_warehouse_suffix does not exist yet.",
)
WH_FLAGS_CONSISTENT = rule(
    "WH_FLAGS_CONSISTENT", "QC and rejected flags are consistent", "Eligibility", PRE, "masters.warehouse_flags",
    "Not both flags; the parent has no other QC child or rejected child (the code uses the first one).",
    parameters={"flags": {"custom_is_qc_warehouse": "QC", "is_rejected_warehouse": "rejected"}},
)
WH_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "WH_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden Warehouse fields are rejected",
    ["name", *_SERVER, "lft", "rgt", "old_parent"], item_tables=[],
)
WH_COMMIT_PARENT_VALID = rule(
    "WH_COMMIT_PARENT_VALID", "Parent and derived name are valid at commit", "Eligibility", COMMIT,
    "masters.warehouse_parent", "Repeats the parent and name check right before the write.",
)
WH_POST_CREATION_READBACK = _readback("WH_POST_CREATION_READBACK", "Warehouse")
WH_POST_NAME_DERIVED = rule(
    "WH_POST_NAME_DERIVED", "Warehouse got the derived name", "Verification", POST, "masters.warehouse_name_readback",
    "The created name equals '<warehouse_name> - <suffix>' from the nearest ancestor with a suffix.",
)

WAREHOUSE_CREATE = [
    (WH_USER_CAN_CREATE, None), (WH_REQUIRED_FIELDS, None), (WH_LINKS_VALID, None), (WH_PARENT_VALID, None),
    (WH_FLAGS_CONSISTENT, None), (WH_FORBIDDEN_PAYLOAD_FIELDS, None), (WH_COMMIT_PARENT_VALID, None),
    (WH_POST_CREATION_READBACK, None), (WH_POST_NAME_DERIVED, None),
]

# ================================================================= Group trees


def _group_set(prefix: str, doctype: str, name_field: str, parent_field: str) -> list[tuple[dict[str, Any], Any]]:
    duplicate = {"doctype": doctype, "name_field": name_field, "similarity_threshold": None,
                 "detection_enabled": None, "max_candidates": 5, "max_records": 20000}
    duplicate_note = (
        f"Fails when a {doctype} with the same name exists, or one scores at or above the similarity threshold "
        "with the server's scorer (the duplicate hook refuses it on an API insert)."
    )
    override = {"similarity_threshold": SITE["similarity_threshold"], "detection_enabled": SITE["detection_enabled"][doctype]}
    rules = [
        (_user_can(f"{prefix}_USER_CAN_CREATE", "create", doctype), None),
        (rule(f"{prefix}_NAME_VALID", f"{doctype} name is usable as the record name", "Other", PRE,
              "masters.tree_name_valid",
              f"{name_field} is present, trimmed, single-spaced, at most 140 characters, without '<' or '>'.",
              parameters={"name_field": name_field, "max_length": 140}), None),
        (rule(f"{prefix}_NAME_NOT_DUPLICATE", f"No existing or similar {doctype}", "Duplicate Control", PRE,
              "masters.tree_name_not_duplicate", duplicate_note, parameters=dict(duplicate)), override),
        (_links(f"{prefix}_PARENT_VALID", doctype, [
            {"field": parent_field, "doctype": doctype, "required": True, "conditions": {"is_group": 1}}]), None),
        (common.forbidden(
            f"{prefix}_FORBIDDEN_PAYLOAD_FIELDS", f"Forbidden {doctype} fields are rejected",
            ["name", *_SERVER, "workflow_state", "custom_disabled", "custom_disable_by_rapid_fuzz", "lft", "rgt", "old_parent"],
            item_tables=[]), None),
        (rule(f"{prefix}_COMMIT_NAME_NOT_DUPLICATE", f"No existing or similar {doctype} at commit", "Duplicate Control",
              COMMIT, "masters.tree_name_not_duplicate", "Repeats the duplicate check right before the write.",
              parameters=dict(duplicate)), override),
        (_readback(f"{prefix}_POST_CREATION_READBACK", doctype, expected={
            "workflow_state": "Approved", "custom_disabled": 0, "custom_disable_by_rapid_fuzz": 0}, ignore=["image"]), None),
    ]
    return rules


ITEM_GROUP_CREATE = _group_set("IG", "Item Group", "item_group_name", "parent_item_group")
CUSTOMER_GROUP_CREATE = _group_set("CG", "Customer Group", "customer_group_name", "parent_customer_group")
SUPPLIER_GROUP_CREATE = _group_set("SG", "Supplier Group", "supplier_group_name", "parent_supplier_group")


def _set(name: str, doctype: str, operation: str, rules, description: str) -> dict[str, Any]:
    return {"name": name, "doctype": doctype, "operation": operation, "rules": rules, "description": description}


RULE_SETS: list[dict[str, Any]] = [
    _set("Item Price - Create", "Item Price", "Create", ITEM_PRICE_CREATE,
         "Creating an Item Price: item and list validity, duplicates and overlaps, supplier mapping, currency, margin "
         "and the Purchase Manager auto-approval (ERPNext ItemPrice, kindlife_app item_price.py)."),
    _set("Item Price - Update", "Item Price", "Update", ITEM_PRICE_UPDATE,
         "Editing an Item Price or moving it through the Item Price Approval workflow (Submit, Approve, Reject)."),
    _set("Item MRP - Create", "Item MRP", "Create", ITEM_MRP_CREATE,
         "Scheduling a new MRP for an item (kindlife_app Item MRP)."),
    _set("Item MRP - Submit", "Item MRP", "Submit", ITEM_MRP_SUBMIT,
         "Submitting an Item MRP, which applies the MRP at once when effective today or earlier."),
    _set("Item - Create", "Item", "Create", ITEM_CREATE,
         "Creating an Item (kindlife_app custom_scripts/item.py validations)."),
    _set("Item - Update", "Item", "Update", ITEM_UPDATE,
         "Updating an Item; the server re-runs every Item validation on save."),
    _set("Customer - Create", "Customer", "Create", CUSTOMER_CREATE,
         "Creating a Customer (kindlife_app customer.py, india_compliance party validation)."),
    _set("Customer - Update", "Customer", "Update", CUSTOMER_UPDATE, "Updating a Customer."),
    _set("Supplier - Create", "Supplier", "Create", SUPPLIER_CREATE,
         "Creating a Supplier (kindlife_app supplier.py, india_compliance party and transporter validation)."),
    _set("Supplier - Update", "Supplier", "Update", SUPPLIER_UPDATE, "Updating a Supplier."),
    _set("Warehouse - Create", "Warehouse", "Create", WAREHOUSE_CREATE,
         "Creating a Warehouse (kindlife_app suffix naming, QC and rejected flags)."),
    _set("Item Group - Create", "Item Group", "Create", ITEM_GROUP_CREATE,
         "Creating an Item Group (kindlife_app fuzzy duplicate hook)."),
    _set("Customer Group - Create", "Customer Group", "Create", CUSTOMER_GROUP_CREATE,
         "Creating a Customer Group (kindlife_app fuzzy duplicate hook)."),
    _set("Supplier Group - Create", "Supplier Group", "Create", SUPPLIER_GROUP_CREATE,
         "Creating a Supplier Group (kindlife_app fuzzy duplicate hook)."),
]
RULE_SET_NAMES = [definition["name"] for definition in RULE_SETS]


def all_rules() -> list[dict[str, Any]]:
    return common.all_rules(RULE_SETS)


def seed_masters_rule_sets(force: bool = False) -> dict[str, list[str]]:
    """Create the master-data rules and rule sets. Does not commit."""
    return common.seed(RULE_SETS, force=force)
