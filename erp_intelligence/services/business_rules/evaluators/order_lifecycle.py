"""Evaluators for the approval, update and cancel steps of Purchase Orders, Sales Orders and Pick Lists.

They read the stored document (the payload carries only ``name``) and its rows through
``context.data``, as the logged-in user. Site values (state names, notification names,
thresholds, flag fields) are rule parameters.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from erp_intelligence.services.business_rules.context import EvaluationContext
from erp_intelligence.services.business_rules.errors import RuleDataError
from erp_intelligence.services.business_rules.evaluators.common import Findings, is_blank, to_decimal
from erp_intelligence.services.business_rules.evaluators.generic import applicable, load_target
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry

_KL = "kindlife_app"


def _evidence(tag: str, section: str, note: str) -> dict[str, str]:
    return {"source": _KL, "section": section, "tag": tag, "note": note}


def _rows(context: EvaluationContext, child: str, parent: str, name: str, fields: list[str]) -> list[dict[str, Any]]:
    return context.data.fetch_child_records(child, parent, [name], ["parent", "idx", *fields])


def _number(value: Any) -> Decimal:
    return to_decimal(value) or Decimal(0)


# --------------------------------------------------------------- Purchase Order


def po_submit_ready(context: EvaluationContext) -> dict[str, Any]:
    """Before approval: every line has a price above zero and the supplier is enabled."""
    record, stop = load_target(context, ["supplier"])
    if stop:
        return stop
    rows = _rows(context, "Purchase Order Item", "Purchase Order", record["name"], ["item_code", "qty", "rate"])
    findings = Findings()
    if not rows:
        findings.fail(f"{record['name']} has no lines.")
    for row in rows:
        if _number(row.get("rate")) <= 0:
            findings.fail(f"Line {row['idx']} ({row.get('item_code')}) has no price.")
        if _number(row.get("qty")) <= 0:
            findings.fail(f"Line {row['idx']} ({row.get('item_code')}) has no quantity.")
    supplier = context.data.fetch_by_names("Supplier", [record["supplier"]], ["name", "disabled"]) if record.get("supplier") else []
    if not supplier:
        findings.fail(f"Supplier {record.get('supplier')!r} does not exist or cannot be read.")
    elif to_decimal(supplier[0].get("disabled")):
        findings.fail(f"Supplier {record['supplier']} is disabled.")
    return findings.result(
        context, f"{record['name']} has priced lines and an enabled supplier.",
        details={"document": record["name"], "evidence": _evidence("W", "Purchase Order Approval -1", "Approve submits the order.")},
    )


def po_price_change_review(context: EvaluationContext) -> dict[str, Any]:
    """Lines whose price differs from the current approved Item Price by more than the threshold ask."""
    threshold = _number(context.param("threshold_percent", 0.5))
    key = context.param("confirmation_key", "price_change_reviewed")
    record, stop = load_target(context, ["supplier", "buying_price_list", "transaction_date"])
    if stop:
        return stop
    details: dict[str, Any] = {
        "document": record["name"],
        "evidence": _evidence(
            "C", "api/po_price_change.py",
            "The PO screen flags a change strictly above 0.5% of price_list_rate against the current Approved, "
            "enabled Item Price. That check is client-side only; run_workflow skips it.",
        ),
    }
    if is_blank(record.get("buying_price_list")):
        return context.passed("Not applicable: the order has no buying price list.", {**details, "applicable": False})
    rows = _rows(context, "Purchase Order Item", "Purchase Order", record["name"], ["item_code", "uom", "price_list_rate"])
    codes = sorted({row["item_code"] for row in rows if row.get("item_code")})
    prices = context.data.fetch_records(
        "Item Price",
        ["name", "item_code", "uom", "price_list_rate", "valid_from", "valid_upto", "supplier"],
        [("price_list", "=", record["buying_price_list"]), ("item_code", "in", codes),
         ("workflow_state", "=", "Approved"), ("custom_disable", "=", 0)],
        page_length=500,
    ) if codes else []
    on = str(record.get("transaction_date") or context.today)[:10]
    findings = Findings()
    changes = []
    for row in rows:
        candidates = [
            price for price in prices
            if price["item_code"] == row.get("item_code")
            and (not price.get("uom") or price.get("uom") == row.get("uom"))
            and (not price.get("supplier") or price.get("supplier") == record.get("supplier"))
            and str(price.get("valid_from") or "0000")[:10] <= on
            and (not price.get("valid_upto") or str(price["valid_upto"])[:10] >= on)
        ]
        if not candidates:
            continue
        current = max(candidates, key=lambda price: str(price.get("valid_from") or ""))
        base = _number(current.get("price_list_rate"))
        if base <= 0:
            continue
        change = (_number(row.get("price_list_rate")) - base) / base * 100
        if abs(change) > threshold:
            changes.append({"line": row["idx"], "item_code": row["item_code"], "item_price": current["name"],
                            "approved": str(base), "ordered": str(row.get("price_list_rate")), "percent": str(round(change, 2))})
    details["changes"] = changes
    if changes and not context.is_confirmed(key):
        listed = "; ".join(f"line {item['line']} {item['item_code']}: {item['ordered']} vs approved {item['approved']} ({item['percent']}%)" for item in changes[:5])
        return context.needs_confirmation(
            f"Prices differ from the approved Item Prices: {listed}. Approving does not create new Item Prices.",
            [key], details,
        )
    if changes:
        return context.passed("Price changes were reviewed by the user.", details)
    return context.passed("Line prices match the approved Item Prices (or none exists).", details)


def po_supplier_notification(context: EvaluationContext) -> dict[str, Any]:
    """Warn when the approval email to the supplier cannot go out (no contact, email or template)."""
    templates: dict[str, str] = dict(context.required_param("templates"))
    default_template = context.param("default_template", None)
    record, stop = load_target(context, ["contact_person", "custom_type"])
    if stop:
        return stop
    details = {
        "document": record["name"],
        "evidence": _evidence(
            "C", "custom_scripts/purchase_order.py po_supplier_notification",
            "Each failure only writes an Error Log; the approval still succeeds and no email is sent.",
        ),
    }
    problems = []
    template = templates.get(record.get("custom_type") or "", default_template)
    if is_blank(record.get("contact_person")):
        problems.append("the order has no contact person")
    else:
        try:
            contact = context.data.fetch_by_names("Contact", [record["contact_person"]], ["name", "email_id"])
        except RuleDataError:
            contact = None
        if contact is not None and (not contact or is_blank(contact[0].get("email_id"))):
            problems.append(f"contact {record['contact_person']} has no email")
    if template:
        try:
            exists = context.data.fetch_by_names("Notification", [template], ["name"])
            if not exists:
                problems.append(f"the Notification {template!r} does not exist")
        except RuleDataError:
            problems.append(f"you cannot read the Notification {template!r} to check it exists")
    details["template"] = template
    if problems:
        return context.warning("No approval email will reach the supplier: " + "; ".join(problems) + ".", details)
    return context.passed("A contact with an email and the notification template exist.", details)


# ------------------------------------------------------------------ Sales Order


def so_submit_ready(context: EvaluationContext) -> dict[str, Any]:
    """Before approval: lines priced and dated, billing and shipping addresses set."""
    record, stop = load_target(context, ["customer_address", "shipping_address_name", "delivery_date"])
    if stop:
        return stop
    rows = _rows(context, "Sales Order Item", "Sales Order", record["name"], ["item_code", "qty", "rate", "delivery_date"])
    findings = Findings()
    if not rows:
        findings.fail(f"{record['name']} has no lines.")
    for row in rows:
        if _number(row.get("rate")) <= 0:
            findings.fail(f"Line {row['idx']} ({row.get('item_code')}) has no price.")
        if is_blank(row.get("delivery_date")):
            findings.fail(f"Line {row['idx']} ({row.get('item_code')}) has no delivery date.")
    for field in ("customer_address", "shipping_address_name"):
        if is_blank(record.get(field)):
            findings.fail(f"{field} is empty.")
    return findings.result(
        context, f"{record['name']} is complete for approval.",
        details={"document": record["name"], "evidence": _evidence("W", "Sales Order Approval -1", "Approve submits the order.")},
    )


def so_brand_lines_no_auto_po(context: EvaluationContext) -> dict[str, Any]:
    """Brand-fulfilled lines of a non-CS-Cart order get no automatic Purchase Order; ask."""
    brand_value = context.param("brand_value", "Brand")
    auto_customers = list(context.param("auto_po_customers", None) or [])
    key = context.param("confirmation_key", "brand_lines_manual_po_acknowledged")
    record, stop = load_target(context, ["customer"])
    if stop:
        return stop
    rows = _rows(context, "Sales Order Item", "Sales Order", record["name"], ["item_code", "custom_fulfilled_by", "purchase_order"])
    brand = [row for row in rows if str(row.get("custom_fulfilled_by") or "").strip().lower() == brand_value.lower() and is_blank(row.get("purchase_order"))]
    details = {
        "document": record["name"], "brand_lines": [row["item_code"] for row in brand],
        "evidence": _evidence("C", "api/brand_fulfillment.py", "The daily brand job orders only lines of the CS-Cart customer that carry a custom_shipment_id."),
    }
    if not brand or record.get("customer") in auto_customers:
        return context.passed("No brand line needs a manual Purchase Order.", details)
    if context.is_confirmed(key):
        return context.passed("The user knows the brand lines need a manual Purchase Order.", details)
    return context.needs_confirmation(
        f"{len(brand)} brand-fulfilled line(s) ({', '.join(details['brand_lines'][:5])}) get no automatic Purchase "
        "Order. Procurement is manual.", [key], details,
    )


def so_linked_purchase_orders(context: EvaluationContext) -> dict[str, Any]:
    """Lines linked to Purchase Orders: cancelling the order leaves those POs open. Ask."""
    fields = list(context.param("po_fields", None) or ["purchase_order"])
    key = context.param("confirmation_key", "linked_purchase_orders_acknowledged")
    record, stop = load_target(context, [])
    if stop:
        return stop
    rows = _rows(context, "Sales Order Item", "Sales Order", record["name"], ["item_code", *fields])
    linked = sorted({row[field] for row in rows for field in fields if not is_blank(row.get(field))})
    details = {"document": record["name"], "purchase_orders": linked,
               "evidence": _evidence("C", "custom_scripts/purchase_order.py", "The PO is not cancelled with the Sales Order.")}
    if not linked:
        return context.passed("No line is linked to a Purchase Order.", details)
    if context.is_confirmed(key):
        return context.passed("The user knows the linked Purchase Orders stay open.", details)
    return context.needs_confirmation(
        f"Purchase Orders {', '.join(linked)} stay open after the cancel unless cancelled separately.", [key], details
    )


# -------------------------------------------------------------------- Pick List


def pick_list_submit_ready(context: EvaluationContext) -> dict[str, Any]:
    """Before Submit & Send: one Sales Order, rows with quantities, batch-tracked rows have a batch."""
    record, stop = load_target(context, [])
    if stop:
        return stop
    rows = _rows(context, "Pick List Item", "Pick List", record["name"], ["item_code", "qty", "batch_no", "sales_order"])
    findings = Findings()
    orders = sorted({row["sales_order"] for row in rows if row.get("sales_order")})
    if not rows:
        findings.fail(f"{record['name']} has no rows.")
    if len(orders) > 1:
        findings.fail(f"The rows belong to several Sales Orders ({', '.join(orders)}); the server refuses this.")
    codes = sorted({row["item_code"] for row in rows if row.get("item_code")})
    items = {item["name"]: item for item in context.data.fetch_by_names("Item", codes, ["name", "has_batch_no"])} if codes else {}
    for row in rows:
        if _number(row.get("qty")) <= 0:
            findings.fail(f"Row {row['idx']} ({row.get('item_code')}) has no quantity.")
        if to_decimal(items.get(row.get("item_code"), {}).get("has_batch_no")) and is_blank(row.get("batch_no")):
            findings.fail(f"Row {row['idx']} ({row.get('item_code')}) is batch-tracked and has no batch.")
    return findings.result(
        context, f"{record['name']} is ready to send.",
        details={"document": record["name"], "sales_orders": orders,
                 "evidence": _evidence("C", "custom_scripts/pick_list.py before_submit, on_submit",
                                       "'Multiple Sales Orders Detected' and 'Missing Batch Numbers' are thrown at submit.")},
    )


def pick_list_fully_picked(context: EvaluationContext) -> dict[str, Any]:
    """Before Confirmed Picked: every row has picked_qty equal to qty."""
    record, stop = load_target(context, [])
    if stop:
        return stop
    rows = _rows(context, "Pick List Item", "Pick List", record["name"], ["item_code", "qty", "picked_qty"])
    findings = Findings()
    for row in rows:
        if _number(row.get("picked_qty")) != _number(row.get("qty")):
            findings.fail(f"Row {row['idx']} ({row.get('item_code')}): picked {row.get('picked_qty')} of {row.get('qty')}.")
    if not rows:
        findings.fail(f"{record['name']} has no rows.")
    return findings.result(
        context, f"Every row of {record['name']} is fully picked.",
        details={"document": record["name"],
                 "evidence": _evidence("C", "custom_scripts/pick_list.py",
                                       "custom_scanning_percent is recomputed only on Draft saves and is stale on "
                                       "submitted lists, so picked_qty is the reliable signal.")},
    )


EVALUATORS: dict[str, Any] = {
    "order_lifecycle.po_submit_ready": po_submit_ready,
    "order_lifecycle.po_price_change_review": po_price_change_review,
    "order_lifecycle.po_supplier_notification": po_supplier_notification,
    "order_lifecycle.so_submit_ready": so_submit_ready,
    "order_lifecycle.so_brand_lines_no_auto_po": so_brand_lines_no_auto_po,
    "order_lifecycle.so_linked_purchase_orders": so_linked_purchase_orders,
    "order_lifecycle.pick_list_submit_ready": pick_list_submit_ready,
    "order_lifecycle.pick_list_fully_picked": pick_list_fully_picked,
}


def register_all(registry: EvaluatorRegistry) -> None:
    """Register every order lifecycle evaluator explicitly."""
    for key, evaluator in EVALUATORS.items():
        registry.register(key, applicable(evaluator), description=(evaluator.__doc__ or "").strip())
