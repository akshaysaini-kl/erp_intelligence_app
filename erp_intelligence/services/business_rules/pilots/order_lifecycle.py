"""Rule sets for approving, updating and cancelling Purchase Orders, Sales Orders and Pick Lists,
plus rules appended to rule sets that already exist on sites.

Workflow transitions and roles are those of the active workflows on erp.localhost
("Purchase Order Approval -1", "Sales Order Approval -1", "Picklist Flow"). Re-read them
on another site and change the assignment overrides there.

Operation map (a workflow action is named in execution_options.workflow_action):
* 0 -> 0 (Submit for approval, Reject) and 1 -> 1 (Confirmed Picked): Update
* 0 -> 1 (Approve, Submit & Send): Submit
* 1 -> 2 (Cancel): Cancel

Delivery Note and Sales Invoice have no workflow and no assistant tool can cancel them,
so they get no Cancel set: the agent stays blocked with RULE_SET_NOT_FOUND.
"""

from typing import Any

from erp_intelligence.services.business_rules.pilots import common
from erp_intelligence.services.business_rules.pilots.common import (
    COMMIT, PRE, WARNING, action_allowed, explicit, forbidden, no_live, notice, readback, rule, state_is,
)


def _t(source: str, action: str, target: str, roles: list[str]) -> dict[str, Any]:
    return {"from": source, "action": action, "to": target, "roles": roles}


# Transitions read from erp.localhost (site values).
PO_SUBMIT_FOR_APPROVAL = _t("Draft", "Submit for approval", "Pending Approval", ["Purchase User", "Purchase Manager"])
PO_APPROVE = _t("Pending Approval", "Approve", "Approved", ["Purchase Approve"])
PO_REJECT = _t("Pending Approval", "Reject", "Rejected", ["Purchase Approve"])
PO_CANCEL = _t("Approved", "Cancel", "Cancelled", ["System Manager"])
SO_SUBMIT_FOR_APPROVAL = _t("Draft", "Submit for approval", "Pending Approval", ["Sales Manager"])
SO_APPROVE = _t("Pending Approval", "Approve", "Approved", ["Sales Approver"])
SO_REJECT = _t("Pending Approval", "Reject", "Rejected", ["Sales Approver"])
SO_CANCEL = _t("Approved", "Cancel", "Cancelled", ["Sales Approver"])
PL_SUBMIT = _t("Draft", "Submit & Send", "Sent for Pickup", ["All"])
PL_CONFIRM = _t("Sent for Pickup", "Confirmed Picked", "Items Picked", ["Delivery Manager"])
PL_CANCEL = [_t("Sent for Pickup", "Cancel", "Cancelled", ["Warehouse User", "Sales Approver"]),
             _t("Items Picked", "Cancel", "Cancelled", ["Warehouse User", "Sales Approver"])]

_WF = {"source": "Workflow", "section": "", "tag": "W", "note": "Transitions and roles of the active workflow."}
_ORDER_SERVER = [*common.SERVER_FIELDS, *common.WORKFLOW_FIELDS, "naming_series", "per_received", "per_billed",
                 "per_delivered", "per_picked", "grand_total", "rounded_total", "base_grand_total"]
_TOTAL_PREFIXES = ["total", "base_", "net_", "igst_", "cgst_", "sgst_", "cess_"]

# ------------------------------------------------------------- Purchase Order
PO_SUBMIT_ACTION_ALLOWED = action_allowed("PO_SUBMIT_ACTION_ALLOWED", "Approve is allowed for this user", [PO_APPROVE], evidence=_WF)
PO_SUBMIT_DRAFT_READY = rule(
    "PO_SUBMIT_DRAFT_READY", "Order is complete for approval", "Eligibility", PRE, "order_lifecycle.po_submit_ready",
    "Every line has a price and quantity above zero, and the supplier is enabled.",
)
PO_SUBMIT_PRICE_CHANGE_REVIEW = rule(
    "PO_SUBMIT_PRICE_CHANGE_REVIEW", "Price changes against approved Item Prices are reviewed", "Pricing", PRE,
    "order_lifecycle.po_price_change_review",
    "Lines priced more than 0.5% away from the current approved Item Price ask before approval.",
    severity=WARNING, parameters={"threshold_percent": 0.5, "confirmation_key": "price_change_reviewed"},
)
PO_SUBMIT_SUPPLIER_NOTIFICATION = rule(
    "PO_SUBMIT_SUPPLIER_NOTIFICATION", "Supplier approval email can be sent", "Verification", PRE,
    "order_lifecycle.po_supplier_notification",
    "Warns when no contact, no email or no notification template exists: the approval succeeds but no email goes out.",
    severity=WARNING, blocking=False, parameters={"templates": None, "default_template": None},
)
PO_SUBMIT_EXPLICIT = explicit("PO_SUBMIT_EXPLICIT", "Approval only on explicit instruction", "approve_requested",
                              "Approve Purchase Order {name}? This submits it and emails the supplier.")
PO_SUBMIT_READBACK = readback("PO_SUBMIT_READBACK", "Order is Approved", expected={"docstatus": 1, "workflow_state": "Approved"}, compare_payload=False)
PO_SUBMIT_EMAIL_NOT_VERIFIED = notice("PO_SUBMIT_EMAIL_NOT_VERIFIED", "Supplier email not verified",
                                      "Whether the supplier received the approval email is not verified. Do not say it was delivered.")

PO_UPDATE_TARGET_EDITABLE = state_is(
    "PO_UPDATE_TARGET_EDITABLE", "Order is still editable", {"docstatus": 0, "workflow_state": ["Draft", "Pending Approval"]},
    explanation="Rejected is final: create a new order instead. Approved and Cancelled orders are not edited.",
)
PO_UPDATE_ACTION_ALLOWED = action_allowed("PO_UPDATE_ACTION_ALLOWED", "Submit for approval or Reject is allowed",
                                          [PO_SUBMIT_FOR_APPROVAL, PO_REJECT], optional=True, evidence=_WF)
PO_UPDATE_DATE_VALID = rule(
    "PO_UPDATE_DATE_VALID", "Required-by date is not before the order date", "Dates", PRE, "generic.date_order",
    "schedule_date may not be before transaction_date when both are sent.",
    parameters={"pairs": [["transaction_date", "schedule_date"]], "allow_equal": True, "evidence": None},
)
PO_UPDATE_FORBIDDEN_FIELDS = forbidden(
    "PO_UPDATE_FORBIDDEN_FIELDS", "Server-owned order fields are not edited",
    [*_ORDER_SERVER, "supplier_name", "custom_is_brand_fulfilled", "custom_type", "customer",
     "custom_signature", "custom_stamp", "custom_list_price", "custom_margin"],
    prefixes=[*_TOTAL_PREFIXES, "custom_shipment_"],
    item_fields=["parent", "parenttype", "parentfield", "idx", "docstatus", "received_qty", "billed_amt",
                 "delivered_by_supplier", "sales_order", "sales_order_item", "custom_shipment_id",
                 "custom_shipment_document", "custom_awb_number"],
)
PO_UPDATE_REJECT_CONFIRM = explicit("PO_UPDATE_REJECT_CONFIRM", "Reject only on explicit instruction", "reject_requested",
                                    "Reject Purchase Order {name}? Rejected is final; the order cannot be reopened.",
                                    only_when_options={"workflow_action": ["Reject"]})
PO_UPDATE_READBACK = readback("PO_UPDATE_READBACK", "Order reads back as changed",
                              expected_after_action={"Submit for approval": {"workflow_state": "Pending Approval"},
                                                     "Reject": {"workflow_state": "Rejected"}})

PO_CANCEL_ACTION_ALLOWED = action_allowed("PO_CANCEL_ACTION_ALLOWED", "Cancel is allowed for this user", [PO_CANCEL], evidence=_WF)
PO_CANCEL_NO_RECEIPTS = no_live("PO_CANCEL_NO_RECEIPTS", "No live Purchase Receipt against the order", [
    {"doctype": "Purchase Receipt", "child_doctype": "Purchase Receipt Item", "field": "purchase_order",
     "label": "Purchase Receipts", "hint": "Cancel them first."}])
PO_CANCEL_NO_INVOICES = no_live("PO_CANCEL_NO_INVOICES", "No live Purchase Invoice against the order", [
    {"doctype": "Purchase Invoice", "child_doctype": "Purchase Invoice Item", "field": "purchase_order",
     "label": "Purchase Invoices", "hint": "Cancel them first."}])
PO_CANCEL_LINKED_SALES_ORDERS = no_live("PO_CANCEL_LINKED_SALES_ORDERS", "Linked Sales Order lines are reviewed", [
    {"doctype": "Sales Order", "child_doctype": "Sales Order Item", "field": "purchase_order", "label": "Sales Orders",
     "hint": "Their lines keep pointing at the cancelled PO, and the daily brand job skips such lines."}],
    mode="confirm", confirmation_key="linked_sales_orders_acknowledged", severity=WARNING)
PO_CANCEL_CONFIRM = explicit("PO_CANCEL_CONFIRM", "Cancel only on explicit instruction", "cancel_confirmed",
                             "Cancel Purchase Order {name}? This cannot be undone.")
PO_CANCEL_READBACK = readback("PO_CANCEL_READBACK", "Order is Cancelled", expected={"docstatus": 2, "workflow_state": "Cancelled"}, compare_payload=False)

# ---------------------------------------------------------------- Sales Order
SO_SUBMIT_ACTION_ALLOWED = action_allowed("SO_SUBMIT_ACTION_ALLOWED", "Approve is allowed for this user", [SO_APPROVE], evidence=_WF)
SO_SUBMIT_DRAFT_READY = rule(
    "SO_SUBMIT_DRAFT_READY", "Order is complete for approval", "Eligibility", PRE, "order_lifecycle.so_submit_ready",
    "Every line has a price and a delivery date; billing and shipping addresses are set.",
)
SO_SUBMIT_BRAND_LINE_NO_AUTO_PO = rule(
    "SO_SUBMIT_BRAND_LINE_NO_AUTO_PO", "Brand lines need a manual Purchase Order", "Eligibility", PRE,
    "order_lifecycle.so_brand_lines_no_auto_po",
    "Brand-fulfilled lines of orders other than the CS-Cart customer's get no automatic PO. Ask.",
    severity=WARNING, parameters={"brand_value": "Brand", "auto_po_customers": None,
                                  "confirmation_key": "brand_lines_manual_po_acknowledged"},
)
SO_SUBMIT_EXPLICIT = explicit("SO_SUBMIT_EXPLICIT", "Approval only on explicit instruction", "approve_requested",
                              "Approve Sales Order {name}? This submits it.")
SO_SUBMIT_READBACK = readback("SO_SUBMIT_READBACK", "Order is Approved", expected={"docstatus": 1, "workflow_state": "Approved"}, compare_payload=False)

SO_UPDATE_TARGET_EDITABLE = state_is(
    "SO_UPDATE_TARGET_EDITABLE", "Order is still editable", {"docstatus": 0, "workflow_state": ["Draft", "Pending Approval"]},
    explanation="Rejected is final: create a new order instead. Approved and Cancelled orders are not edited.",
)
SO_UPDATE_ACTION_ALLOWED = action_allowed("SO_UPDATE_ACTION_ALLOWED", "Submit for approval or Reject is allowed",
                                          [SO_SUBMIT_FOR_APPROVAL, SO_REJECT], optional=True, evidence=_WF)
SO_UPDATE_DATE_VALID = rule(
    "SO_UPDATE_DATE_VALID", "Delivery date is not before the order date", "Dates", PRE, "generic.date_order",
    "delivery_date may not be before transaction_date when both are sent.",
    parameters={"pairs": [["transaction_date", "delivery_date"]], "allow_equal": True, "evidence": None},
)
SO_UPDATE_FORBIDDEN_FIELDS = forbidden(
    "SO_UPDATE_FORBIDDEN_FIELDS", "Server-owned order fields are not edited",
    [*_ORDER_SERVER, "customer_name", "custom_type", "custom_alias", "custom_items_updated_on_cs_cart",
     "custom_total_without_discount"],
    prefixes=[*_TOTAL_PREFIXES, "custom_margin", "custom_b2c"],
    item_fields=["parent", "parenttype", "parentfield", "idx", "docstatus", "delivered_qty", "billed_amt",
                 "picked_qty", "purchase_order", "custom_b2c_linked_po", "custom_debit_note_created"],
    item_prefixes=["custom_margin", "custom_b2c"],
)
SO_UPDATE_REJECT_CONFIRM = explicit("SO_UPDATE_REJECT_CONFIRM", "Reject only on explicit instruction", "reject_requested",
                                    "Reject Sales Order {name}? Rejected is final; the order cannot be reopened.",
                                    only_when_options={"workflow_action": ["Reject"]})
SO_UPDATE_READBACK = readback("SO_UPDATE_READBACK", "Order reads back as changed",
                              expected_after_action={"Submit for approval": {"workflow_state": "Pending Approval"},
                                                     "Reject": {"workflow_state": "Rejected"}})

SO_CANCEL_ACTION_ALLOWED = action_allowed("SO_CANCEL_ACTION_ALLOWED", "Cancel is allowed for this user", [SO_CANCEL], evidence=_WF)
SO_CANCEL_NO_LIVE_DOCUMENTS = no_live("SO_CANCEL_NO_LIVE_DOCUMENTS", "No live Pick List, Delivery Note or Sales Invoice", [
    {"doctype": "Pick List", "child_doctype": "Pick List Item", "field": "sales_order", "label": "Pick Lists"},
    {"doctype": "Delivery Note", "child_doctype": "Delivery Note Item", "field": "against_sales_order", "label": "Delivery Notes"},
    {"doctype": "Sales Invoice", "child_doctype": "Sales Invoice Item", "field": "sales_order", "label": "Sales Invoices"},
])
SO_CANCEL_LINKED_PURCHASE_ORDERS = rule(
    "SO_CANCEL_LINKED_PURCHASE_ORDERS", "Linked Purchase Orders are reviewed", "Eligibility", PRE,
    "order_lifecycle.so_linked_purchase_orders", "Purchase Orders linked to the lines stay open. Ask.",
    severity=WARNING, parameters={"po_fields": ["purchase_order", "custom_b2c_linked_po"],
                                  "confirmation_key": "linked_purchase_orders_acknowledged"},
)
SO_CANCEL_CONFIRM = explicit("SO_CANCEL_CONFIRM", "Cancel only on explicit instruction", "cancel_confirmed",
                             "Cancel Sales Order {name}? This cannot be undone.")
SO_CANCEL_READBACK = readback("SO_CANCEL_READBACK", "Order is Cancelled", expected={"docstatus": 2, "workflow_state": "Cancelled"}, compare_payload=False)

# ------------------------------------------------------------------ Pick List
PL_SUBMIT_ACTION_ALLOWED = action_allowed("PL_SUBMIT_ACTION_ALLOWED", "Submit & Send is allowed", [PL_SUBMIT], evidence=_WF)
PL_SUBMIT_READY = rule(
    "PL_SUBMIT_READY", "Pick List is ready to send", "Eligibility", PRE, "order_lifecycle.pick_list_submit_ready",
    "One Sales Order, quantities above zero, a batch on every batch-tracked row.",
)
PL_SUBMIT_EXPLICIT = explicit("PL_SUBMIT_EXPLICIT", "Send only on explicit instruction", "send_requested",
                              "Submit and send Pick List {name} to the warehouse? This reserves the stock.")
PL_SUBMIT_READBACK = readback("PL_SUBMIT_READBACK", "Pick List is Sent for Pickup", expected={"docstatus": 1, "workflow_state": "Sent for Pickup"}, compare_payload=False)

PL_UPDATE_ACTION_ALLOWED = action_allowed("PL_UPDATE_ACTION_ALLOWED", "Confirmed Picked is allowed for this user", [PL_CONFIRM], evidence=_WF)
PL_UPDATE_FULLY_PICKED = rule(
    "PL_UPDATE_FULLY_PICKED", "Every row is fully picked", "Quantity", PRE, "order_lifecycle.pick_list_fully_picked",
    "picked_qty equals qty on every row.",
)
PL_UPDATE_EXPLICIT = explicit("PL_UPDATE_EXPLICIT", "Confirm picking only on explicit instruction", "picking_confirmed",
                              "Confirm that every item of Pick List {name} has been physically picked?")
PL_UPDATE_READBACK = readback("PL_UPDATE_READBACK", "Pick List is Items Picked", expected={"workflow_state": "Items Picked"}, compare_payload=False)

PL_CANCEL_ACTION_ALLOWED = action_allowed("PL_CANCEL_ACTION_ALLOWED", "Cancel is allowed for this user", PL_CANCEL, evidence=_WF)
PL_CANCEL_NO_LIVE_DELIVERY_NOTE = no_live("PL_CANCEL_NO_LIVE_DELIVERY_NOTE", "No live Delivery Note built from it", [
    {"doctype": "Delivery Note", "child_doctype": "Delivery Note Item", "field": "against_pick_list", "label": "Delivery Notes",
     "hint": "Cancel or delete them first."}])
PL_CANCEL_INVENTORY_SYNC_NOTICE = notice("PL_CANCEL_INVENTORY_SYNC_NOTICE", "Inventory sync may run",
                                         "Cancelling a Pick List queues the CS-Cart inventory sync when it is enabled in CS Cart Settings.",
                                         stage=PRE)
PL_CANCEL_CONFIRM = explicit("PL_CANCEL_CONFIRM", "Cancel only on explicit instruction", "cancel_confirmed",
                             "Cancel Pick List {name}? Reserved stock is released.")
PL_CANCEL_READBACK = readback("PL_CANCEL_READBACK", "Pick List is Cancelled", expected={"docstatus": 2, "workflow_state": "Cancelled"}, compare_payload=False)

# ---------------------------------------------------- additions to existing sets
DN_SUBMIT_EXPLICIT = explicit("DN_SUBMIT_EXPLICIT", "Submit only on explicit instruction", "submit_requested",
                              "Submit Delivery Note {name}? This takes the goods out of stock.")
SI_SUBMIT_EXPLICIT = explicit("SI_SUBMIT_EXPLICIT", "Submit only on explicit instruction", "submit_requested",
                              "Submit Sales Invoice {name}? This posts it to the ledger.")
PO_BRAND_FIELDS_FORBIDDEN = forbidden(
    "PO_BRAND_FIELDS_FORBIDDEN", "Brand drop-ship fields are not sent", ["custom_is_brand_fulfilled", "customer"],
    item_fields=["custom_shipment_id", "custom_shipment_document", "custom_shipment_pdf_shared_with_supplier", "custom_awb_number"],
    options=[],
)

SITE_OVERRIDES = {
    "PO_SUBMIT_SUPPLIER_NOTIFICATION": {"templates": {"B2B": "PO B2B"}, "default_template": "PO Dropship"},
    # CS_CART_CONSTANTS["CUSTOMER_NAME"] in kindlife_app services/cscart_service.py.
    "SO_SUBMIT_BRAND_LINE_NO_AUTO_PO": {"auto_po_customers": ["Roadskye Tradecom Pvt. Ltd."]},
}


def _rows(*rules: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    return [(item, SITE_OVERRIDES.get(item["rule_code"])) for item in rules]


RULE_SETS: list[dict[str, Any]] = [
    {"name": "Purchase Order - Submit", "doctype": "Purchase Order", "operation": "Submit",
     "description": "Approving a Purchase Order (workflow action Approve).",
     "rules": _rows(PO_SUBMIT_ACTION_ALLOWED, PO_SUBMIT_DRAFT_READY, PO_SUBMIT_PRICE_CHANGE_REVIEW,
                    PO_SUBMIT_SUPPLIER_NOTIFICATION, PO_SUBMIT_EXPLICIT, PO_SUBMIT_READBACK, PO_SUBMIT_EMAIL_NOT_VERIFIED)},
    {"name": "Purchase Order - Update", "doctype": "Purchase Order", "operation": "Update",
     "description": "Editing a Draft or Pending Approval order, Submit for approval and Reject.",
     "rules": _rows(PO_UPDATE_TARGET_EDITABLE, PO_UPDATE_ACTION_ALLOWED, PO_UPDATE_DATE_VALID,
                    PO_UPDATE_FORBIDDEN_FIELDS, PO_UPDATE_REJECT_CONFIRM, PO_UPDATE_READBACK)},
    {"name": "Purchase Order - Cancel", "doctype": "Purchase Order", "operation": "Cancel",
     "description": "Cancelling an Approved Purchase Order.",
     "rules": _rows(PO_CANCEL_ACTION_ALLOWED, PO_CANCEL_NO_RECEIPTS, PO_CANCEL_NO_INVOICES,
                    PO_CANCEL_LINKED_SALES_ORDERS, PO_CANCEL_CONFIRM, PO_CANCEL_READBACK)},
    {"name": "Sales Order - Submit", "doctype": "Sales Order", "operation": "Submit",
     "description": "Approving a Sales Order (workflow action Approve).",
     "rules": _rows(SO_SUBMIT_ACTION_ALLOWED, SO_SUBMIT_DRAFT_READY, SO_SUBMIT_BRAND_LINE_NO_AUTO_PO,
                    SO_SUBMIT_EXPLICIT, SO_SUBMIT_READBACK)},
    {"name": "Sales Order - Update", "doctype": "Sales Order", "operation": "Update",
     "description": "Editing a Draft or Pending Approval order, Submit for approval and Reject.",
     "rules": _rows(SO_UPDATE_TARGET_EDITABLE, SO_UPDATE_ACTION_ALLOWED, SO_UPDATE_DATE_VALID,
                    SO_UPDATE_FORBIDDEN_FIELDS, SO_UPDATE_REJECT_CONFIRM, SO_UPDATE_READBACK)},
    {"name": "Sales Order - Cancel", "doctype": "Sales Order", "operation": "Cancel",
     "description": "Cancelling an Approved Sales Order.",
     "rules": _rows(SO_CANCEL_ACTION_ALLOWED, SO_CANCEL_NO_LIVE_DOCUMENTS, SO_CANCEL_LINKED_PURCHASE_ORDERS,
                    SO_CANCEL_CONFIRM, SO_CANCEL_READBACK)},
    {"name": "Pick List - Submit", "doctype": "Pick List", "operation": "Submit",
     "description": "Submit & Send a Draft Pick List.",
     "rules": _rows(PL_SUBMIT_ACTION_ALLOWED, PL_SUBMIT_READY, PL_SUBMIT_EXPLICIT, PL_SUBMIT_READBACK)},
    {"name": "Pick List - Update", "doctype": "Pick List", "operation": "Update",
     "description": "Confirmed Picked on a Pick List that is Sent for Pickup.",
     "rules": _rows(PL_UPDATE_ACTION_ALLOWED, PL_UPDATE_FULLY_PICKED, PL_UPDATE_EXPLICIT, PL_UPDATE_READBACK)},
    {"name": "Pick List - Cancel", "doctype": "Pick List", "operation": "Cancel",
     "description": "Cancelling a Pick List that is Sent for Pickup or Items Picked.",
     "rules": _rows(PL_CANCEL_ACTION_ALLOWED, PL_CANCEL_NO_LIVE_DELIVERY_NOTE, PL_CANCEL_INVENTORY_SYNC_NOTICE,
                    PL_CANCEL_CONFIRM, PL_CANCEL_READBACK)},
]

ADDITIONS: list[dict[str, Any]] = [
    {"name": "Delivery Note - Submit", "rules": _rows(DN_SUBMIT_EXPLICIT)},
    {"name": "Sales Invoice - Submit", "rules": _rows(SI_SUBMIT_EXPLICIT)},
    {"name": "Purchase Order - Create", "rules": _rows(PO_BRAND_FIELDS_FORBIDDEN)},
]


def seed_order_lifecycle_rule_sets(force: bool = False) -> dict[str, list[str]]:
    return common.seed(RULE_SETS, ADDITIONS, force=force)
