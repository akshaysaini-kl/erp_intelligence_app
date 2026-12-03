"""Business Rule Sets for Purchase Invoices (supplier invoices and debit notes).

* ``Purchase Invoice - Create``: create_document makes a Draft. Supplier invoices bill one
  approved, open, B2B Purchase Order (rows carry ``purchase_order`` and ``po_detail``, as
  kindlife's ``make_purchase_invoice`` maps them). Debit notes (``is_return``) are rules in
  the same set that apply only when ``is_return`` is set; the B2C / warehouse debit notes
  of the monthly jobs are refused.
* ``Purchase Invoice - Submit``: submit_document (payload ``{name}``, execution option
  ``submit``). Purchase Invoice has no workflow on erp.localhost.

Site values (approval state, billable statuses, channel values, bill-number prefixes,
GST templates) are assignment overrides in ``SITE``. They were read on erp.localhost and
must be re-read on another site (the templates end in ``- DPL``). Seeding does not commit.
"""

from typing import Any

from erp_intelligence.services.business_rules.pilots import common
from erp_intelligence.services.business_rules.pilots.common import COMMIT, POST, PRE, WARNING, rule

SITE: dict[str, Any] = {
    "state_field": "workflow_state",
    "approved_states": ["Approved"],
    "billable_statuses": ["To Bill", "To Receive and Bill"],
    "channel_field": "custom_type",
    "allowed_channels": ["B2B"],
    "job_channels": ["B2C"],
    "job_bill_no_prefixes": ["DN-B2C-", "DN-WH-"],
    "brand_field": "custom_is_brand_fulfilled",
    "taxed_gst_categories": ["Registered Regular"],
    # Same site values as the Purchase Order pilot (PO_TAX_TREATMENT_RESOLVED override).
    "intra_state_template": "Input GST In-state - DPL",
    "inter_state_template": "Input GST Out-state - DPL",
    "confirmation_state_codes": ["27"],
    "reverse_charge_templates": ["Input GST RCM In-state - DPL", "Input GST RCM Out-state - DPL"],
}

_EVIDENCE_U = {"source": "Purchase Invoice rules", "section": "", "tag": "U",
               "note": "kindlife_app does not enforce this; ERPNext's supplier-invoice uniqueness setting is off. Unverified."}

# ------------------------------------------------------------------ Create, PRE
SUPPLIER_RESOLVES = rule(
    "PI_SUPPLIER_RESOLVES_ONE", "Supplier resolves to exactly one record", "Resolution", PRE,
    "purchase_order.supplier_resolves_exactly_one",
    "The supplier must be an exact Supplier ID. Near matches are offered, never picked.",
)
SUPPLIER_ENABLED = rule(
    "PI_SUPPLIER_ENABLED", "Supplier is enabled", "Eligibility", PRE, "purchase_order.supplier_enabled",
    "The system refuses a disabled supplier.",
)
SUPPLIER_NOT_INTERNAL = rule(
    "PI_SUPPLIER_NOT_INTERNAL", "Supplier is not an internal party", "Eligibility", PRE, "generic.link_valid",
    "Internal suppliers stop, as in the sales sets: inter-company billing is not an assistant process.",
    parameters={"links": [{"field": "supplier", "doctype": "Supplier", "conditions": {"is_internal_supplier": 0}}], "evidence": None},
)
CHANNEL_ALLOWED = rule(
    "PI_CHANNEL_ALLOWED", "Channel is B2B", "Eligibility", PRE, "generic.field_values",
    "Only B2B invoices are processed. An omitted custom_type takes the DocType default (B2B).",
    parameters={"fields": {"custom_type": None}, "required": [], "evidence": None},
)
DEBIT_NOTE_NOT_MANUAL = rule(
    "PI_DEBIT_NOTE_NOT_MANUAL", "Job debit notes are not created by the assistant", "Eligibility", PRE,
    "purchase_invoice.debit_note_not_manual",
    "A return with custom_type B2C, or a bill_no with a debit-note job prefix, is produced only by the monthly jobs.",
    parameters={"channel_field": None, "job_channels": None, "job_bill_no_prefixes": None},
)
SOURCE_PO_VALID = rule(
    "PI_SOURCE_PO_VALID", "Rows bill exactly one billable Purchase Order", "Resolution", PRE,
    "purchase_invoice.source_po_valid",
    "Not a return: every row has purchase_order and po_detail, all of one PO that is submitted, approved, "
    "open for billing, B2B, and of the same supplier and company.",
    parameters={"state_field": None, "approved_states": None, "billable_statuses": None,
                "channel_field": None, "allowed_channels": None},
)
ROW_LINKAGE = rule(
    "PI_ROW_LINKAGE", "Rows point at lines of their Purchase Order", "Resolution", PRE, "purchase_invoice.row_linkage",
    "Each po_detail is a line of the row's purchase_order with the same item.",
)
UNBILLED_AMOUNT = rule(
    "PI_UNBILLED_AMOUNT_AVAILABLE", "Unbilled amount is available", "Quantity", PRE,
    "purchase_invoice.unbilled_amount_available",
    "Row amount (qty x rate), summed per PO line, is at most the line amount minus billed_amt.",
    parameters={"amount_tolerance": "0.01"},
)
PRICES_MATCH = rule(
    "PI_PRICES_MATCH_PO", "Prices match the Purchase Order", "Pricing", PRE, "purchase_invoice.prices_match_po",
    "A rate that differs from the PO line rate needs the user's confirmation.",
    severity=WARNING, parameters={"confirmation_key": "price_differs_from_po_confirmed"},
)
RECEIVED_BEFORE_BILLED = rule(
    "PI_RECEIVED_BEFORE_BILLED", "Goods received before billing", "Quantity", PRE,
    "purchase_invoice.received_before_billed",
    "For stock items, billed quantity stays within the PO line's received_qty. Not enforced by the system, so it asks.",
    severity=WARNING, parameters={"confirmation_key": "billing_before_receipt_confirmed"},
)
BRAND_PO_STOP = rule(
    "PI_BRAND_PO_STOP", "Brand-fulfilled Purchase Order stops and asks", "Eligibility", PRE,
    "purchase_invoice.brand_po_stop",
    "A Purchase Order with custom_is_brand_fulfilled needs the user's decision.",
    severity=WARNING, parameters={"brand_field": None, "confirmation_key": "brand_fulfilled_po_confirmed"},
)
BILL_REFERENCE = rule(
    "PI_BILL_REFERENCE_PRESENT", "Supplier invoice number and date are given", "Dates", PRE, "generic.required_fields",
    "bill_no and bill_date are the supplier's invoice number and date and come from the user.",
    severity=WARNING,
    parameters={"fields": ["bill_no", "bill_date"], "mode": "input", "confirmation_key": "missing_fields_acknowledged",
                "hint": "Ask the user for the supplier's invoice number and date; never invent them.", "evidence": None},
)
BILL_DATE_ORDER = rule(
    "PI_BILL_DATE_ORDER", "Supplier invoice date is not after the posting date", "Dates", PRE, "generic.date_order",
    "ERPNext refuses a bill_date later than the posting_date.",
    parameters={"pairs": [["bill_date", "posting_date"]], "allow_equal": True, "evidence": None},
)
RETURN_SOURCE = rule(
    "PI_RETURN_SOURCE_ELIGIBLE", "Debit note source invoice is eligible", "Eligibility", PRE,
    "purchase_invoice.return_source_eligible",
    "Return only: return_against is a submitted, non-return Purchase Invoice of the same supplier and company.",
)
RETURN_QUANTITY = rule(
    "PI_RETURN_QUANTITY_VALID", "Debit note quantities are valid", "Quantity", PRE,
    "purchase_invoice.return_quantity_valid",
    "Return only: quantities are negative and within what the source invoice row has left to return.",
)

# --------------------------------------------------------------- Create, COMMIT
DUPLICATE_BILL_NO = rule(
    "PI_DUPLICATE_BILL_NO", "No live invoice has the same supplier and bill number", "Duplicate Control", COMMIT,
    "generic.no_duplicate_record",
    "Blocks a second live invoice with the same supplier and bill_no. The system does not enforce this (unverified).",
    parameters={"doctype": None, "match_fields": ["supplier", "bill_no"], "static_filters": [],
                "live_docstatuses": [0, 1], "mode": "fail", "confirmation_key": "duplicate_acknowledged",
                "message": "{doctype} {existing} already has the same {fields}.", "evidence": _EVIDENCE_U},
)
TAX_TREATMENT = rule(
    "PI_TAX_TREATMENT", "Tax treatment is resolved and valid", "Tax", COMMIT, "purchase_order.tax_treatment_resolved",
    "Input GST template by supplier GSTIN state and place_of_supply; RCM templates and open states ask.",
    parameters={
        "taxed_gst_categories": ["Registered Regular"],
        "untaxed_gst_categories": ["Unregistered", "Overseas"],
        "intra_state_template": None,
        "inter_state_template": None,
        "row_compare_fields": ["account_head", "rate", "charge_type", "category", "add_deduct_tax"],
        "required_included_in_print_rate": 0,
        "confirmation_state_codes": [],
        "reverse_charge_templates": [],
    },
)
TDS_RESOLVED = rule(
    "PI_TDS_RESOLVED", "TDS treatment follows the Purchase Order", "Tax", COMMIT, "purchase_invoice.tds_resolved",
    "If the PO applies TDS the invoice keeps apply_tds and the same tax_withholding_category; any difference asks.",
    severity=WARNING, parameters={"confirmation_key": "tds_treatment_confirmed"},
)
HSN_OVERWRITE = rule(
    "PI_HSN_MASTER_OVERWRITE", "Row HSN would overwrite the Item master", "Tax", COMMIT,
    "purchase_invoice.hsn_master_overwrite",
    "kindlife's validate hook writes a differing row gst_hsn_code to Item.gst_hsn_code. Names the items and asks.",
    severity=WARNING, parameters={"confirmation_key": "item_hsn_overwrite_confirmed"},
)
_HEADER_FORBIDDEN = [
    *common.SERVER_FIELDS, *common.WORKFLOW_FIELDS, "name", "naming_series", "title", "supplier_name",
    "grand_total", "rounded_total", "outstanding_amount", "paid_amount", "is_paid", "write_off_amount",
    "total_advance", "advances", "per_received", "reconciliation_status", "supplier_gstin", "gst_category",
    "taxes_and_charges_added", "taxes_and_charges_deducted", "tax_withholding_net_total",
]
FORBIDDEN = common.forbidden(
    "PI_FORBIDDEN_PAYLOAD_FIELDS", "Forbidden payload fields are rejected", _HEADER_FORBIDDEN,
    prefixes=["total", "base_", "net_", "igst_", "cgst_", "sgst_", "cess_", "custom_total_", "outstanding"],
    item_fields=["name", "parent", "parenttype", "parentfield", "idx", "docstatus", "item_tax_amount",
                 "valuation_rate", "landed_cost_voucher_amount", "rm_supp_cost", "item_tax_rate"],
    item_prefixes=["base_", "net_", "igst_", "cgst_", "sgst_", "cess_"],
    truthy_fields=["update_stock", "is_paid"],
)
GST_NOTICE = common.notice(
    "PI_GST_COMPLIANCE_NOT_VERIFIED", "GST compliance is not verified",
    "The rules do not verify GST compliance or ITC eligibility. Never tell the user the invoice is GST compliant.",
    stage=COMMIT,
)

# ----------------------------------------------------------------- Create, POST
READBACK = common.readback(
    "PI_POST_CREATION_READBACK", "Created invoice is read back as a Draft",
    expected={"docstatus": 0}, tables=["items"], ignore_fields=["set_posting_time", "posting_time"],
)

# ------------------------------------------------------------------- Submit
SUBMIT_DRAFT_READY = rule(
    "PI_SUBMIT_DRAFT_READY", "Invoice is a Draft ready to submit", "Eligibility", PRE, "purchase_invoice.submit_draft_ready",
    "Stored docstatus 0, rows linked to a PO line (unless a return), grand_total > 0 (< 0 for a return), "
    "tax rows when the supplier is Registered Regular.",
    parameters={"taxed_gst_categories": None},
)
SUBMIT_JOB_DEBIT_NOTE = rule(
    "PI_SUBMIT_JOB_DEBIT_NOTE_STOP", "Job debit note submit stops and asks", "Eligibility", PRE,
    "purchase_invoice.job_debit_note_stop",
    "A stored return with a DN-B2C-/DN-WH- bill_no or custom_type B2C was made by the monthly job. Ask before submitting.",
    severity=WARNING,
    parameters={"channel_field": None, "job_channels": None, "job_bill_no_prefixes": None,
                "confirmation_key": "job_debit_note_submit_confirmed"},
)
SUBMIT_PERMISSION = rule(
    "PI_SUBMIT_PERMISSION", "User may submit the invoice", "Eligibility", PRE, "purchase_invoice.user_can_submit",
    "The logged-in user has submit permission on this Purchase Invoice.",
    parameters={"channel_field": None},
)
SUBMIT_EXPLICIT = common.explicit(
    "PI_SUBMIT_EXPLICIT", "Submit only on the user's explicit instruction", "submit_requested",
    "Submit Purchase Invoice {name}? Submitting posts it to the ledger and updates the Purchase Order billing.",
)
SUBMIT_READBACK = common.readback(
    "PI_SUBMIT_READBACK", "Submitted invoice is read back", expected={"docstatus": 1}, compare_payload=False,
)
SUBMIT_LEDGER = common.ledger("PI_SUBMIT_LEDGER_POSTED", "GL entries are posted and balanced", "gl")
SUBMIT_PO_BILLING = rule(
    "PI_SUBMIT_PO_BILLING_UPDATED", "Purchase Order billing is updated", "Verification", POST,
    "purchase_invoice.po_billing_updated",
    "Each linked PO line shows billed_amt of at least this invoice's row amount.",
    parameters={"amount_tolerance": "0.02"},
)
SUBMIT_GST_NOTICE = common.notice(
    "PI_SUBMIT_GST_NOT_VERIFIED", "GST compliance is not verified",
    "The rules do not verify GST compliance or ITC eligibility of {name}. Never tell the user it is GST compliant.",
)

_CHANNEL = {"channel_field": SITE["channel_field"], "job_channels": SITE["job_channels"],
            "job_bill_no_prefixes": SITE["job_bill_no_prefixes"]}

RULE_SETS: list[dict[str, Any]] = [
    {
        "name": "Purchase Invoice - Create", "doctype": "Purchase Invoice", "operation": "Create",
        "description": "Rules for creating a B2B Purchase Invoice (or a manual debit note) as a Draft from one "
                       "approved Purchase Order. Job debit notes are refused.",
        "rules": [
            (SUPPLIER_RESOLVES, None),
            (SUPPLIER_ENABLED, None),
            (SUPPLIER_NOT_INTERNAL, None),
            (CHANNEL_ALLOWED, {"fields": {"custom_type": SITE["allowed_channels"]}}),
            (DEBIT_NOTE_NOT_MANUAL, _CHANNEL),
            (SOURCE_PO_VALID, {key: SITE[key] for key in ("state_field", "approved_states", "billable_statuses",
                                                          "channel_field", "allowed_channels")}),
            (ROW_LINKAGE, None),
            (UNBILLED_AMOUNT, None),
            (PRICES_MATCH, None),
            (RECEIVED_BEFORE_BILLED, None),
            (BRAND_PO_STOP, {"brand_field": SITE["brand_field"]}),
            (BILL_REFERENCE, None),
            (BILL_DATE_ORDER, None),
            (RETURN_SOURCE, None),
            (RETURN_QUANTITY, None),
            (DUPLICATE_BILL_NO, None),
            (TAX_TREATMENT, {key: SITE[key] for key in ("intra_state_template", "inter_state_template",
                                                        "confirmation_state_codes", "reverse_charge_templates")}),
            (TDS_RESOLVED, None),
            (HSN_OVERWRITE, None),
            (FORBIDDEN, None),
            (GST_NOTICE, None),
            (READBACK, None),
        ],
    },
    {
        "name": "Purchase Invoice - Submit", "doctype": "Purchase Invoice", "operation": "Submit",
        "description": "Rules for submitting a Draft Purchase Invoice or debit note with submit_document "
                       "(no workflow), and verifying the ledger and Purchase Order billing afterwards.",
        "rules": [
            (SUBMIT_DRAFT_READY, {"taxed_gst_categories": SITE["taxed_gst_categories"]}),
            (SUBMIT_JOB_DEBIT_NOTE, _CHANNEL),
            (SUBMIT_PERMISSION, {"channel_field": SITE["channel_field"]}),
            (SUBMIT_EXPLICIT, None),
            (SUBMIT_READBACK, None),
            (SUBMIT_LEDGER, None),
            (SUBMIT_PO_BILLING, None),
            (SUBMIT_GST_NOTICE, None),
        ],
    },
]


def seed_purchase_invoice_rule_sets(force: bool = False) -> dict[str, list[str]]:
    """Create the Purchase Invoice rules and rule sets. Does not commit."""
    return common.seed(RULE_SETS, force=force)
