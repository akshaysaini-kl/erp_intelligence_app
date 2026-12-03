"""Purchase Invoice evaluators (supplier invoices and debit notes).

Derived from the ERPNext Purchase Invoice and the ``kindlife_app`` customisations:

* ``custom_scripts/purchase_order.py`` ``make_purchase_invoice``: a submitted Purchase
  Order is mapped row by row (``name`` -> ``po_detail``, ``parent`` -> ``purchase_order``).
  A PO line is offered while ``base_amount == 0`` or ``abs(billed_amt) < abs(amount)``,
  with ``amount = amount - billed_amt``. ``tax_withholding_category`` is copied only when
  both the PO and the invoice apply TDS.
* ``custom_scripts/purchase_invoice.py`` ``validate``: a row ``gst_hsn_code`` that differs
  from ``Item.gst_hsn_code`` is written back to the Item master (it does not fill HSN).
* ``services/debit_note_engine.py``: the monthly jobs create B2C / warehouse debit notes
  (``is_return``, ``custom_type = B2C``, ``bill_no`` ``DN-B2C-`` / ``DN-WH-``) with rows that
  carry ``purchase_order`` but no ``po_detail`` and no ``return_against``.

Site values (workflow state, billable statuses, channel field and values, bill-number
prefixes) are rule parameters. Reads go only through ``context.data``.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from erp_intelligence.services.business_rules.context import EvaluationContext
from erp_intelligence.services.business_rules.evaluators.common import (
    Findings,
    is_blank,
    same_number,
    to_decimal,
)
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry

_SOURCE = "kindlife_app Purchase Invoice behaviour"
_PO = "Purchase Order"
_PO_ITEM = "Purchase Order Item"
_PI = "Purchase Invoice"
_PI_ITEM = "Purchase Invoice Item"
_PO_ROW_FIELDS = ["parent", "name", "idx", "item_code", "qty", "rate", "amount", "base_amount", "billed_amt", "received_qty"]
_ZERO = Decimal(0)


def _evidence(tag: str, note: str) -> dict[str, str]:
    """Evidence note. ``tag``: V verified, C source code, S spec, U unverified."""
    return {"source": _SOURCE, "tag": tag, "note": note}


def _truthy(value: Any) -> bool:
    number = to_decimal(value)
    return bool(number) if number is not None else bool(value)


def _is_return(context: EvaluationContext) -> bool:
    return _truthy(context.payload.get("is_return"))


def _not_applicable(context: EvaluationContext, reason: str) -> dict[str, Any]:
    return context.passed(f"Not applicable: {reason}.", {"applicable": False})


def _items(context: EvaluationContext) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    rows = context.payload.get("items")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, Mapping) for row in rows):
        return None, context.needs_input("The Purchase Invoice needs at least one item row.", ["items"])
    return [dict(row) for row in rows], None


def _po_names(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({str(row["purchase_order"]) for row in rows if not is_blank(row.get("purchase_order"))})


def _po_rows(context: EvaluationContext, orders: list[str]) -> dict[str, dict[str, Any]]:
    """PO lines of the named orders, by line name."""
    if not orders:
        return {}
    rows = context.data.fetch_child_records(_PO_ITEM, _PO, orders, _PO_ROW_FIELDS)
    return {row["name"]: row for row in rows}


def _row_amount(row: Mapping[str, Any]) -> Decimal | None:
    """qty x rate as the server computes it; ``amount`` only when qty or rate is missing."""
    qty, rate = to_decimal(row.get("qty")), to_decimal(row.get("rate"))
    if qty is not None and rate is not None:
        return qty * rate
    return to_decimal(row.get("amount"))


def _linked_lines(rows: list[dict[str, Any]], po_lines: Mapping[str, Mapping[str, Any]]):
    """Yield ``(index, row, po_line)`` for rows whose po_detail is a line of their own PO."""
    for index, row in enumerate(rows):
        line = po_lines.get(str(row.get("po_detail") or ""))
        if line is not None and line["parent"] == row.get("purchase_order"):
            yield index, row, line


# =========================================================================
# Create: channel and source Purchase Order
# =========================================================================
def debit_note_not_manual(context: EvaluationContext) -> dict[str, Any]:
    """Debit notes of the monthly jobs (B2C channel or job bill-number prefixes) are never made by the assistant."""
    channel_field = context.required_param("channel_field")
    job_channels = list(context.required_param("job_channels"))
    prefixes = tuple(context.required_param("job_bill_no_prefixes"))
    bill_no = str(context.payload.get("bill_no") or "")
    channel = context.payload.get(channel_field)
    details = {
        "is_return": _is_return(context),
        channel_field: channel,
        "bill_no": bill_no or None,
        "evidence": _evidence(
            "C",
            "debit_note_engine.py builds these debit notes (is_return, custom_type B2C, bill_no "
            "DN-B2C-/DN-WH-) in monthly jobs gated by Kindlife Settings.",
        ),
    }
    findings = Findings()
    if bill_no.startswith(prefixes):
        findings.fail(
            f"bill_no '{bill_no}' uses a prefix reserved for the monthly debit-note jobs "
            f"({', '.join(prefixes)}). Use the supplier's own invoice number."
        )
    if _is_return(context) and channel in job_channels:
        findings.fail(
            f"A {channel} debit note is produced only by the monthly debit-note job. "
            "The assistant does not create it."
        )
    return findings.result(context, "This is not a job-generated debit note.", details=details)


def source_po_valid(context: EvaluationContext) -> dict[str, Any]:
    """An invoice bills exactly one approved, open, B2B Purchase Order of the same supplier and company."""
    if _is_return(context):
        return _not_applicable(context, "a debit note bills against return_against, not a Purchase Order")
    state_field = context.required_param("state_field")
    approved = list(context.required_param("approved_states"))
    billable = list(context.required_param("billable_statuses"))
    channel_field = context.required_param("channel_field")
    channels = list(context.required_param("allowed_channels"))
    rows, stop = _items(context)
    if stop:
        return stop
    findings = Findings()
    for index, row in enumerate(rows):
        missing = [field for field in ("purchase_order", "po_detail") if is_blank(row.get(field))]
        if missing:
            findings.fail(
                f"items[{index}] has no {' or '.join(missing)}. Every row must come from a "
                "Purchase Order line, as the PO-to-invoice mapper builds it.",
                row=index + 1,
            )
    orders = _po_names(rows)
    details: dict[str, Any] = {
        "purchase_orders": orders,
        "evidence": _evidence(
            "C",
            "make_purchase_invoice maps only a submitted PO (docstatus 1). Approval state and "
            "open status come from the PO workflow; the channel rule comes from the conventions.",
        ),
    }
    if len(orders) > 1:
        findings.fail(f"The rows bill {len(orders)} Purchase Orders ({', '.join(orders)}). Bill one order per invoice.")
    if len(orders) != 1:
        if not orders:
            findings.need("items[0].purchase_order", "Name the Purchase Order this invoice bills.")
        return findings.result(context, "", details=details)
    order = orders[0]
    records = context.data.fetch_records(
        _PO,
        ["name", "docstatus", state_field, "status", "supplier", "company", channel_field],
        [("name", "=", order)],
    )
    if not records:
        findings.fail(f"Purchase Order {order} does not exist or you are not allowed to read it.")
        return findings.result(context, "", details=details)
    po = records[0]
    details["purchase_order"] = {key: po.get(key) for key in ("name", "docstatus", state_field, "status", channel_field)}
    if po.get("docstatus") != 1:
        findings.fail(f"Purchase Order {order} is not submitted (docstatus {po.get('docstatus')}).")
    if po.get(state_field) not in approved:
        findings.fail(f"Purchase Order {order} is '{po.get(state_field)}'; only {', '.join(approved)} orders are billed.")
    if po.get("status") not in billable:
        findings.fail(f"Purchase Order {order} has status '{po.get('status')}'; billable: {', '.join(billable)}.")
    if po.get(channel_field) not in channels:
        findings.fail(
            f"Purchase Order {order} is {channel_field} '{po.get(channel_field)}'. Only "
            f"{', '.join(channels)} orders are processed by the assistant."
        )
    for field in ("supplier", "company"):
        value = context.payload.get(field)
        if is_blank(value):
            findings.need(field, f"{field} is required and must be '{po.get(field)}' from {order}.")
        elif value != po.get(field):
            findings.fail(f"{field} '{value}' differs from Purchase Order {order} ('{po.get(field)}').")
    return findings.result(context, f"Purchase Order {order} can be billed.", details=details)


def row_linkage(context: EvaluationContext) -> dict[str, Any]:
    """Each row's po_detail is a line of its purchase_order with the same item."""
    rows, stop = _items(context)
    if stop:
        return stop
    po_lines = _po_rows(context, _po_names(rows))
    readable = {line["parent"] for line in po_lines.values()}
    findings = Findings()
    for order in sorted(set(_po_names(rows)) - readable):
        findings.fail(f"Purchase Order {order} has no lines you can read: it does not exist or you are not allowed to read it.")
    for index, row in enumerate(rows):
        detail, order = row.get("po_detail"), row.get("purchase_order")
        if is_blank(detail) or is_blank(order) or order not in readable:
            continue
        line = po_lines.get(str(detail))
        if line is None or line["parent"] != order:
            findings.fail(f"items[{index}].po_detail '{detail}' is not a line of Purchase Order {order}.", row=index + 1)
        elif not is_blank(row.get("item_code")) and row["item_code"] != line["item_code"]:
            findings.fail(
                f"items[{index}] is item {row['item_code']} but PO line {detail} is {line['item_code']}.",
                row=index + 1,
            )
        elif is_blank(row.get("item_code")):
            findings.need(f"items[{index}].item_code", f"items[{index}] needs item_code {line['item_code']} from its PO line.")
    return findings.result(
        context,
        "Every linked row points at a line of its Purchase Order with the same item.",
        details={"evidence": _evidence("C", "The mapper copies name to po_detail and parent to purchase_order.")},
    )


def unbilled_amount_available(context: EvaluationContext) -> dict[str, Any]:
    """Row amounts, summed per PO line, stay within PO line amount minus billed_amt."""
    if _is_return(context):
        return _not_applicable(context, "a debit note does not bill a Purchase Order line")
    tolerance = to_decimal(context.param("amount_tolerance", "0.01")) or Decimal("0.01")
    rows, stop = _items(context)
    if stop:
        return stop
    po_lines = _po_rows(context, _po_names(rows))
    findings = Findings()
    billing: dict[str, Decimal] = {}
    for index, row, line in _linked_lines(rows, po_lines):
        amount = _row_amount(row)
        if amount is None:
            findings.need(f"items[{index}].rate", f"items[{index}] needs qty and rate to compute its amount.")
            continue
        billing[line["name"]] = billing.get(line["name"], _ZERO) + amount
    lines_out = []
    for detail, amount in billing.items():
        line = po_lines[detail]
        remaining = (to_decimal(line.get("amount")) or _ZERO) - (to_decimal(line.get("billed_amt")) or _ZERO)
        lines_out.append({"po_detail": detail, "item_code": line["item_code"], "billing": str(amount), "unbilled": str(remaining)})
        if amount > remaining + tolerance:
            findings.fail(
                f"Item {line['item_code']} (PO line {detail}): billing {amount} but only {remaining} of "
                f"{line.get('amount')} is unbilled (billed_amt {line.get('billed_amt')}).",
                po_detail=detail,
            )
    return findings.result(
        context,
        "Every PO line has enough unbilled amount.",
        details={
            "lines": lines_out,
            "evidence": _evidence("C", "make_purchase_invoice offers amount - billed_amt per PO line."),
        },
    )


def prices_match_po(context: EvaluationContext) -> dict[str, Any]:
    """Row rates equal the PO line rates; a difference needs the user's confirmation."""
    if _is_return(context):
        return _not_applicable(context, "debit note prices follow the original invoice")
    key = context.param("confirmation_key", "price_differs_from_po_confirmed")
    rows, stop = _items(context)
    if stop:
        return stop
    po_lines = _po_rows(context, _po_names(rows))
    findings = Findings()
    for index, row, line in _linked_lines(rows, po_lines):
        if is_blank(row.get("rate")):
            findings.need(
                f"items[{index}].rate",
                f"items[{index}] needs a rate. The PO line rate is {line.get('rate')}; without it the "
                "server takes the price list rate.",
            )
        elif not same_number(row.get("rate"), line.get("rate")):
            text = f"Item {line['item_code']}: invoice rate {row.get('rate')} differs from PO rate {line.get('rate')}."
            if context.is_confirmed(key):
                findings.warn(text + " Confirmed by the user.")
            else:
                findings.confirm(key, text)
    return findings.result(
        context,
        "Every rate equals its Purchase Order line rate.",
        details={"evidence": _evidence("S", "The mapper copies the PO rate. Nothing on the server compares them.")},
    )


def received_before_billed(context: EvaluationContext) -> dict[str, Any]:
    """For stock items, quantity billed so far plus this invoice stays within the PO line's received_qty."""
    if _is_return(context):
        return _not_applicable(context, "a debit note does not bill received goods")
    key = context.param("confirmation_key", "billing_before_receipt_confirmed")
    rows, stop = _items(context)
    if stop:
        return stop
    po_lines = _po_rows(context, _po_names(rows))
    billing: dict[str, Decimal] = {}
    for _index, row, line in _linked_lines(rows, po_lines):
        billing[line["name"]] = billing.get(line["name"], _ZERO) + (to_decimal(row.get("qty")) or _ZERO)
    codes = sorted({po_lines[detail]["item_code"] for detail in billing})
    stock = {
        row["name"]: _truthy(row.get("is_stock_item"))
        for row in (context.data.fetch_by_names("Item", codes, ["name", "is_stock_item"]) if codes else [])
    }
    findings = Findings()
    for detail, qty in billing.items():
        line = po_lines[detail]
        if not stock.get(line["item_code"], True):
            continue
        rate = to_decimal(line.get("rate")) or _ZERO
        billed_qty = (to_decimal(line.get("billed_amt")) or _ZERO) / rate if rate else _ZERO
        received = to_decimal(line.get("received_qty")) or _ZERO
        if billed_qty + qty > received:
            earlier = f" plus about {billed_qty.quantize(Decimal('0.001'))} already billed" if billed_qty else ""
            text = f"Item {line['item_code']}: billing {qty}{earlier} but only {received} received on PO line {detail}."
            if context.is_confirmed(key):
                findings.warn(text + " Confirmed by the user.")
            else:
                findings.confirm(key, text)
    return findings.result(
        context,
        "Billed quantities are within the received quantities.",
        details={
            "evidence": _evidence(
                "U",
                "Three-way match. Neither ERPNext nor kindlife_app was found to enforce it; "
                "already-billed quantity is estimated as billed_amt / rate.",
            )
        },
    )


def brand_po_stop(context: EvaluationContext) -> dict[str, Any]:
    """A brand-fulfilled Purchase Order needs the user's decision before it is billed."""
    field = context.required_param("brand_field")
    key = context.param("confirmation_key", "brand_fulfilled_po_confirmed")
    rows, stop = _items(context)
    if stop:
        return stop
    orders = _po_names(rows)
    records = context.data.fetch_by_names(_PO, orders, ["name", field]) if orders else []
    brand = sorted(row["name"] for row in records if _truthy(row.get(field)))
    details = {
        "brand_fulfilled": brand,
        "evidence": _evidence("C", f"Purchase Order.{field} = 1 marks a drop-ship order fulfilled by the brand."),
    }
    if not brand:
        return context.passed("No brand-fulfilled Purchase Order is billed.", details)
    message = f"Purchase Order {', '.join(brand)} is brand-fulfilled. Ask the user how it is billed."
    if context.is_confirmed(key):
        return context.warning(message + " Confirmed by the user.", details)
    return context.needs_confirmation(message, [key], details)


# =========================================================================
# Create: debit notes (is_return)
# =========================================================================
def _source_invoice(context: EvaluationContext) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    original = context.payload.get("return_against")
    if is_blank(original) or not isinstance(original, str):
        return None, context.needs_input("return_against, the invoice being debited, is required.", ["return_against"])
    rows = context.data.fetch_records(
        _PI, ["name", "docstatus", "is_return", "supplier", "company"], [("name", "=", original)]
    )
    if not rows:
        return None, context.failed(f"Purchase Invoice '{original}' does not exist or is not readable.")
    return rows[0], None


def return_source_eligible(context: EvaluationContext) -> dict[str, Any]:
    """A debit note's return_against is a submitted, non-return invoice of the same supplier and company."""
    if not _is_return(context):
        return _not_applicable(context, "the payload is not a debit note")
    original, stop = _source_invoice(context)
    if stop:
        return stop
    findings = Findings()
    if original.get("docstatus") != 1:
        findings.fail(f"Purchase Invoice {original['name']} is not submitted (docstatus {original.get('docstatus')}).")
    if _truthy(original.get("is_return")):
        findings.fail(f"Purchase Invoice {original['name']} is itself a debit note.")
    for field in ("supplier", "company"):
        value = context.payload.get(field)
        if is_blank(value):
            findings.need(field, f"{field} is required and must equal the invoice's '{original.get(field)}'.")
        elif value != original.get(field):
            findings.fail(f"{field} '{value}' differs from invoice {original['name']} ('{original.get(field)}').")
    return findings.result(
        context,
        f"Purchase Invoice {original['name']} can be debited.",
        details={"return_against": original["name"], "evidence": _evidence("S", "ERPNext return: is_return, return_against, negative qty.")},
    )


def _match_key(row: Mapping[str, Any]) -> str | None:
    for field in ("purchase_invoice_item", "po_detail"):
        if not is_blank(row.get(field)):
            return f"{field}:{row[field]}"
    return None


def return_quantity_valid(context: EvaluationContext) -> dict[str, Any]:
    """Debit note quantities are negative and within what the source invoice row still has unreturned."""
    if not _is_return(context):
        return _not_applicable(context, "the payload is not a debit note")
    rows, stop = _items(context)
    if stop:
        return stop
    original, stop = _source_invoice(context)
    if stop:
        return stop
    fields = ["parent", "name", "item_code", "qty", "po_detail", "purchase_invoice_item"]
    source = context.data.fetch_child_records(_PI_ITEM, _PI, [original["name"]], fields)
    by_key: dict[str, dict[str, Any]] = {}
    for row in source:
        by_key[f"purchase_invoice_item:{row['name']}"] = row
        if not is_blank(row.get("po_detail")):
            by_key.setdefault(f"po_detail:{row['po_detail']}", row)
    live = context.data.fetch_records(
        _PI, ["name"], [("return_against", "=", original["name"]), ("is_return", "=", 1), ("docstatus", "in", [0, 1])]
    )
    already: dict[str, Decimal] = {}
    if live:
        for row in context.data.fetch_child_records(_PI_ITEM, _PI, [item["name"] for item in live], fields):
            target = by_key.get(_match_key(row) or "")
            if target is not None:
                already[target["name"]] = already.get(target["name"], _ZERO) + abs(to_decimal(row.get("qty")) or _ZERO)
    findings = Findings()
    returning: dict[str, Decimal] = {}
    for index, row in enumerate(rows):
        qty = to_decimal(row.get("qty"))
        target = by_key.get(_match_key(row) or "")
        if target is None:
            codes = [item for item in source if item.get("item_code") == row.get("item_code")]
            target = codes[0] if len(codes) == 1 else None
        if qty is None:
            findings.need(f"items[{index}].qty", f"items[{index}] needs a numeric qty.")
        elif qty >= 0:
            findings.fail(f"items[{index}]: a debit note quantity must be negative, got {qty}.", row=index + 1)
        elif target is None:
            findings.fail(
                f"items[{index}] ({row.get('item_code')}) matches no single row of invoice {original['name']}. "
                "Send purchase_invoice_item or po_detail.",
                row=index + 1,
            )
        else:
            returning[target["name"]] = returning.get(target["name"], _ZERO) + abs(qty)
    by_name = {row["name"]: row for row in source}
    for name, qty in returning.items():
        row = by_name[name]
        done = already.get(name, _ZERO)
        remaining = (to_decimal(row.get("qty")) or _ZERO) - done
        if qty > remaining:
            findings.fail(
                f"Item {row['item_code']}: returning {qty} but only {remaining} of {row.get('qty')} is left "
                f"({done} already on other debit notes).",
                item_code=row["item_code"],
            )
    return findings.result(
        context,
        "Debit note quantities are negative and within what is left to return.",
        details={"return_against": original["name"], "evidence": _evidence("S", "Same rule as the sales credit note.")},
    )


# =========================================================================
# Create: pre-commit tax checks
# =========================================================================
def tds_resolved(context: EvaluationContext) -> dict[str, Any]:
    """When the Purchase Order applies TDS, the invoice keeps apply_tds and the same tax_withholding_category."""
    if _is_return(context):
        return _not_applicable(context, "TDS follows the original invoice on a debit note")
    key = context.param("confirmation_key", "tds_treatment_confirmed")
    rows, stop = _items(context)
    if stop:
        return stop
    orders = _po_names(rows)
    records = context.data.fetch_by_names(_PO, orders, ["name", "apply_tds", "tax_withholding_category"]) if orders else []
    payload_tds = _truthy(context.payload.get("apply_tds"))
    payload_category = context.payload.get("tax_withholding_category")
    messages = []
    for po in records:
        if _truthy(po.get("apply_tds")) and not is_blank(po.get("tax_withholding_category")):
            if not payload_tds or payload_category != po["tax_withholding_category"]:
                messages.append(
                    f"Purchase Order {po['name']} applies TDS ({po['tax_withholding_category']}) but the invoice "
                    f"has apply_tds {int(payload_tds)} and category {payload_category!r}. Confirm the TDS treatment."
                )
        elif payload_tds:
            messages.append(f"The invoice applies TDS but Purchase Order {po['name']} does not. Confirm the TDS treatment.")
    findings = Findings()
    for message in messages:
        if context.is_confirmed(key):
            findings.warn(message + " Confirmed by the user.")
        else:
            findings.confirm(key, message)
    return findings.result(
        context,
        "TDS treatment matches the Purchase Order.",
        details={"evidence": _evidence("C", "The mapper copies tax_withholding_category only when the PO and the invoice apply TDS.")},
    )


def hsn_master_overwrite(context: EvaluationContext) -> dict[str, Any]:
    """A row gst_hsn_code that differs from Item.gst_hsn_code overwrites the Item master on save."""
    key = context.param("confirmation_key", "item_hsn_overwrite_confirmed")
    rows, stop = _items(context)
    if stop:
        return stop
    wanted = {
        str(row["item_code"]): str(row["gst_hsn_code"]).strip()
        for row in rows
        if not is_blank(row.get("item_code")) and not is_blank(row.get("gst_hsn_code"))
    }
    records = context.data.fetch_by_names("Item", sorted(wanted), ["name", "gst_hsn_code"]) if wanted else []
    master = {row["name"]: row.get("gst_hsn_code") for row in records}
    changes = [
        {"item_code": code, "item_hsn": master[code], "invoice_hsn": hsn}
        for code, hsn in sorted(wanted.items())
        if code in master and (master[code] or "") != hsn
    ]
    details = {
        "changes": changes,
        "evidence": _evidence(
            "C",
            "kindlife_app purchase_invoice.validate -> update_gst_hsn_code writes a differing row HSN to "
            "Item.gst_hsn_code (and creates the GST HSN Code). It does not fill a missing HSN.",
        ),
    }
    if not changes:
        return context.passed("No row changes an Item's HSN code.", details)
    listed = ", ".join(f"{item['item_code']} ({item['item_hsn']} -> {item['invoice_hsn']})" for item in changes)
    message = f"Saving this invoice overwrites the HSN code on the Item master: {listed}."
    if context.is_confirmed(key):
        return context.warning(message + " Confirmed by the user.", details)
    return context.needs_confirmation(message, [key], details)


# =========================================================================
# Submit
# =========================================================================
def _stored_invoice(context: EvaluationContext, fields: list[str], *, prefer_result: bool = False):
    sources = (context.execution_result, context.payload) if prefer_result else (context.payload,)
    name = next((src.get("name") for src in sources if isinstance(src.get("name"), str) and src["name"].strip()), None)
    if name is None:
        return None, context.needs_input("The Purchase Invoice name is required.", ["name"])
    rows = context.data.fetch_records(_PI, list(dict.fromkeys(["name", *fields])), [("name", "=", name)])
    if not rows:
        return None, context.failed(f"Purchase Invoice {name} does not exist or you are not allowed to read it.")
    return rows[0], None


def submit_draft_ready(context: EvaluationContext) -> dict[str, Any]:
    """The stored invoice is a Draft with PO-linked rows, a total of the right sign and tax rows when taxed."""
    taxed = list(context.required_param("taxed_gst_categories"))
    invoice, stop = _stored_invoice(context, ["docstatus", "is_return", "grand_total", "supplier"])
    if stop:
        return stop
    name, is_return = invoice["name"], _truthy(invoice.get("is_return"))
    findings = Findings()
    if invoice.get("docstatus") != 0:
        findings.fail(f"{name} is not a Draft (docstatus {invoice.get('docstatus')}).")
    rows = context.data.fetch_child_records(_PI_ITEM, _PI, [name], ["parent", "idx", "purchase_order", "po_detail"])
    if not rows:
        findings.fail(f"{name} has no item rows.")
    if not is_return:
        unlinked = [row["idx"] for row in rows if is_blank(row.get("purchase_order")) or is_blank(row.get("po_detail"))]
        if unlinked:
            findings.fail(f"{name} rows {unlinked} are not linked to a Purchase Order line.")
    total = to_decimal(invoice.get("grand_total")) or _ZERO
    if is_return and total >= 0:
        findings.fail(f"{name} is a debit note but grand_total is {total}; it must be negative.")
    if not is_return and total <= 0:
        findings.fail(f"{name} grand_total is {total}; it must be above zero.")
    supplier = context.data.fetch_records("Supplier", ["name", "gst_category"], [("name", "=", invoice.get("supplier"))])
    category = supplier[0].get("gst_category") if supplier else None
    taxes = context.data.fetch_child_records("Purchase Taxes and Charges", _PI, [name], ["parent", "idx"])
    if category in taxed and not taxes:
        findings.fail(f"Supplier {invoice.get('supplier')} is {category} but {name} has no tax rows.")
    return findings.result(
        context,
        f"{name} is a Draft ready to submit.",
        details={
            "document": name, "grand_total": str(total), "rows": len(rows), "tax_rows": len(taxes), "gst_category": category,
            "evidence": _evidence("S", "Submit only a Draft built from a PO, with real totals and tax rows."),
        },
    )


def job_debit_note_stop(context: EvaluationContext) -> dict[str, Any]:
    """Submitting a debit note made by the monthly jobs needs the user's confirmation."""
    channel_field = context.required_param("channel_field")
    job_channels = list(context.required_param("job_channels"))
    prefixes = tuple(context.required_param("job_bill_no_prefixes"))
    key = context.param("confirmation_key", "job_debit_note_submit_confirmed")
    invoice, stop = _stored_invoice(context, ["is_return", "bill_no", channel_field])
    if stop:
        return stop
    bill_no = str(invoice.get("bill_no") or "")
    details = {
        "document": invoice["name"], "bill_no": bill_no or None, channel_field: invoice.get(channel_field),
        "evidence": _evidence("C", "debit_note_engine.py leaves its debit notes as Drafts for review."),
    }
    if not _truthy(invoice.get("is_return")) or not (
        bill_no.startswith(prefixes) or invoice.get(channel_field) in job_channels
    ):
        return context.passed("This is not a job-generated debit note.", details)
    message = (
        f"{invoice['name']} is a debit note generated by the monthly job (bill_no {bill_no or '-'}, "
        f"{channel_field} {invoice.get(channel_field)}). Its rows have no po_detail. Submit only if the user asked for this one."
    )
    if context.is_confirmed(key):
        return context.warning(message + " Confirmed by the user.", details)
    return context.needs_confirmation(message, [key], details)


def user_can_submit(context: EvaluationContext) -> dict[str, Any]:
    """The logged-in user has submit permission on this Purchase Invoice."""
    channel_field = context.param("channel_field", "custom_type")
    invoice, stop = _stored_invoice(context, ["supplier", "company", channel_field])
    if stop:
        return stop
    values = {key: invoice.get(key) for key in ("name", "supplier", "company", channel_field)}
    details = {"document": invoice["name"], "evidence": _evidence("V", "frappe.has_permission(submit) as the session user.")}
    if not context.data.has_permission(_PI, "submit", values):
        return context.failed(f"You are not allowed to submit Purchase Invoice {invoice['name']}.", details)
    return context.passed(f"You may submit {invoice['name']}.", details)


def po_billing_updated(context: EvaluationContext) -> dict[str, Any]:
    """After submit: each PO line shows a billed_amt of at least this invoice's row amount."""
    tolerance = to_decimal(context.param("amount_tolerance", "0.02")) or Decimal("0.02")
    invoice, stop = _stored_invoice(context, ["docstatus", "is_return"], prefer_result=True)
    if stop:
        return stop
    details: dict[str, Any] = {
        "document": invoice["name"],
        "evidence": _evidence("S", "ERPNext adds the invoice row amount to Purchase Order Item.billed_amt on submit."),
    }
    if invoice.get("docstatus") != 1:
        return context.failed(f"{invoice['name']} is not submitted, so no Purchase Order was updated.", details)
    if _truthy(invoice.get("is_return")):
        return _not_applicable(context, "a debit note reduces billing rather than adding to it")
    rows = context.data.fetch_child_records(_PI_ITEM, _PI, [invoice["name"]], ["parent", "idx", "purchase_order", "po_detail", "amount"])
    findings = Findings()
    billed: dict[str, Decimal] = {}
    orders: set[str] = set()
    for row in rows:
        if is_blank(row.get("po_detail")) or is_blank(row.get("purchase_order")):
            findings.fail(f"Row {row['idx']} has no Purchase Order line, so no order was updated.", row=row["idx"])
            continue
        orders.add(row["purchase_order"])
        billed[row["po_detail"]] = billed.get(row["po_detail"], _ZERO) + abs(to_decimal(row.get("amount")) or _ZERO)
    po_lines = _po_rows(context, sorted(orders))
    for detail, amount in billed.items():
        line = po_lines.get(detail)
        if line is None:
            findings.fail(f"PO line {detail} could not be read.")
        elif (to_decimal(line.get("billed_amt")) or _ZERO) + tolerance < amount:
            findings.fail(
                f"PO {line['parent']} line {line['item_code']} shows billed_amt {line.get('billed_amt')}, "
                f"below the {amount} on this invoice.",
                po_detail=detail,
            )
    details["purchase_orders"] = sorted(orders)
    return findings.result(context, "The Purchase Order lines show the billed amount.", details=details)


EVALUATORS: dict[str, Any] = {
    "purchase_invoice.debit_note_not_manual": debit_note_not_manual,
    "purchase_invoice.source_po_valid": source_po_valid,
    "purchase_invoice.row_linkage": row_linkage,
    "purchase_invoice.unbilled_amount_available": unbilled_amount_available,
    "purchase_invoice.prices_match_po": prices_match_po,
    "purchase_invoice.received_before_billed": received_before_billed,
    "purchase_invoice.brand_po_stop": brand_po_stop,
    "purchase_invoice.return_source_eligible": return_source_eligible,
    "purchase_invoice.return_quantity_valid": return_quantity_valid,
    "purchase_invoice.tds_resolved": tds_resolved,
    "purchase_invoice.hsn_master_overwrite": hsn_master_overwrite,
    "purchase_invoice.submit_draft_ready": submit_draft_ready,
    "purchase_invoice.job_debit_note_stop": job_debit_note_stop,
    "purchase_invoice.user_can_submit": user_can_submit,
    "purchase_invoice.po_billing_updated": po_billing_updated,
}


def register_all(registry: EvaluatorRegistry) -> None:
    """Register every Purchase Invoice evaluator explicitly."""
    for key, evaluator in EVALUATORS.items():
        registry.register(key, evaluator, description=(evaluator.__doc__ or "").strip())
