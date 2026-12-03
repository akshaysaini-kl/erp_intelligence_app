"""Rule sets for the receiving flow: Purchase Receipt (QC, returns) and the putaway Stock Entry.

Workflow "Purchase Receipt" (read from erp.localhost): Draft -Submit for QC-> Pending QC
(0->0, Update); Pending QC -Complete QC-> Pending Putaway (0->1, Submit); Pending Putaway or
Completed -Cancel-> Cancelled (1->2). Roles on every transition: Warehouse User, Purchase
Manager, Purchase User. Completed is set only by a submitted putaway Stock Entry.

Workflow "Stock Entry": Draft -Submit-> Pending Scanning (0->1, Submit); Pending Scanning
-Complete Scanning-> Completed (1->1, Update); Pending Scanning / Completed -Cancel->
Cancelled (1->2). Role "All" everywhere, so the workflow gives no control; the rules do.

Site values (warehouse flag fields, state names, the batch label field) are in the
assignment overrides.
"""

from typing import Any

from erp_intelligence.services.business_rules.pilots import common
from erp_intelligence.services.business_rules.pilots.common import COMMIT, CRITICAL, POST, PRE, WARNING

PR_ROLES = ["Warehouse User", "Purchase Manager", "Purchase User"]
SE_ROLES = ["All"]

PR_SUBMIT_FOR_QC = {"from": "Draft", "action": "Submit for QC", "to": "Pending QC", "roles": PR_ROLES}
PR_COMPLETE_QC = {"from": "Pending QC", "action": "Complete QC", "to": "Pending Putaway", "roles": PR_ROLES}
PR_CANCEL = [
    {"from": "Pending Putaway", "action": "Cancel", "to": "Cancelled", "roles": PR_ROLES},
    {"from": "Completed", "action": "Cancel", "to": "Cancelled", "roles": PR_ROLES},
]
SE_SUBMIT = {"from": "Draft", "action": "Submit", "to": "Pending Scanning", "roles": SE_ROLES}
SE_COMPLETE_SCANNING = {"from": "Pending Scanning", "action": "Complete Scanning", "to": "Completed", "roles": SE_ROLES}
SE_CANCEL = [
    {"from": "Pending Scanning", "action": "Cancel", "to": "Cancelled", "roles": SE_ROLES},
    {"from": "Completed", "action": "Cancel", "to": "Cancelled", "roles": SE_ROLES},
]

RETURN_ONLY = {"only_when": {"is_return": True}}
NOT_RETURN = {"skip_when": {"is_return": True}}


def _ev(tag: str, section: str, note: str) -> dict[str, str]:
    return {"source": "kindlife_app receiving flow", "section": section, "tag": tag, "note": note}


def _rule(code, name, category, stage, key, description, *, severity=CRITICAL, blocking=True, parameters=None):
    """A stock_flow rule; declares the applicability parameters every stock_flow evaluator accepts."""
    return common.rule(code, name, category, stage, key, description, severity=severity, blocking=blocking,
                       parameters={**common.APPLICABILITY, **(parameters or {})})


# ================================================================ Purchase Receipt rules

PR_SUPPLIER_RESOLVES_ONE = common.rule(
    "PR_SUPPLIER_RESOLVES_ONE", "Supplier resolves to exactly one record", "Resolution", PRE,
    "purchase_order.supplier_resolves_exactly_one",
    "The supplier must be an exact Supplier ID. Near matches are offered, never picked.",
)
PR_SUPPLIER_ENABLED = common.rule(
    "PR_SUPPLIER_ENABLED", "Supplier is enabled", "Eligibility", PRE, "purchase_order.supplier_enabled",
    "A disabled supplier cannot be received from.",
)
PR_INTERNAL_SUPPLIER_STOP = _rule(
    "PR_INTERNAL_SUPPLIER_STOP", "Internal supplier receipt stops and asks", "Eligibility", PRE,
    "stock_flow.internal_supplier_stop",
    "Internal-supplier receipts take their warehouses from the linked Delivery Note. Stop and ask.",
    parameters={"confirmation_key": "internal_supplier_receipt_acknowledged"},
)
PR_PO_LINKS_VALID = _rule(
    "PR_PO_LINKS_VALID", "Rows link to one approved, open Purchase Order", "Resolution", PRE,
    "stock_flow.receipt_po_links_valid",
    "One PO, submitted and Approved, status To Receive (and Bill), same supplier and company, not "
    "brand-fulfilled; every row names a line of it for the same item, no drop-ship line.",
    parameters={"approved_states": None, "open_statuses": ["To Receive and Bill", "To Receive"],
                "brand_flag_field": None, "single_purchase_order": True, "rows_from": "payload", **NOT_RETURN},
)
PR_QTY_WITHIN_PENDING = _rule(
    "PR_QTY_WITHIN_PENDING", "Received quantity within the PO pending quantity", "Quantity", PRE,
    "stock_flow.receipt_qty_within_pending",
    "Accepted + rejected qty per PO line is at most line qty - received qty, plus the Item or site "
    "over-receipt allowance.",
    parameters={"over_receipt_allowance_percent": None, "rows_from": "payload", **NOT_RETURN},
)
PR_WAREHOUSES_VALID = _rule(
    "PR_WAREHOUSES_VALID", "Accepted warehouses are usable QC warehouses", "Eligibility", PRE,
    "stock_flow.receipt_warehouses_valid",
    "Row warehouse (or set_warehouse) exists, is not a group or disabled, belongs to the company and is "
    "flagged as a QC warehouse (not required on returns).",
    parameters={"qc_flag_field": None, "qc_flag_on_returns": False, "require_set_warehouse": False},
)
PR_REJECTED_QTY_CONSISTENT = _rule(
    "PR_REJECTED_QTY_CONSISTENT", "Rejected quantities are consistent", "Quantity", PRE,
    "stock_flow.receipt_rejected_qty_consistent",
    "received = accepted + rejected; rejected rows need a rejected warehouse, flagged as one (policy), "
    "different from the accepted warehouse. On Update the sent rows are overlaid on the stored rows.",
    parameters={"rejected_flag_field": None},
)
PR_BATCH_NEEDED_LATER = _rule(
    "PR_BATCH_NEEDED_LATER", "Batch numbers will be needed at Complete QC", "Quantity", PRE,
    "stock_flow.receipt_batch_mandatory",
    "Batch-tracked rows without batch_no can be saved now, but Complete QC refuses them.",
    severity=WARNING, blocking=False, parameters={"rows_from": "payload", "missing_status": "warning"},
)
PR_RETURN_SOURCE_ELIGIBLE = _rule(
    "PR_RETURN_SOURCE_ELIGIBLE", "Return source is a submitted receipt of the supplier", "Eligibility", PRE,
    "stock_flow.return_source_eligible",
    "Return: return_against is submitted, not a return, same supplier and company.",
    parameters=dict(RETURN_ONLY),
)
PR_RETURN_QTY_VALID = _rule(
    "PR_RETURN_QTY_VALID", "Return quantities are negative and returnable", "Quantity", PRE,
    "stock_flow.return_qty_valid",
    "Return: quantities are negative and at most custom_total_returnable_qty (or the source row "
    "received - returned).",
    parameters=dict(RETURN_ONLY),
)
PR_RETURN_ROW_LINKAGE = _rule(
    "PR_RETURN_ROW_LINKAGE", "Return rows link to their source rows", "Resolution", PRE,
    "stock_flow.return_row_linkage",
    "Return: every row has purchase_receipt_item of a row of return_against with the same item.",
    parameters=dict(RETURN_ONLY),
)
PR_DUPLICATE_RECEIPT_GUARD = _rule(
    "PR_DUPLICATE_RECEIPT_GUARD", "No other open receipt covers the same PO lines", "Duplicate Control", COMMIT,
    "stock_flow.receipt_duplicate_guard",
    "Another Draft or Pending QC receipt with the same purchase_order_item asks the user.",
    parameters={"open_states": ["Draft", "Pending QC"], "confirmation_key": "duplicate_receipt_acknowledged",
                **NOT_RETURN},
)
PR_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "PR_FORBIDDEN_PAYLOAD_FIELDS", "Server-owned receipt fields are not sent",
    ["name", *common.SERVER_FIELDS, *common.WORKFLOW_FIELDS, "per_billed", "per_returned"],
    # custom_total_returnable_qty and return_qty_from_rejected_warehouse are filled by kindlife's
    # make_custom_purchase_return for returns, so they are allowed on Create.
    item_fields=["name", "parent", "parenttype", "parentfield", "idx", "docstatus", "serial_and_batch_bundle",
                 "rejected_serial_and_batch_bundle", "received_stock_qty", "returned_qty"],
)
PR_POST_CREATION_READBACK = common.readback(
    "PR_POST_CREATION_READBACK", "Created receipt is a Draft and matches the request",
    expected={"docstatus": 0, "workflow_state": "Draft"}, tables=["items"],
)

# Update (field edits in Draft / Pending QC, and Submit for QC)
PR_UPDATE_STATE_EDITABLE = common.state_is(
    "PR_UPDATE_STATE_EDITABLE", "Receipt is still editable",
    {"docstatus": 0, "workflow_state": ["Draft", "Pending QC"]},
    explanation="Only a Draft or Pending QC receipt can be edited. After Complete QC it is submitted.",
)
PR_UPDATE_ACTION_ALLOWED = common.action_allowed(
    "PR_UPDATE_ACTION_ALLOWED", "Only Submit for QC through Update", [PR_SUBMIT_FOR_QC], optional=True,
    evidence=_ev("W", "Workflow Purchase Receipt", "Complete QC is a Submit and Cancel a Cancel; Completed is "
                 "never set by the assistant."),
)
PR_UPDATE_FORBIDDEN_FIELDS = common.forbidden(
    "PR_UPDATE_FORBIDDEN_FIELDS", "Server-owned receipt fields are not edited",
    [*common.SERVER_FIELDS, *common.WORKFLOW_FIELDS, "per_billed", "per_returned", "is_return", "return_against"],
    item_fields=["parent", "parenttype", "parentfield", "idx", "docstatus", "serial_and_batch_bundle",
                 "rejected_serial_and_batch_bundle", "custom_total_returnable_qty",
                 "return_qty_from_rejected_warehouse", "received_stock_qty", "returned_qty"],
)
PR_UPDATE_READBACK = common.readback(
    "PR_UPDATE_READBACK", "Edited receipt reads back as sent",
    expected={"docstatus": 0}, expected_after_action={"Submit for QC": {"workflow_state": "Pending QC"}},
)

# Submit (Complete QC)
PR_SUBMIT_ACTION_ALLOWED = common.action_allowed(
    "PR_SUBMIT_ACTION_ALLOWED", "Complete QC is allowed", [PR_COMPLETE_QC],
)
PR_SUBMIT_BATCH_MANDATORY = _rule(
    "PR_SUBMIT_BATCH_MANDATORY", "Batch-tracked rows have a batch number", "Quantity", PRE,
    "stock_flow.receipt_batch_mandatory",
    "check_batch_no refuses Complete QC while a batch-tracked row has no batch_no.",
    parameters={"rows_from": "stored", "missing_status": "fail"},
)
PR_SUBMIT_PO_STILL_OPEN = _rule(
    "PR_SUBMIT_PO_STILL_OPEN", "Linked Purchase Order is still approved and open", "Eligibility", PRE,
    "stock_flow.receipt_po_links_valid",
    "The stored rows still link to one submitted, Approved, open PO (a cancelled PO makes Complete QC fail "
    "with CancelledLinkError). Not applicable to returns.",
    parameters={"approved_states": None, "open_statuses": ["To Receive and Bill", "To Receive"],
                "brand_flag_field": None, "single_purchase_order": True, "rows_from": "stored"},
)
PR_SUBMIT_QTY_WITHIN_PENDING = _rule(
    "PR_SUBMIT_QTY_WITHIN_PENDING", "Stored quantities still fit the PO", "Quantity", PRE,
    "stock_flow.receipt_qty_within_pending",
    "Complete QC adds the stored accepted + rejected qty to the PO line; ERPNext refuses an over-receipt "
    "(OverAllowanceError). Not applicable to returns.",
    parameters={"over_receipt_allowance_percent": None, "rows_from": "stored"},
)
PR_SUBMIT_RETURN_SERIALS_NOT_LOCKED = _rule(
    "PR_SUBMIT_RETURN_SERIALS_NOT_LOCKED", "Returned serials are not locked in scanning", "Quantity", PRE,
    "stock_flow.return_serials_not_locked",
    "For a stored return: no serial is in a submitted Stock Entry still in the scanning state.",
    parameters={"locking_state": None},
)
PR_SUBMIT_QC_OUTCOME_STATED = _rule(
    "PR_SUBMIT_QC_OUTCOME_STATED", "The user confirms the QC quantities", "Quantity", COMMIT,
    "stock_flow.qc_outcome_confirmation",
    "Lists the stored accepted and rejected qty per row and asks for confirmation; never assumes all accepted.",
    parameters={"confirmation_key": "qc_quantities_confirmed"},
)
PR_SUBMIT_EXPLICIT = common.explicit(
    "PR_SUBMIT_EXPLICIT", "Complete QC only on explicit instruction", "complete_qc_requested",
    "Complete QC of {name}: this submits the receipt and posts stock into the QC and rejected warehouses.",
)
PR_SUBMIT_READBACK = common.readback(
    "PR_SUBMIT_READBACK", "Receipt is submitted and Pending Putaway",
    expected={"docstatus": 1, "workflow_state": "Pending Putaway"}, compare_payload=False,
)
PR_SUBMIT_STOCK_POSTED = common.ledger("PR_SUBMIT_STOCK_POSTED", "Receipt stock ledger posted", "stock")
PR_SUBMIT_PUTAWAY_REMINDER = common.notice(
    "PR_SUBMIT_PUTAWAY_REMINDER", "Putaway is still needed",
    "{name} is received into the QC warehouse but not yet in racks. A putaway Stock Entry is still needed; "
    "it marks the receipt Completed when submitted.",
)

# Cancel
PR_CANCEL_ACTION_ALLOWED = common.action_allowed("PR_CANCEL_ACTION_ALLOWED", "Cancel is allowed", PR_CANCEL)
PR_CANCEL_NO_SUBMITTED_PUTAWAY = common.no_live(
    "PR_CANCEL_NO_SUBMITTED_PUTAWAY", "No submitted putaway Stock Entry",
    [{"doctype": "Stock Entry", "child_doctype": "Stock Entry Detail", "field": "reference_purchase_receipt",
      "live_docstatuses": [1], "label": "putaway Stock Entry",
      "hint": "Cancel the putaway first; cancelling it sets the receipt back to Pending Putaway."}],
)
PR_CANCEL_NO_PURCHASE_INVOICE = common.no_live(
    "PR_CANCEL_NO_PURCHASE_INVOICE", "No live Purchase Invoice bills the receipt",
    [{"doctype": "Purchase Invoice", "child_doctype": "Purchase Invoice Item", "field": "purchase_receipt",
      "live_docstatuses": [0, 1], "label": "Purchase Invoice"}],
)
PR_CANCEL_NO_LIVE_RETURN = common.no_live(
    "PR_CANCEL_NO_LIVE_RETURN", "No live return against the receipt",
    [{"doctype": "Purchase Receipt", "field": "return_against", "live_docstatuses": [0, 1],
      "label": "purchase return"}],
)
PR_CANCEL_CONFIRM = common.explicit(
    "PR_CANCEL_CONFIRM", "Cancel only on explicit confirmation", "cancel_purchase_receipt_confirmed",
    "Cancel {name}: this reverses its stock in the QC and rejected warehouses and reopens the PO quantity.",
)
PR_CANCEL_READBACK = common.readback(
    "PR_CANCEL_READBACK", "Receipt is cancelled",
    expected={"docstatus": 2, "workflow_state": "Cancelled"}, compare_payload=False,
)
PR_CANCEL_STOCK_REVERSED = common.ledger("PR_CANCEL_STOCK_REVERSED", "Receipt stock ledger reversed", "stock", "reversed")

# ===================================================================== Stock Entry rules

SE_PURPOSE_SUPPORTED = common.rule(
    "SE_PURPOSE_SUPPORTED", "Purpose is supported", "Eligibility", PRE, "generic.field_values",
    "Only Material Transfer and Material Receipt entries are handled (policy). Issue, Manufacture and "
    "Repack stop. stock_entry_type is mandatory; purpose is fetched from it.",
    parameters={"fields": {"stock_entry_type": ["Material Transfer", "Material Receipt"],
                           "purpose": ["Material Transfer", "Material Receipt"]},
                "required": ["stock_entry_type"],
                "evidence": _ev("P", "Stock Entry purposes", "The putaway flow uses Material Transfer.")},
)
SE_PUTAWAY_RECEIPT_VALID = _rule(
    "SE_PUTAWAY_RECEIPT_VALID", "Putaway references one receipt waiting for putaway", "Resolution", PRE,
    "stock_flow.putaway_receipt_valid",
    "All referencing rows name one receipt (row 1 included); it is submitted, Pending Putaway, not a return; "
    "purpose Material Transfer. Not checked by the server: policy.",
    parameters={"receipt_states": None, "putaway_purposes": ["Material Transfer"], "rows_from": "payload"},
)
SE_SOURCE_IS_RECEIPT_WAREHOUSE = _rule(
    "SE_SOURCE_IS_RECEIPT_WAREHOUSE", "Putaway source is the receipt warehouse", "Resolution", PRE,
    "stock_flow.putaway_source_matches_receipt",
    "Each putaway row's item is on the receipt and s_warehouse is the receipt row warehouse.",
    parameters={"rows_from": "payload"},
)
SE_ROWS_VALID = _rule(
    "SE_ROWS_VALID", "Rows have quantities and usable warehouses", "Eligibility", PRE,
    "stock_flow.entry_rows_valid",
    "qty > 0; source required for transfers, target for transfers and receipts; source != target; "
    "warehouses exist, not group, not disabled, of the company; putaway targets not QC / rejected.",
    parameters={"rows_from": "payload", "source_required_purposes": ["Material Transfer"],
                "target_required_purposes": ["Material Transfer", "Material Receipt"],
                "putaway_target_forbidden_flags": []},
)
SE_PUTAWAY_QTY_WITHIN_RECEIPT = _rule(
    "SE_PUTAWAY_QTY_WITHIN_RECEIPT", "Putaway quantity within the receipt", "Quantity", PRE,
    "stock_flow.putaway_qty_within_receipt",
    "Per item: putaway qty <= receipt accepted qty - qty moved by submitted entries. Draft entries for the "
    "same receipt are a warning. Policy: the server does not check it.",
    parameters={"rows_from": "payload"},
)
SE_BATCH_BELONGS_TO_ITEM = _rule(
    "SE_BATCH_BELONGS_TO_ITEM", "Batches belong to their items (advisory)", "Quantity", PRE,
    "stock_flow.batch_belongs_to_item",
    "The server checks this only at submit, so at create a mismatch is a warning with the fix.",
    parameters={"rows_from": "payload", "mismatch_status": "warning", "batch_label_field": None},
)
SE_NO_DUPLICATE_ROWS = _rule(
    "SE_NO_DUPLICATE_ROWS", "No duplicate item / batch / source rows", "Duplicate Control", PRE,
    "stock_flow.no_duplicate_entry_rows",
    "Mirrors validate_duplicate_rows (every save), skipped for putaway-rule receipt entries.",
    parameters={"rows_from": "payload"},
)
SE_STOCK_AVAILABLE = _rule(
    "SE_STOCK_AVAILABLE", "Source warehouses hold the stock", "Quantity", PRE, "stock_flow.stock_available",
    "Bin.actual_qty per item and source warehouse covers the summed row quantities.",
    parameters={"rows_from": "payload"},
)
SE_PARTIAL_PUTAWAY_CONFIRM = _rule(
    "SE_PARTIAL_PUTAWAY_CONFIRM", "Partial putaway needs approval", "Quantity", COMMIT,
    "stock_flow.partial_putaway_confirmation",
    "Moving less than the receipt still holds asks: the submit still marks the receipt Completed.",
    parameters={"rows_from": "payload", "confirmation_key": "partial_putaway_confirmed"},
)
SE_SKIP_SCANNING_FLAG = common.rule(
    "SE_SKIP_SCANNING_FLAG", "Skipping barcode scanning needs approval", "Payload Safety", COMMIT,
    "generic.flag_requires_confirmation",
    "custom_skip_barcode_scanning bypasses the serial scanning check at submit.",
    parameters={"when": {"custom_skip_barcode_scanning": True}, "confirmation_key": "skip_scanning_confirmed",
                "message": "custom_skip_barcode_scanning is set: submit will not check that every serial was scanned.",
                "evidence": _ev("C", "StockEntryExtends.validate_scanning_complete", "Returns early when the flag is set.")},
)
_SE_ITEM_FORBIDDEN = ["parent", "parenttype", "parentfield", "idx", "docstatus", "custom_scanned_qty",
                      "custom_scanned_serial_no", "serial_and_batch_bundle", "putaway_rule"]
SE_FORBIDDEN_PAYLOAD_FIELDS = common.forbidden(
    "SE_FORBIDDEN_PAYLOAD_FIELDS", "Scanning- and server-owned entry fields are not sent",
    ["name", *common.SERVER_FIELDS, *common.WORKFLOW_FIELDS, "custom_scan_serial_no"],
    item_fields=["name", *_SE_ITEM_FORBIDDEN],
)
SE_POST_CREATION_READBACK = common.readback(
    "SE_POST_CREATION_READBACK", "Created entry is a Draft and matches the request",
    expected={"docstatus": 0, "workflow_state": "Draft"},
)

# Submit (Draft -> Pending Scanning)
SE_SUBMIT_ACTION_ALLOWED = common.action_allowed("SE_SUBMIT_ACTION_ALLOWED", "Submit is allowed", [SE_SUBMIT])
SE_SUBMIT_BATCH_MATCH = _rule(
    "SE_SUBMIT_BATCH_MATCH", "Batches belong to their items", "Quantity", PRE, "stock_flow.batch_belongs_to_item",
    "validate_batch_item_match refuses the submit when a row's batch belongs to another item.",
    parameters={"rows_from": "stored", "mismatch_status": "fail", "batch_label_field": None},
)
SE_SUBMIT_SCANNING_COMPLETE = _rule(
    "SE_SUBMIT_SCANNING_COMPLETE", "Scanning is complete", "Quantity", PRE, "stock_flow.scanning_complete",
    "Serial-tracked or bundled rows need scanned qty = qty unless custom_skip_barcode_scanning (on_submit).",
)
SE_SUBMIT_STOCK_AVAILABLE = _rule(
    "SE_SUBMIT_STOCK_AVAILABLE", "Source warehouses still hold the stock", "Quantity", PRE,
    "stock_flow.stock_available", "Bin.actual_qty covers the stored rows.", parameters={"rows_from": "stored"},
)
SE_SUBMIT_EXPLICIT = common.explicit(
    "SE_SUBMIT_EXPLICIT", "Submit only on explicit instruction", "submit_stock_entry_requested",
    "Submit {name}: this moves stock and, for a putaway, marks the receipt Completed.",
)
SE_SUBMIT_READBACK = common.readback(
    "SE_SUBMIT_READBACK", "Entry is submitted and Pending Scanning",
    expected={"docstatus": 1, "workflow_state": "Pending Scanning"}, compare_payload=False,
)
SE_SUBMIT_STOCK_POSTED = common.ledger("SE_SUBMIT_STOCK_POSTED", "Entry stock ledger posted", "stock")
SE_SUBMIT_RECEIPT_COMPLETED = _rule(
    "SE_SUBMIT_RECEIPT_COMPLETED", "Putaway receipt is Completed", "Verification", POST,
    "stock_flow.putaway_receipt_completed",
    "After a putaway submit the receipt should be Completed and fully moved; otherwise a warning.",
    severity=WARNING, blocking=False, parameters={"expected_state": None},
)

# Update (field edits in Draft, Complete Scanning)
SE_UPDATE_STATE_ALLOWED = common.state_is(
    "SE_UPDATE_STATE_ALLOWED", "Entry is Draft or Pending Scanning",
    {"workflow_state": ["Draft", "Pending Scanning"], "docstatus": [0, 1]},
)
SE_UPDATE_FIELD_EDIT_DRAFT_ONLY = common.state_is(
    "SE_UPDATE_FIELD_EDIT_DRAFT_ONLY", "Field edits only on a Draft entry", {"docstatus": 0},
    explanation="A submitted entry changes only through a workflow action.",
    only_when_options={"workflow_action": False},
)
SE_UPDATE_ACTION_ALLOWED = common.action_allowed(
    "SE_UPDATE_ACTION_ALLOWED", "Only Complete Scanning through Update", [SE_COMPLETE_SCANNING], optional=True,
)
SE_UPDATE_SCANNING_COMPLETE = _rule(
    "SE_UPDATE_SCANNING_COMPLETE", "Scanning is complete before Complete Scanning", "Quantity", PRE,
    "stock_flow.scanning_complete",
    "Policy: the server does not check Complete Scanning; a warning when scanned qty differs from qty.",
    severity=WARNING, blocking=False,
    parameters={"only_when_options": {"workflow_action": ["Complete Scanning"]}},
)
SE_UPDATE_EXPLICIT = common.explicit(
    "SE_UPDATE_EXPLICIT", "Complete Scanning only on explicit instruction", "complete_scanning_requested",
    "Complete Scanning of {name}: any role may do this, the workflow does not check the scans.",
    only_when_options={"workflow_action": ["Complete Scanning"]},
)
SE_UPDATE_FORBIDDEN_FIELDS = common.forbidden(
    "SE_UPDATE_FORBIDDEN_FIELDS", "Scanning- and server-owned entry fields are not edited",
    [*common.SERVER_FIELDS, *common.WORKFLOW_FIELDS, "custom_scan_serial_no"],
    item_fields=_SE_ITEM_FORBIDDEN,
)
SE_UPDATE_READBACK = common.readback(
    "SE_UPDATE_READBACK", "Edited entry reads back as sent",
    expected_after_action={"Complete Scanning": {"docstatus": 1, "workflow_state": "Completed"}},
)

# Cancel
SE_CANCEL_ACTION_ALLOWED = common.action_allowed("SE_CANCEL_ACTION_ALLOWED", "Cancel is allowed", SE_CANCEL)
SE_CANCEL_RECEIPT_REVERT_NOTICE = _rule(
    "SE_CANCEL_RECEIPT_REVERT_NOTICE", "Cancelling reverts the receipt to Pending Putaway", "Verification", PRE,
    "stock_flow.receipt_revert_notice",
    "Warns that the receipt goes back to Pending Putaway, even if another putaway is still submitted.",
    severity=WARNING, blocking=False, parameters={"revert_state": None},
)
SE_CANCEL_CONFIRM = common.explicit(
    "SE_CANCEL_CONFIRM", "Cancel only on explicit confirmation", "cancel_stock_entry_confirmed",
    "Cancel {name}: this moves the stock back to the source warehouses.",
)
SE_CANCEL_READBACK = common.readback(
    "SE_CANCEL_READBACK", "Entry is cancelled",
    expected={"docstatus": 2, "workflow_state": "Cancelled"}, compare_payload=False,
)
SE_CANCEL_STOCK_REVERSED = common.ledger("SE_CANCEL_STOCK_REVERSED", "Entry stock ledger reversed", "stock", "reversed")

# ====================================================================== site overrides

QC_FLAG = {"qc_flag_field": "custom_is_qc_warehouse", "require_set_warehouse": True}
ALLOWANCE = {"over_receipt_allowance_percent": 0}
REJECTED_FLAG = {"rejected_flag_field": "is_rejected_warehouse"}
APPROVED_PO = {"approved_states": ["Approved"], "brand_flag_field": "custom_is_brand_fulfilled"}
PENDING_PUTAWAY = {"receipt_states": ["Pending Putaway"]}
BATCH_LABEL = {"batch_label_field": "custom_batch_no"}
PUTAWAY_TARGETS = {"putaway_target_forbidden_flags": ["custom_is_qc_warehouse", "is_rejected_warehouse"]}

RULE_SETS: list[dict[str, Any]] = [
    {
        "name": "Purchase Receipt - Create",
        "doctype": "Purchase Receipt",
        "operation": "Create",
        "description": "Draft goods receipt against an approved Purchase Order into the QC warehouse, and "
        "purchase returns (is_return).",
        "rules": [
            (PR_SUPPLIER_RESOLVES_ONE, None),
            (PR_SUPPLIER_ENABLED, None),
            (PR_INTERNAL_SUPPLIER_STOP, None),
            (PR_PO_LINKS_VALID, APPROVED_PO),
            (PR_QTY_WITHIN_PENDING, ALLOWANCE),
            (PR_WAREHOUSES_VALID, QC_FLAG),
            (PR_REJECTED_QTY_CONSISTENT, REJECTED_FLAG),
            (PR_BATCH_NEEDED_LATER, None),
            (PR_RETURN_SOURCE_ELIGIBLE, None),
            (PR_RETURN_QTY_VALID, None),
            (PR_RETURN_ROW_LINKAGE, None),
            (PR_DUPLICATE_RECEIPT_GUARD, None),
            (PR_FORBIDDEN_PAYLOAD_FIELDS, None),
            (PR_POST_CREATION_READBACK, None),
        ],
    },
    {
        "name": "Purchase Receipt - Update",
        "doctype": "Purchase Receipt",
        "operation": "Update",
        "description": "Field edits of a Draft / Pending QC receipt and the Submit for QC action.",
        "rules": [
            (PR_UPDATE_STATE_EDITABLE, None),
            (PR_UPDATE_ACTION_ALLOWED, None),
            (PR_REJECTED_QTY_CONSISTENT, REJECTED_FLAG),
            (PR_UPDATE_FORBIDDEN_FIELDS, None),
            (PR_UPDATE_READBACK, None),
        ],
    },
    {
        "name": "Purchase Receipt - Submit",
        "doctype": "Purchase Receipt",
        "operation": "Submit",
        "description": "Complete QC (Pending QC to Pending Putaway): posts stock into the QC and rejected warehouses.",
        "rules": [
            (PR_SUBMIT_ACTION_ALLOWED, None),
            (PR_SUBMIT_BATCH_MANDATORY, None),
            (PR_SUBMIT_PO_STILL_OPEN, APPROVED_PO),
            (PR_SUBMIT_QTY_WITHIN_PENDING, ALLOWANCE),
            (PR_SUBMIT_RETURN_SERIALS_NOT_LOCKED, {"locking_state": "Pending Scanning"}),
            (PR_SUBMIT_QC_OUTCOME_STATED, None),
            (PR_SUBMIT_EXPLICIT, None),
            (PR_SUBMIT_READBACK, None),
            (PR_SUBMIT_STOCK_POSTED, None),
            (PR_SUBMIT_PUTAWAY_REMINDER, None),
        ],
    },
    {
        "name": "Purchase Receipt - Cancel",
        "doctype": "Purchase Receipt",
        "operation": "Cancel",
        "description": "Cancel a Pending Putaway or Completed receipt once nothing depends on it.",
        "rules": [
            (PR_CANCEL_ACTION_ALLOWED, None),
            (PR_CANCEL_NO_SUBMITTED_PUTAWAY, None),
            (PR_CANCEL_NO_PURCHASE_INVOICE, None),
            (PR_CANCEL_NO_LIVE_RETURN, None),
            (PR_CANCEL_CONFIRM, None),
            (PR_CANCEL_READBACK, None),
            (PR_CANCEL_STOCK_REVERSED, None),
        ],
    },
    {
        "name": "Stock Entry - Create",
        "doctype": "Stock Entry",
        "operation": "Create",
        "description": "Draft putaway (Material Transfer from the QC warehouse, linked by row "
        "reference_purchase_receipt), transfer or receipt entry.",
        "rules": [
            (SE_PURPOSE_SUPPORTED, None),
            (SE_PUTAWAY_RECEIPT_VALID, PENDING_PUTAWAY),
            (SE_SOURCE_IS_RECEIPT_WAREHOUSE, None),
            (SE_ROWS_VALID, PUTAWAY_TARGETS),
            (SE_PUTAWAY_QTY_WITHIN_RECEIPT, None),
            (SE_BATCH_BELONGS_TO_ITEM, BATCH_LABEL),
            (SE_NO_DUPLICATE_ROWS, None),
            (SE_STOCK_AVAILABLE, None),
            (SE_PARTIAL_PUTAWAY_CONFIRM, None),
            (SE_SKIP_SCANNING_FLAG, None),
            (SE_FORBIDDEN_PAYLOAD_FIELDS, None),
            (SE_POST_CREATION_READBACK, None),
        ],
    },
    {
        "name": "Stock Entry - Submit",
        "doctype": "Stock Entry",
        "operation": "Submit",
        "description": "Submit (Draft to Pending Scanning): moves stock; a putaway marks its receipt Completed.",
        "rules": [
            (SE_SUBMIT_ACTION_ALLOWED, None),
            (SE_SUBMIT_BATCH_MATCH, BATCH_LABEL),
            (SE_SUBMIT_SCANNING_COMPLETE, None),
            (SE_SUBMIT_STOCK_AVAILABLE, None),
            (SE_SUBMIT_EXPLICIT, None),
            (SE_SUBMIT_READBACK, None),
            (SE_SUBMIT_STOCK_POSTED, None),
            (SE_SUBMIT_RECEIPT_COMPLETED, {"expected_state": "Completed"}),
        ],
    },
    {
        "name": "Stock Entry - Update",
        "doctype": "Stock Entry",
        "operation": "Update",
        "description": "Field edits of a Draft entry and the Complete Scanning action.",
        "rules": [
            (SE_UPDATE_STATE_ALLOWED, None),
            (SE_UPDATE_FIELD_EDIT_DRAFT_ONLY, None),
            (SE_UPDATE_ACTION_ALLOWED, None),
            (SE_UPDATE_SCANNING_COMPLETE, None),
            (SE_UPDATE_EXPLICIT, None),
            (SE_UPDATE_FORBIDDEN_FIELDS, None),
            (SE_UPDATE_READBACK, None),
        ],
    },
    {
        "name": "Stock Entry - Cancel",
        "doctype": "Stock Entry",
        "operation": "Cancel",
        "description": "Cancel a Pending Scanning or Completed entry; a putaway sends its receipt back to Pending Putaway.",
        "rules": [
            (SE_CANCEL_ACTION_ALLOWED, None),
            (SE_CANCEL_RECEIPT_REVERT_NOTICE, {"revert_state": "Pending Putaway"}),
            (SE_CANCEL_CONFIRM, None),
            (SE_CANCEL_READBACK, None),
            (SE_CANCEL_STOCK_REVERSED, None),
        ],
    },
]


def all_rules() -> list[dict[str, Any]]:
    """Every distinct rule of the stock-flow sets."""
    return common.all_rules(RULE_SETS)


def seed_stock_flow_rule_sets(force=False):
    return common.seed(RULE_SETS, force=force)
