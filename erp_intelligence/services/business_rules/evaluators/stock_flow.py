"""Purchase Receipt and Stock Entry (putaway) evaluators.

The rules mirror what the server does on a site with ``kindlife_app``:

* ``custom_scripts/purchase_receipt.py``: ``check_batch_no`` runs when ``workflow_state``
  changes to ``Pending Putaway`` (Complete QC); ``set_warehouses_from_delivery_note``
  overwrites warehouses of internal-supplier receipts.
* ``api/purchase_receipt.py``: ``purchase_return_on_submit`` refuses a return whose
  serials sit in a submitted Stock Entry in ``Pending Scanning``; ``make_stock_entry`` maps
  receipt rows to a putaway entry (``warehouse`` to ``s_warehouse``, ``parent`` to the row
  field ``reference_purchase_receipt``, rows with qty 0 dropped, rejected qty never mapped).
* ``custom_scripts/stock_entry.py``: ``validate_duplicate_rows`` on every save,
  ``validate_batch_item_match`` and ``validate_scanning_complete`` in ``on_submit``, and
  ``update_related_pr`` (reads only the first row's receipt; sets it ``Completed`` on submit
  and back to ``Pending Putaway`` on cancel, with no state check).
* ERPNext ``BuyingController``: received qty = accepted + rejected, rejected rows need a
  rejected warehouse that differs from the accepted one.

Anything the server does not check (receipt state, putaway quantity, purpose) is a
policy rule and says so in its evidence. Site values (warehouse flag fields, state
names) are rule parameters. Every read goes through ``context.data``.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from erp_intelligence.services.business_rules.context import EvaluationContext
from erp_intelligence.services.business_rules.evaluators import generic
from erp_intelligence.services.business_rules.evaluators.common import (
    Findings,
    is_blank,
    to_decimal,
)
from erp_intelligence.services.business_rules.registry import EvaluatorRegistry

_SOURCE = "kindlife_app Purchase Receipt / Stock Entry flow, ERPNext buying controller"
_PR, _PR_ITEM = "Purchase Receipt", "Purchase Receipt Item"
_SE, _SE_ITEM = "Stock Entry", "Stock Entry Detail"
_PO, _PO_ITEM = "Purchase Order", "Purchase Order Item"
_ZERO = Decimal(0)
_CHUNK = 50


def _evidence(tag: str, section: str, note: str) -> dict[str, str]:
    """Evidence note. ``tag``: V verified, C source code, P policy (no server check), U unverified."""
    return {"source": _SOURCE, "section": section, "tag": tag, "note": note}


def _num(value: Any) -> Decimal:
    number = to_decimal(value)
    return number if number is not None else _ZERO


def _truthy(value: Any) -> bool:
    number = to_decimal(value)
    return bool(number) if number is not None else bool(value)


def _fmt(value: Decimal) -> str:
    """Display a quantity without trailing zeros (10.000 -> 10)."""
    return format(value.normalize(), "f") if value == value.to_integral() else str(value.normalize())


def _payload_rows(context: EvaluationContext, table: str = "items") -> list[dict[str, Any]] | None:
    rows = context.payload.get(table)
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        return None
    return [dict(row) for row in rows]


def _label(index: int) -> str:
    return f"items[{index}]"


def _chunks(values: list[Any]) -> list[list[Any]]:
    return [values[start : start + _CHUNK] for start in range(0, len(values), _CHUNK)]


def _stock_qty(row: Mapping[str, Any], stock_field: str) -> Decimal:
    """Quantity in stock UOM: the stored stock field, else qty x conversion factor (default 1)."""
    stored = to_decimal(row.get(stock_field))
    if stored is not None and stored != _ZERO:
        return stored
    factor = to_decimal(row.get("conversion_factor"))
    return _num(row.get("qty")) * (factor if factor not in (None, _ZERO) else Decimal(1))


def _not_applicable(context: EvaluationContext, reason: str) -> dict[str, Any]:
    return context.passed(f"Not applicable: {reason}.", {"applicable": False})


def _stored_rows(
    context: EvaluationContext,
    parent_doctype: str,
    child_doctype: str,
    header_fields: list[str],
    row_fields: list[str],
    *,
    prefer_result: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
    """Return ``(header, rows, None)`` for the stored target, or ``(None, [], result)``."""
    record, stop = generic.load_target(context, header_fields, doctype=parent_doctype, prefer_result=prefer_result)
    if stop:
        return None, [], stop
    rows = context.data.fetch_child_records(
        child_doctype, parent_doctype, [record["name"]], list(dict.fromkeys(["parent", "idx", *row_fields]))
    )
    rows.sort(key=lambda row: _num(row.get("idx")))
    return record, rows, None


# ===================================================================== Purchase Receipt


def receipt_po_links_valid(context: EvaluationContext) -> dict[str, Any]:
    """Receipt rows link to lines of one approved, open, warehouse-delivered Purchase Order."""
    header: dict[str, Any] = context.payload
    if context.param("rows_from", "payload") == "stored":
        header, rows, stop = _stored_rows(
            context, _PR, _PR_ITEM, ["is_return", "supplier", "company"],
            ["item_code", "purchase_order", "purchase_order_item"],
        )
        if stop:
            return stop
        if _truthy(header.get("is_return")):
            return _not_applicable(context, f"{header['name']} is a return")
    else:
        rows = _payload_rows(context)
    if not rows:
        return context.needs_input("The Purchase Receipt needs at least one item row.", ["items"])
    approved = list(context.required_param("approved_states"))
    open_statuses = list(context.required_param("open_statuses"))
    brand_flag = context.param("brand_flag_field", None)
    single = bool(context.param("single_purchase_order", True))

    findings = Findings()
    wanted: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        for field in ("purchase_order", "purchase_order_item"):
            if is_blank(row.get(field)):
                findings.need(f"{_label(index)}.{field}", f"Row {index + 1} has no {field}.")
        if not is_blank(row.get("purchase_order")):
            wanted.setdefault(str(row["purchase_order"]), []).append(index)
    if single and len(wanted) > 1:
        findings.fail(
            f"The rows name {len(wanted)} Purchase Orders ({', '.join(sorted(wanted))}). "
            "Make one receipt per Purchase Order."
        )
    orders: dict[str, dict[str, Any]] = {}
    lines: dict[str, dict[str, Any]] = {}
    if wanted:
        fields = ["name", "docstatus", "workflow_state", "status", "supplier", "company"]
        if brand_flag:
            fields.append(brand_flag)
        orders = {row["name"]: row for row in context.data.fetch_by_names(_PO, sorted(wanted), fields)}
        lines = {
            row["name"]: row
            for row in context.data.fetch_child_records(
                _PO_ITEM, _PO, sorted(orders), ["name", "parent", "item_code", "delivered_by_supplier"]
            )
        }
    for po_name in sorted(wanted):
        order = orders.get(po_name)
        if order is None:
            findings.fail(f"Purchase Order {po_name} does not exist or you cannot read it.")
            continue
        if _num(order.get("docstatus")) != 1:
            findings.fail(f"Purchase Order {po_name} is not submitted (docstatus {order.get('docstatus')}).")
        if order.get("workflow_state") not in approved:
            findings.fail(
                f"Purchase Order {po_name} is in state {order.get('workflow_state')!r}; it must be "
                f"{' or '.join(approved)}."
            )
        if order.get("status") not in open_statuses:
            findings.fail(
                f"Purchase Order {po_name} has status {order.get('status')!r}; goods can be received "
                f"only when it is {' or '.join(open_statuses)}."
            )
        if brand_flag and _truthy(order.get(brand_flag)):
            findings.fail(
                f"Purchase Order {po_name} is brand-fulfilled: the brand delivers to the customer, so "
                "nothing is received into the warehouse."
            )
        for field in ("supplier", "company"):
            sent = header.get(field)
            if not is_blank(sent) and order.get(field) != sent:
                findings.fail(f"Purchase Order {po_name} is for {field} {order.get(field)!r}, not {sent!r}.")
    for index, row in enumerate(rows):
        line_name = row.get("purchase_order_item")
        if is_blank(line_name) or is_blank(row.get("purchase_order")) or row["purchase_order"] not in orders:
            continue
        line = lines.get(line_name)
        if line is None or line.get("parent") != row["purchase_order"]:
            findings.fail(f"Row {index + 1}: {line_name} is not a line of {row['purchase_order']}.", row=index + 1)
            continue
        if line.get("item_code") != row.get("item_code"):
            findings.fail(
                f"Row {index + 1}: the PO line is for item {line.get('item_code')}, the row for "
                f"{row.get('item_code')}.",
                row=index + 1,
            )
        if _truthy(line.get("delivered_by_supplier")):
            findings.fail(
                f"Row {index + 1}: the PO line is delivered by the supplier (drop ship) and is never "
                "received into a warehouse.",
                row=index + 1,
            )
    return findings.result(
        context,
        "Every row links to a line of one approved, open Purchase Order of this supplier.",
        details={
            "purchase_orders": sorted(wanted),
            "evidence": _evidence(
                "C",
                "purchase_receipt.validate_with_previous_doc, Purchase Order workflow",
                "ERPNext compares supplier, company and currency with the PO. The single-PO, "
                "Approved-state and brand checks are policy.",
            ),
        },
    )


def receipt_qty_within_pending(context: EvaluationContext) -> dict[str, Any]:
    """Accepted + rejected qty per PO line is at most the line qty not yet received (plus the allowance)."""
    if context.param("rows_from", "payload") == "stored":
        record, rows, stop = _stored_rows(
            context, _PR, _PR_ITEM, ["is_return"],
            ["item_code", "qty", "rejected_qty", "purchase_order", "purchase_order_item"],
        )
        if stop:
            return stop
        if _truthy(record.get("is_return")):
            return _not_applicable(context, f"{record['name']} is a return")
    else:
        rows = _payload_rows(context)
        if not rows:
            return context.needs_input("The Purchase Receipt needs at least one item row.", ["items"])
    site_allowance = _num(context.required_param("over_receipt_allowance_percent"))
    findings = Findings()
    per_line: dict[str, Decimal] = {}
    parents: set[str] = set()
    for index, row in enumerate(rows):
        qty, rejected = _num(row.get("qty")), _num(row.get("rejected_qty"))
        if qty < 0 or rejected < 0:
            findings.fail(f"Row {index + 1}: qty and rejected_qty cannot be negative on a receipt.", row=index + 1)
        if is_blank(row.get("purchase_order_item")) or is_blank(row.get("purchase_order")):
            continue
        per_line[row["purchase_order_item"]] = per_line.get(row["purchase_order_item"], _ZERO) + qty + rejected
        parents.add(row["purchase_order"])
    lines = {
        row["name"]: row
        for row in context.data.fetch_child_records(
            _PO_ITEM, _PO, sorted(parents), ["name", "parent", "item_code", "qty", "received_qty"]
        )
    } if parents else {}
    codes = sorted({str(line.get("item_code")) for line in lines.values() if line.get("item_code")})
    item_allowance = {
        row["name"]: _num(row.get("over_delivery_receipt_allowance"))
        for row in context.data.fetch_by_names("Item", codes, ["name", "over_delivery_receipt_allowance"])
    } if codes else {}
    checked = []
    for line_name, sent in per_line.items():
        line = lines.get(line_name)
        if line is None:
            continue
        ordered, received = _num(line.get("qty")), _num(line.get("received_qty"))
        allowance = item_allowance.get(line.get("item_code")) or site_allowance
        limit = ordered * (1 + allowance / 100) - received
        checked.append({"line": line_name, "item_code": line.get("item_code"), "ordered": str(ordered),
                        "received": str(received), "receiving": str(sent), "allowance_percent": str(allowance)})
        if sent > limit:
            findings.fail(
                f"{line.get('item_code')}: receiving {_fmt(sent)} but only {_fmt(max(limit, _ZERO))} of "
                f"{_fmt(ordered)} is still pending on {line.get('parent')}. ERPNext refuses this with "
                "'This document is over limit by Qty'.",
                line=line_name,
            )
    return findings.result(
        context,
        "Every PO line receives no more than it still has pending.",
        details={
            "lines": checked,
            "site_over_receipt_allowance_percent": str(site_allowance),
            "evidence": _evidence(
                "V",
                "Purchase Receipt status_updater (Purchase Order Item.received_qty), OverAllowanceError",
                "PO line received_qty counts submitted receipts (accepted + rejected); the limit is checked "
                "at Complete QC. The allowance is Item.over_delivery_receipt_allowance, else the configured "
                "site percent (Stock Settings.over_delivery_receipt_allowance, 0 on erp.localhost).",
            ),
        },
    )


def receipt_warehouses_valid(context: EvaluationContext) -> dict[str, Any]:
    """Accepted warehouses exist, are not groups or disabled, belong to the company and are QC warehouses."""
    rows = _payload_rows(context)
    if not rows:
        return context.needs_input("The Purchase Receipt needs at least one item row.", ["items"])
    qc_flag = context.required_param("qc_flag_field")
    qc_on_returns = bool(context.param("qc_flag_on_returns", False))
    is_return = _truthy(context.payload.get("is_return"))
    findings = Findings()
    if context.param("require_set_warehouse", False) and not is_return and is_blank(context.payload.get("set_warehouse")):
        findings.need("set_warehouse", "set_warehouse (Accepted Warehouse) is mandatory on this site's Purchase Receipt.")
    wanted: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        warehouse = row.get("warehouse") or context.payload.get("set_warehouse")
        if is_blank(warehouse):
            findings.need(f"{_label(index)}.warehouse", f"Row {index + 1} has no accepted warehouse (or set_warehouse).")
            continue
        wanted.setdefault(str(warehouse), []).append(index)
    records = {
        row["name"]: row
        for row in context.data.fetch_by_names(
            "Warehouse", sorted(wanted), ["name", "is_group", "disabled", "company", qc_flag]
        )
    } if wanted else {}
    company = context.payload.get("company")
    for warehouse, indexes in wanted.items():
        record = records.get(warehouse)
        rows_text = ", ".join(str(index + 1) for index in indexes)
        if record is None:
            findings.fail(f"Warehouse {warehouse!r} (rows {rows_text}) does not exist or cannot be read.")
            continue
        if _truthy(record.get("is_group")):
            findings.fail(f"Warehouse {warehouse} is a group warehouse.")
        if _truthy(record.get("disabled")):
            findings.fail(f"Warehouse {warehouse} is disabled.")
        if not is_blank(company) and record.get("company") != company:
            findings.fail(f"Warehouse {warehouse} belongs to {record.get('company')}, not {company}.")
        if (not is_return or qc_on_returns) and not _truthy(record.get(qc_flag)):
            findings.fail(
                f"Warehouse {warehouse} (rows {rows_text}) is not a QC warehouse. Goods are received into "
                "the QC (dock) warehouse and moved to racks by the putaway Stock Entry."
            )
    return findings.result(
        context,
        "Every accepted warehouse is a usable QC warehouse.",
        details={
            "warehouses": sorted(wanted),
            "evidence": _evidence(
                "C",
                f"Warehouse.{qc_flag}, purchase_receipt.make_stock_entry",
                "The putaway mapper moves stock out of the receipt row warehouse, so the receipt "
                "lands in the QC warehouse first. The QC flag requirement is site policy; set_warehouse "
                "is mandatory on erp.localhost (MandatoryError on save).",
            ),
        },
    )


def _merged_receipt_rows(context: EvaluationContext, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Payload rows; on Update overlaid on the stored rows (by row ``name``) with the stored header."""
    header = dict(context.payload)
    name = generic.target_name(context)
    if context.operation == "Create" or not name:
        return rows, header
    record, stored, stop = _stored_rows(
        context, _PR, _PR_ITEM, ["rejected_warehouse", "set_warehouse", "is_return"],
        ["name", "item_code", "qty", "rejected_qty", "received_qty", "warehouse", "rejected_warehouse"],
    )
    if stop:
        return rows, header
    header = {**record, **header}
    by_name = {row["name"]: row for row in stored}
    merged = []
    for row in rows:
        # ERPNext recomputes received_qty only when it is empty, so a stored value is kept.
        merged.append({**by_name.get(row.get("name"), {}), **row})
    return merged, header


def receipt_rejected_qty_consistent(context: EvaluationContext) -> dict[str, Any]:
    """Rejected rows name a rejected warehouse; received = accepted + rejected; warehouses differ."""
    rows = _payload_rows(context)
    if not rows:
        return _not_applicable(context, "no item rows were sent")
    rejected_flag = context.required_param("rejected_flag_field")
    rows, header = _merged_receipt_rows(context, rows)
    is_return = _truthy(header.get("is_return"))
    findings = Findings()
    wanted: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        qty, rejected = _num(row.get("qty")), _num(row.get("rejected_qty"))
        received = to_decimal(row.get("received_qty"))
        if not is_return and rejected < 0:
            findings.fail(f"Row {index + 1}: rejected_qty cannot be negative.", row=index + 1)
        if received not in (None, _ZERO) and received != qty + rejected:
            findings.fail(
                f"Row #{index + 1}: Received Qty must be equal to Accepted + Rejected Qty for Item "
                f"{row.get('item_code')} ({_fmt(received)} sent, {_fmt(qty + rejected)} = {_fmt(qty)} + {_fmt(rejected)}).",
                row=index + 1,
            )
        if rejected == _ZERO:
            continue
        warehouse = row.get("rejected_warehouse") or header.get("rejected_warehouse")
        if is_blank(warehouse):
            findings.need(
                f"{_label(index)}.rejected_warehouse",
                f"Row {index + 1} rejects {_fmt(rejected)} but names no rejected warehouse.",
            )
            continue
        accepted = row.get("warehouse") or header.get("set_warehouse")
        if accepted and accepted == warehouse:
            findings.fail(f"Row #{index + 1}: Accepted Warehouse and Rejected Warehouse cannot be same.", row=index + 1)
        wanted.setdefault(str(warehouse), []).append(index)
    records = {
        row["name"]: row
        for row in context.data.fetch_by_names(
            "Warehouse", sorted(wanted), ["name", "is_group", "disabled", rejected_flag]
        )
    } if wanted else {}
    for warehouse in wanted:
        record = records.get(warehouse)
        if record is None:
            findings.fail(f"Rejected warehouse {warehouse!r} does not exist or cannot be read.")
            continue
        if _truthy(record.get("is_group")) or _truthy(record.get("disabled")):
            findings.fail(f"Rejected warehouse {warehouse} is a group or disabled.")
        if not _truthy(record.get(rejected_flag)):
            findings.fail(f"Warehouse {warehouse} is not flagged {rejected_flag}; use the rejected warehouse.")
    return findings.result(
        context,
        "Accepted and rejected quantities are consistent.",
        details={
            "rejected_warehouses": sorted(wanted),
            "evidence": _evidence(
                "C",
                "BuyingController.validate_accepted_rejected_qty, validate_rejected_warehouse",
                f"ERPNext throws on the quantity and same-warehouse checks. The {rejected_flag} flag is "
                "only a client-side default filter on the form; requiring it is policy.",
            ),
        },
    )


def receipt_batch_mandatory(context: EvaluationContext) -> dict[str, Any]:
    """Rows of batch-tracked items carry ``batch_no`` (Complete QC refuses them otherwise)."""
    source = context.param("rows_from", "payload")
    missing_status = context.param("missing_status", "fail")
    if source == "stored":
        _record, rows, stop = _stored_rows(context, _PR, _PR_ITEM, ["docstatus"], ["item_code", "batch_no"])
        if stop:
            return stop
    else:
        rows = _payload_rows(context)
        if not rows:
            return _not_applicable(context, "no item rows were sent")
    codes = sorted({row["item_code"] for row in rows if not is_blank(row.get("item_code"))})
    items = {row["name"]: row for row in context.data.fetch_by_names("Item", codes, ["name", "has_batch_no"])} if codes else {}
    missing = [
        f"Row #{row.get('idx') or index + 1}: {row['item_code']}"
        for index, row in enumerate(rows)
        if not is_blank(row.get("item_code"))
        and _truthy(items.get(row["item_code"], {}).get("has_batch_no"))
        and is_blank(row.get("batch_no"))
    ]
    details = {
        "missing": missing,
        "evidence": _evidence(
            "C",
            "PurchaseReceiptExtends.check_batch_no",
            "Runs when workflow_state changes to Pending Putaway. It reads the row field batch_no; a "
            "serial and batch bundle alone does not satisfy it.",
        ),
    }
    if not missing:
        return context.passed("Every batch-tracked row has a batch number.", details)
    message = "Batch Number is mandatory for the following item(s): " + ", ".join(missing)
    if missing_status == "warning":
        return context.warning(message + ". The draft can be saved, but Complete QC will refuse it.", details)
    return context.failed(message + ".", details)


def internal_supplier_stop(context: EvaluationContext) -> dict[str, Any]:
    """Internal-supplier receipts get their warehouses from the Delivery Note: stop and ask."""
    key = context.param("confirmation_key", "internal_supplier_receipt_acknowledged")
    supplier = context.payload.get("supplier")
    if is_blank(supplier):
        return context.needs_input("The supplier is required.", ["supplier"])
    rows = context.data.fetch_records("Supplier", ["name", "is_internal_supplier"], [("name", "=", supplier)])
    internal = bool(rows) and _truthy(rows[0].get("is_internal_supplier"))
    internal = internal or _truthy(context.payload.get("is_internal_supplier"))
    reference = context.payload.get("inter_company_reference")
    details = {
        "supplier": supplier,
        "inter_company_reference": reference,
        "evidence": _evidence(
            "C",
            "PurchaseReceiptExtends.set_warehouses_from_delivery_note",
            "For an internal supplier with inter_company_reference, validate overwrites set_warehouse, "
            "set_from_warehouse, rejected_warehouse and empty row warehouses from the Delivery Note and "
            "its Sales Order. That inter-company transfer is not part of this process.",
        ),
    }
    if not internal and is_blank(reference):
        return context.passed(f"{supplier} is not an internal supplier.", details)
    message = (
        f"{supplier} is an internal supplier. The server will take the warehouses from the Delivery "
        f"Note{(' ' + reference) if reference else ''}, not from this request. Confirm that this "
        "inter-company receipt is intended."
    )
    if context.is_confirmed(key):
        return context.warning("Acknowledged by the user: " + message, details)
    return context.needs_confirmation(message, [key], details)


def receipt_duplicate_guard(context: EvaluationContext) -> dict[str, Any]:
    """No other open (Draft / Pending QC) receipt already covers the same PO lines."""
    rows = _payload_rows(context)
    if not rows:
        return _not_applicable(context, "no item rows were sent")
    states = list(context.required_param("open_states"))
    key = context.param("confirmation_key", "duplicate_receipt_acknowledged")
    own = generic.target_name(context)
    lines = {row["purchase_order_item"] for row in rows if not is_blank(row.get("purchase_order_item"))}
    orders = sorted({row["purchase_order"] for row in rows if not is_blank(row.get("purchase_order"))})
    if not lines:
        return _not_applicable(context, "no row links a PO line")
    parents: dict[str, dict[str, Any]] = {}
    for order in orders:
        for parent in context.data.fetch_parents_by_child(
            _PR, _PR_ITEM, "purchase_order", order, ["docstatus", "workflow_state"],
            [("docstatus", "=", 0), ("workflow_state", "in", states)],
        ):
            if parent["name"] != own:
                parents[parent["name"]] = parent
    clashes: dict[str, list[str]] = {}
    if parents:
        for row in context.data.fetch_child_records(
            _PR_ITEM, _PR, sorted(parents), ["parent", "purchase_order_item", "item_code", "qty", "rejected_qty"]
        ):
            if row.get("purchase_order_item") in lines:
                clashes.setdefault(row["parent"], []).append(str(row.get("item_code")))
    details = {
        "existing": {
            name: {"workflow_state": parents[name].get("workflow_state"), "items": sorted(set(items))}
            for name, items in clashes.items()
        },
        "evidence": _evidence(
            "P",
            "Purchase Receipt Item.purchase_order_item",
            "Open receipts do not count in the PO line received_qty until they are submitted, so a "
            "second draft for the same line can over-receive. Counts only receipts you may read.",
        ),
    }
    if not clashes:
        return context.passed("No other open receipt covers these PO lines.", details)
    listed = "; ".join(
        f"{name} ({parents[name].get('workflow_state')}: {', '.join(sorted(set(items)))})"
        for name, items in sorted(clashes.items())
    )
    message = f"Open receipts already cover these PO lines: {listed}. Use the existing receipt or confirm a second one."
    if context.is_confirmed(key):
        return context.warning("Acknowledged by the user: " + message, details)
    return context.needs_confirmation(message, [key], details)


def _return_source(context: EvaluationContext, fields: list[str]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    source = context.payload.get("return_against")
    if is_blank(source):
        return None, context.needs_input("A return needs return_against (the original Purchase Receipt).", ["return_against"])
    rows = context.data.fetch_records(_PR, list(dict.fromkeys(["name", *fields])), [("name", "=", source)])
    if not rows:
        return None, context.failed(f"Purchase Receipt {source} does not exist or you cannot read it.")
    return rows[0], None


def return_source_eligible(context: EvaluationContext) -> dict[str, Any]:
    """``return_against`` is a submitted, non-return receipt of the same supplier and company."""
    record, stop = _return_source(context, ["docstatus", "is_return", "supplier", "company", "workflow_state"])
    if stop:
        return stop
    findings = Findings()
    if _num(record.get("docstatus")) != 1:
        findings.fail(f"{record['name']} is not submitted (docstatus {record.get('docstatus')}).")
    if _truthy(record.get("is_return")):
        findings.fail(f"{record['name']} is itself a return.")
    for field in ("supplier", "company"):
        sent = context.payload.get(field)
        if not is_blank(sent) and record.get(field) != sent:
            findings.fail(f"{record['name']} is for {field} {record.get(field)!r}, not {sent!r}.")
    return findings.result(
        context,
        f"{record['name']} can be returned against.",
        details={
            "return_against": record["name"],
            "workflow_state": record.get("workflow_state"),
            "evidence": _evidence("C", "erpnext.controllers.sales_and_purchase_return.validate_return_against",
                                  "ERPNext requires a submitted original of the same party and company."),
        },
    )


def _source_rows(context: EvaluationContext, fields: list[str]) -> dict[str, dict[str, Any]]:
    source = context.payload.get("return_against")
    if is_blank(source):
        return {}
    return {
        row["name"]: row
        for row in context.data.fetch_child_records(_PR_ITEM, _PR, [source], list(dict.fromkeys(["name", "parent", *fields])))
    }


def return_qty_valid(context: EvaluationContext) -> dict[str, Any]:
    """Return rows have negative quantities, not more than is still returnable from the source row."""
    rows = _payload_rows(context)
    if not rows:
        return context.needs_input("The return needs at least one item row.", ["items"])
    sources = _source_rows(context, ["item_code", "qty", "rejected_qty", "received_qty", "returned_qty", "conversion_factor"])
    findings = Findings()
    total = _ZERO
    positive = False
    for index, row in enumerate(rows):
        qty, rejected = _num(row.get("qty")), _num(row.get("rejected_qty"))
        total += qty + rejected
        if qty > 0 or rejected > 0:
            positive = True
            findings.fail(f"Row {index + 1}: return quantities must be negative (qty {_fmt(qty)}, rejected {_fmt(rejected)}).", row=index + 1)
            continue
        returning = -(qty + rejected)
        limit = to_decimal(row.get("custom_total_returnable_qty"))
        basis = "custom_total_returnable_qty"
        source = sources.get(row.get("purchase_receipt_item"))
        if limit is None and source is not None:
            limit = _num(source.get("received_qty")) - abs(_num(source.get("returned_qty")))
            basis = "source row received_qty - returned_qty"
        if limit is not None and returning > limit:
            findings.fail(
                f"Row {index + 1} ({row.get('item_code')}): returning {_fmt(returning)}, only {_fmt(max(limit, _ZERO))} "
                f"is returnable ({basis}).",
                row=index + 1,
            )
    if total == _ZERO and not positive:
        findings.fail("The return moves no quantity: every row is 0.")
    return findings.result(
        context,
        "Return quantities are negative and within what is returnable.",
        details={
            "evidence": _evidence(
                "C",
                "api.purchase_receipt.make_custom_purchase_return, ERPNext validate_returned_items",
                "kindlife's return builder sets custom_total_returnable_qty to the count of Active serials; "
                "without it the source row received_qty minus returned_qty is used. ERPNext checks again on save.",
            ),
        },
    )


def return_row_linkage(context: EvaluationContext) -> dict[str, Any]:
    """Every return row keeps ``purchase_receipt_item`` of a row of ``return_against`` with the same item."""
    rows = _payload_rows(context)
    if not rows:
        return context.needs_input("The return needs at least one item row.", ["items"])
    if is_blank(context.payload.get("return_against")):
        return context.needs_input("A return needs return_against.", ["return_against"])
    sources = _source_rows(context, ["item_code"])
    findings = Findings()
    for index, row in enumerate(rows):
        link = row.get("purchase_receipt_item")
        if is_blank(link):
            findings.need(f"{_label(index)}.purchase_receipt_item", f"Row {index + 1} has no purchase_receipt_item.")
            continue
        source = sources.get(link)
        if source is None:
            findings.fail(f"Row {index + 1}: {link} is not a row of {context.payload['return_against']}.", row=index + 1)
        elif source.get("item_code") != row.get("item_code"):
            findings.fail(
                f"Row {index + 1}: the source row is item {source.get('item_code')}, the return row {row.get('item_code')}.",
                row=index + 1,
            )
    return findings.result(
        context,
        "Every return row points at its source row.",
        details={"evidence": _evidence("C", "Purchase Receipt Item.purchase_receipt_item",
                                       "ERPNext updates the source row returned_qty through this link.")},
    )


def _split_serials(text: Any) -> list[str]:
    if not isinstance(text, str):
        return []
    return [item.strip() for item in text.replace(",", "\n").split("\n") if item.strip()]


def return_serials_not_locked(context: EvaluationContext) -> dict[str, Any]:
    """A stored return's serials are not inside a submitted Stock Entry still in the scanning state."""
    state = context.required_param("locking_state")
    record, rows, stop = _stored_rows(context, _PR, _PR_ITEM, ["is_return"], ["serial_no", "rejected_serial_no"])
    if stop:
        return stop
    if not _truthy(record.get("is_return")):
        return _not_applicable(context, f"{record['name']} is not a return")
    serials = list(dict.fromkeys(s for row in rows for s in [*_split_serials(row.get("serial_no")), *_split_serials(row.get("rejected_serial_no"))]))
    details: dict[str, Any] = {
        "serials_checked": len(serials),
        "evidence": _evidence(
            "C",
            "api.purchase_receipt.purchase_return_on_submit",
            f"On submit of a return the server refuses serials found in a Serial and Batch Bundle of a "
            f"submitted Stock Entry in {state!r}. It reads only the row serial_no / rejected_serial_no text.",
        ),
    }
    if not serials:
        return context.passed("The return lists no serial numbers in serial_no / rejected_serial_no.", details)
    entries = context.data.fetch_records(_SE, ["name"], [("docstatus", "=", 1), ("workflow_state", "=", state)], page_length=500)
    names = [row["name"] for row in entries]
    bundles: dict[str, str] = {}
    for chunk in _chunks(names):
        for row in context.data.fetch_records(
            "Serial and Batch Bundle", ["name", "voucher_no"], [("voucher_no", "in", chunk)], page_length=500
        ):
            bundles[row["name"]] = row["voucher_no"]
    locked: dict[str, list[str]] = {}
    if bundles:
        for chunk in _chunks(serials):
            for row in context.data.fetch_child_records(
                "Serial and Batch Entry", "Serial and Batch Bundle", sorted(bundles), ["parent", "serial_no"],
                [("serial_no", "in", chunk)],
            ):
                locked.setdefault(bundles[row["parent"]], []).append(row["serial_no"])
    details["locked"] = {name: sorted(set(values)) for name, values in locked.items()}
    if locked:
        listed = "; ".join(f"{name}: {', '.join(sorted(set(values))[:5])}" for name, values in sorted(locked.items()))
        return context.failed(
            f"Serial numbers of this return are locked in Stock Entries still in {state}: {listed}. Complete "
            "the scanning or cancel those entries first.",
            details,
        )
    return context.passed(f"No serial of this return is locked in a Stock Entry in {state}.", details)


def qc_outcome_confirmation(context: EvaluationContext) -> dict[str, Any]:
    """The user confirms the stored accepted / rejected quantity of every row before Complete QC."""
    key = context.param("confirmation_key", "qc_quantities_confirmed")
    record, rows, stop = _stored_rows(
        context, _PR, _PR_ITEM, ["rejected_warehouse", "set_warehouse"],
        ["item_code", "qty", "rejected_qty", "received_qty", "warehouse", "rejected_warehouse", "batch_no"],
    )
    if stop:
        return stop
    findings = Findings()
    summary = []
    for row in rows:
        idx = row.get("idx")
        qty, rejected, received = _num(row.get("qty")), _num(row.get("rejected_qty")), _num(row.get("received_qty"))
        summary.append({"row": idx, "item_code": row.get("item_code"), "accepted": str(qty),
                        "rejected": str(rejected), "received": str(received), "batch_no": row.get("batch_no")})
        if received != qty + rejected:
            findings.fail(f"Row #{idx}: Received Qty must be equal to Accepted + Rejected Qty for Item {row.get('item_code')}.")
        rejected_wh = row.get("rejected_warehouse") or record.get("rejected_warehouse")
        if rejected and is_blank(rejected_wh):
            findings.fail(f"Row #{idx}: rejected qty {_fmt(rejected)} has no rejected warehouse.")
        if rejected and rejected_wh and rejected_wh == (row.get("warehouse") or record.get("set_warehouse")):
            findings.fail(f"Row #{idx}: Accepted Warehouse and Rejected Warehouse cannot be same.")
        if qty == _ZERO and rejected == _ZERO:
            findings.warn(f"Row #{idx} ({row.get('item_code')}) has no accepted or rejected quantity.")
    if rows and all(_num(row.get("qty")) == _ZERO and _num(row.get("rejected_qty")) == _ZERO for row in rows):
        findings.fail(
            f"Every row of {record['name']} has accepted and rejected qty 0. The server accepts Complete QC, "
            "but no stock is posted. Enter the QC quantities first."
        )
    listing = "; ".join(f"#{item['row']} {item['item_code']}: accepted {_fmt(_num(item['accepted']))}, rejected "
                        f"{_fmt(_num(item['rejected']))}" for item in summary)
    message = f"Complete QC of {record['name']} posts stock with these quantities: {listing}. Confirm they are the QC result."
    if context.is_confirmed(key):
        pass_message = "The user confirmed the QC quantities: " + listing
    else:
        findings.confirm(key, message)
        pass_message = message
    return findings.result(
        context,
        pass_message,
        details={
            "document": record["name"],
            "rows": summary,
            "evidence": _evidence("P", "Purchase Receipt workflow Complete QC",
                                  "Accepted qty enters the QC warehouse, rejected qty the rejected warehouse. "
                                  "The QC result is never assumed to be 'all accepted'."),
        },
    )


# ========================================================================= Stock Entry


def _entry_rows(
    context: EvaluationContext, header_fields: list[str], row_fields: list[str]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
    """Rows of the entry: the stored rows (``rows_from = stored``) or the payload rows with header defaults."""
    if context.param("rows_from", "payload") == "stored":
        return _stored_rows(context, _SE, _SE_ITEM, header_fields, row_fields)
    rows = _payload_rows(context)
    if not rows:
        return None, [], context.needs_input("The Stock Entry needs at least one item row.", ["items"])
    header = dict(context.payload)
    if is_blank(header.get("purpose")) and not is_blank(header.get("stock_entry_type")):
        # ERPNext fetches purpose from the Stock Entry Type; the standard types share the purpose name.
        header["purpose"] = header["stock_entry_type"]
    for index, row in enumerate(rows):
        row.setdefault("idx", index + 1)
        if is_blank(row.get("s_warehouse")) and not is_blank(header.get("from_warehouse")):
            row["s_warehouse"] = header["from_warehouse"]
        if is_blank(row.get("t_warehouse")) and not is_blank(header.get("to_warehouse")):
            row["t_warehouse"] = header["to_warehouse"]
    return header, rows, None


def _referenced_receipt(rows: list[dict[str, Any]]) -> tuple[str | None, list[str]]:
    """The receipt the server will use (first row), and every distinct reference."""
    refs = list(dict.fromkeys(row["reference_purchase_receipt"] for row in rows if not is_blank(row.get("reference_purchase_receipt"))))
    first = rows[0].get("reference_purchase_receipt") if rows else None
    return (first if not is_blank(first) else None), refs


def _receipt_accepted(context: EvaluationContext, receipt: str) -> tuple[dict[str, Decimal], list[dict[str, Any]]]:
    rows = context.data.fetch_child_records(
        _PR_ITEM, _PR, [receipt], ["parent", "item_code", "qty", "stock_qty", "conversion_factor", "warehouse", "batch_no"]
    )
    accepted: dict[str, Decimal] = {}
    for row in rows:
        accepted[row["item_code"]] = accepted.get(row["item_code"], _ZERO) + _stock_qty(row, "stock_qty")
    return accepted, rows


def _moved_for_receipt(context: EvaluationContext, receipt: str, exclude: str | None) -> tuple[dict[str, Decimal], list[str], list[str]]:
    """Stock qty per item moved by submitted entries that reference the receipt, plus submitted and draft names."""
    parents = context.data.fetch_parents_by_child(
        _SE, _SE_ITEM, "reference_purchase_receipt", receipt, ["docstatus", "workflow_state"], [("docstatus", "in", [0, 1])]
    )
    submitted = sorted(row["name"] for row in parents if _num(row.get("docstatus")) == 1 and row["name"] != exclude)
    drafts = sorted(row["name"] for row in parents if _num(row.get("docstatus")) == 0 and row["name"] != exclude)
    moved: dict[str, Decimal] = {}
    if submitted:
        for row in context.data.fetch_child_records(
            _SE_ITEM, _SE, submitted, ["parent", "item_code", "qty", "transfer_qty", "conversion_factor", "reference_purchase_receipt"]
        ):
            if row.get("reference_purchase_receipt") == receipt:
                moved[row["item_code"]] = moved.get(row["item_code"], _ZERO) + _stock_qty(row, "transfer_qty")
    return moved, submitted, drafts


def _payload_by_item(rows: list[dict[str, Any]], receipt: str) -> dict[str, Decimal]:
    sent: dict[str, Decimal] = {}
    for row in rows:
        if row.get("reference_purchase_receipt") == receipt and not is_blank(row.get("item_code")):
            sent[row["item_code"]] = sent.get(row["item_code"], _ZERO) + _stock_qty(row, "transfer_qty")
    return sent


def putaway_receipt_valid(context: EvaluationContext) -> dict[str, Any]:
    """Putaway rows reference one submitted, non-return receipt in the putaway state."""
    states = list(context.required_param("receipt_states"))
    purposes = list(context.param("putaway_purposes", ["Material Transfer"]))
    header, rows, stop = _entry_rows(context, [], ["reference_purchase_receipt"])
    if stop:
        return stop
    first, refs = _referenced_receipt(rows)
    if not refs:
        return _not_applicable(context, "no row references a Purchase Receipt")
    findings = Findings()
    unreferenced = [str(row.get("idx")) for row in rows if is_blank(row.get("reference_purchase_receipt"))]
    if len(refs) > 1:
        findings.fail(f"Rows reference several receipts ({', '.join(refs)}). The server reads only the first row: one entry per receipt.")
    if unreferenced:
        findings.fail(
            f"Rows {', '.join(unreferenced)} have no reference_purchase_receipt while others do"
            + ("; the server reads only row 1, which has none, so the receipt would never be completed." if first is None else ".")
        )
    if purposes and header.get("purpose") not in purposes:
        findings.fail(f"A putaway entry must have purpose {' or '.join(purposes)}, not {header.get('purpose')!r}.")
    header_ref = header.get("purchase_receipt_no")
    if not is_blank(header_ref) and header_ref not in refs:
        findings.warn(f"Header purchase_receipt_no {header_ref} is not used by the flow; the rows reference {', '.join(refs)}.")
    records = {row["name"]: row for row in context.data.fetch_by_names(
        _PR, refs, ["name", "docstatus", "workflow_state", "is_return", "company"])}
    for ref in refs:
        record = records.get(ref)
        if record is None:
            findings.fail(f"Purchase Receipt {ref} does not exist or you cannot read it.")
            continue
        if _num(record.get("docstatus")) != 1:
            findings.fail(f"Purchase Receipt {ref} is not submitted (QC not completed).")
        if record.get("workflow_state") not in states:
            findings.fail(f"Purchase Receipt {ref} is in state {record.get('workflow_state')!r}; putaway needs {' or '.join(states)}.")
        if _truthy(record.get("is_return")):
            findings.fail(f"Purchase Receipt {ref} is a return; returns are not put away.")
        if not is_blank(header.get("company")) and record.get("company") != header.get("company"):
            findings.fail(f"Purchase Receipt {ref} belongs to {record.get('company')}, not {header.get('company')}.")
    return findings.result(
        context,
        f"The entry puts away {refs[0]}, which is waiting for putaway.",
        details={
            "receipt": first,
            "references": refs,
            "evidence": _evidence(
                "C",
                "StockEntryExtends.update_related_pr",
                "The link is the row field reference_purchase_receipt; only the first row is read. The server "
                "does not check the receipt state or purpose: those checks are policy.",
            ),
        },
    )


def putaway_source_matches_receipt(context: EvaluationContext) -> dict[str, Any]:
    """Each putaway row moves an item of the receipt out of that item's receipt warehouse."""
    _header, rows, stop = _entry_rows(context, [], ["item_code", "s_warehouse", "batch_no", "reference_purchase_receipt"])
    if stop:
        return stop
    _first, refs = _referenced_receipt(rows)
    if not refs:
        return _not_applicable(context, "no row references a Purchase Receipt")
    findings = Findings()
    receipt_rows: dict[str, list[dict[str, Any]]] = {}
    for ref in refs:
        receipt_rows[ref] = _receipt_accepted(context, ref)[1]
    for row in rows:
        ref = row.get("reference_purchase_receipt")
        if is_blank(ref):
            continue
        matching = [item for item in receipt_rows.get(ref, []) if item.get("item_code") == row.get("item_code")]
        if not matching:
            findings.fail(f"Row {row.get('idx')}: item {row.get('item_code')} is not on receipt {ref}.", row=row.get("idx"))
            continue
        warehouses = sorted({str(item.get("warehouse")) for item in matching})
        if row.get("s_warehouse") not in warehouses:
            findings.fail(
                f"Row {row.get('idx')}: source warehouse {row.get('s_warehouse')!r} is not where {ref} received "
                f"{row.get('item_code')} ({', '.join(warehouses)}).",
                row=row.get("idx"),
            )
        batches = {item.get("batch_no") for item in matching if not is_blank(item.get("batch_no"))}
        if batches and not is_blank(row.get("batch_no")) and row["batch_no"] not in batches:
            findings.warn(f"Row {row.get('idx')}: batch {row['batch_no']} is not a batch {ref} received for {row.get('item_code')}.")
    return findings.result(
        context,
        "Every putaway row moves stock out of the receipt's warehouse.",
        details={"evidence": _evidence("C", "api.purchase_receipt.make_stock_entry",
                                       "The mapper copies the receipt row warehouse into s_warehouse.")},
    )


def entry_rows_valid(context: EvaluationContext) -> dict[str, Any]:
    """Rows have positive qty and usable source / target warehouses for the purpose."""
    source_required = list(context.param("source_required_purposes", ["Material Transfer"]))
    target_required = list(context.param("target_required_purposes", ["Material Transfer", "Material Receipt"]))
    forbidden_flags = list(context.param("putaway_target_forbidden_flags", []))
    header, rows, stop = _entry_rows(context, ["purpose", "company"], ["item_code", "qty", "s_warehouse", "t_warehouse", "reference_purchase_receipt"])
    if stop:
        return stop
    purpose = header.get("purpose")
    findings = Findings()
    wanted: set[str] = set()
    for index, row in enumerate(rows):
        idx = row.get("idx") or index + 1
        if is_blank(row.get("item_code")):
            findings.need(f"{_label(index)}.item_code", f"Row {idx} has no item_code.")
        if _num(row.get("qty")) <= 0:
            findings.fail(f"Row {idx}: qty must be above 0.", row=idx)
        source, target = row.get("s_warehouse"), row.get("t_warehouse")
        if purpose in source_required and is_blank(source):
            findings.need(f"{_label(index)}.s_warehouse", f"Row {idx} needs a source warehouse for {purpose}.")
        if purpose in target_required and is_blank(target):
            findings.need(f"{_label(index)}.t_warehouse", f"Row {idx} needs a target warehouse for {purpose}.")
        if not is_blank(source) and source == target:
            findings.fail(f"Row {idx}: source and target warehouse are both {source}.", row=idx)
        wanted.update(value for value in (source, target) if not is_blank(value))
    fields = list(dict.fromkeys(["name", "is_group", "disabled", "company", *forbidden_flags]))
    records = {row["name"]: row for row in context.data.fetch_by_names("Warehouse", sorted(wanted), fields)} if wanted else {}
    company = header.get("company")
    for name in sorted(wanted):
        record = records.get(name)
        if record is None:
            findings.fail(f"Warehouse {name!r} does not exist or cannot be read.")
            continue
        if _truthy(record.get("is_group")):
            findings.fail(f"Warehouse {name} is a group warehouse.")
        if _truthy(record.get("disabled")):
            findings.fail(f"Warehouse {name} is disabled.")
        if not is_blank(company) and record.get("company") != company:
            findings.fail(f"Warehouse {name} belongs to {record.get('company')}, not {company}.")
    for row in rows:
        target = records.get(row.get("t_warehouse"))
        if target and not is_blank(row.get("reference_purchase_receipt")):
            flags = [flag for flag in forbidden_flags if _truthy(target.get(flag))]
            if flags:
                findings.fail(f"Row {row.get('idx')}: putaway target {target['name']} is flagged {', '.join(flags)}; put away into a rack warehouse.")
    return findings.result(
        context,
        "Every row has a positive quantity and usable warehouses.",
        details={"purpose": purpose, "evidence": _evidence("C", "erpnext StockEntry.validate_warehouse",
                                                         "ERPNext needs a source for transfers and a target for "
                                                         "transfers and receipts; the target flags are policy.")},
    )


def putaway_qty_within_receipt(context: EvaluationContext) -> dict[str, Any]:
    """Per item, the putaway moves at most the receipt's accepted qty not yet moved by submitted entries."""
    _header, rows, stop = _entry_rows(context, [], ["item_code", "qty", "transfer_qty", "conversion_factor", "reference_purchase_receipt"])
    if stop:
        return stop
    receipt, refs = _referenced_receipt(rows)
    if not refs:
        return _not_applicable(context, "no row references a Purchase Receipt")
    if receipt is None or len(refs) > 1:
        return context.needs_input("The rows must reference exactly one receipt, starting with row 1.", ["items.reference_purchase_receipt"])
    accepted, _rows = _receipt_accepted(context, receipt)
    moved, submitted, drafts = _moved_for_receipt(context, receipt, generic.target_name(context))
    sent = _payload_by_item(rows, receipt)
    findings = Findings()
    table = []
    for item, qty in sorted(sent.items()):
        remaining = accepted.get(item, _ZERO) - moved.get(item, _ZERO)
        table.append({"item_code": item, "accepted": str(accepted.get(item, _ZERO)), "moved": str(moved.get(item, _ZERO)), "putaway": str(qty)})
        if qty > remaining:
            findings.fail(
                f"{item}: putting away {_fmt(qty)} but {receipt} has only {_fmt(max(remaining, _ZERO))} accepted qty left "
                f"(accepted {_fmt(accepted.get(item, _ZERO))}, moved {_fmt(moved.get(item, _ZERO))} by submitted entries)."
            )
    if drafts:
        findings.warn(f"Draft putaway entries for {receipt} also exist: {', '.join(drafts)}. They are not counted; submitting both can over-move.")
    return findings.result(
        context,
        f"The putaway stays within the accepted quantity of {receipt}.",
        details={
            "receipt": receipt,
            "items": table,
            "submitted_entries": submitted,
            "draft_entries": drafts,
            "evidence": _evidence("P", "api.purchase_receipt.make_stock_entry",
                                  "The server does not check putaway quantities. Accepted qty only (rejected qty "
                                  "is never mapped); compared in stock UOM."),
        },
    )


def batch_belongs_to_item(context: EvaluationContext) -> dict[str, Any]:
    """Each row's batch belongs to the row's item (strict at submit; advisory at create)."""
    mismatch_status = context.param("mismatch_status", "fail")
    label_field = context.param("batch_label_field", None)
    _header, rows, stop = _entry_rows(context, [], ["item_code", "batch_no"])
    if stop:
        return stop
    batches = sorted({row["batch_no"] for row in rows if not is_blank(row.get("batch_no"))})
    if not batches:
        return _not_applicable(context, "no row names a batch")
    records = {row["name"]: row for row in context.data.fetch_by_names("Batch", batches, ["name", "item"])}
    findings = Findings()
    mismatches = []
    for row in rows:
        batch = row.get("batch_no")
        if is_blank(batch):
            continue
        record = records.get(batch)
        if record is None:
            findings.fail(f"Row {row.get('idx')}: batch {batch!r} does not exist or cannot be read.", row=row.get("idx"))
            continue
        if record.get("item") and record["item"] != row.get("item_code"):
            suggestion = f"create a batch {batch} for {row.get('item_code')}"
            if label_field:
                found = context.data.fetch_records(
                    "Batch", ["name"], [(label_field, "=", batch), ("item", "=", row.get("item_code"))],
                    page_length=1, require_complete=False,
                )
                if found:
                    suggestion = f"use existing batch {found[0]['name']}"
            mismatches.append({"row": row.get("idx"), "item_code": row.get("item_code"), "batch_no": batch,
                               "batch_item": record["item"], "fix": suggestion})
            text = f"Row {row.get('idx')}: batch {batch} belongs to {record['item']}, not {row.get('item_code')}; {suggestion}."
            if mismatch_status == "warning":
                findings.warn(text + " The draft saves, but submit will refuse it.")
            else:
                findings.fail(text)
    return findings.result(
        context,
        "Every batch belongs to its row's item.",
        details={"mismatches": mismatches, "evidence": _evidence(
            "C", "StockEntryExtends.validate_batch_item_match",
            "Runs in on_submit only: one batch connects to one item. A batch with the same "
            f"{label_field or 'label'} for the item is suggested.")},
    )


def no_duplicate_entry_rows(context: EvaluationContext) -> dict[str, Any]:
    """No two rows share item, batch and source warehouse (skipped for putaway-rule receipt entries)."""
    header, rows, stop = _entry_rows(context, ["apply_putaway_rule"], ["item_code", "batch_no", "s_warehouse", "reference_purchase_receipt"])
    if stop:
        return stop
    details = {"evidence": _evidence("C", "StockEntryExtends.validate_duplicate_rows",
                                     "Runs on every save. Skipped when apply_putaway_rule is set and row 1 has "
                                     "reference_purchase_receipt.")}
    if _truthy(header.get("apply_putaway_rule")) and rows and not is_blank(rows[0].get("reference_purchase_receipt")):
        return context.passed("Not applicable: the putaway rule splits a receipt-linked entry.", {**details, "applicable": False})
    seen: dict[tuple, list[Any]] = {}
    for row in rows:
        key = (row.get("item_code"), row.get("batch_no") or None, row.get("s_warehouse") or None)
        seen.setdefault(key, []).append(row.get("idx"))
    findings = Findings()
    for (item, batch, warehouse), indexes in seen.items():
        if len(indexes) > 1:
            findings.fail(
                f"Multiple rows found for Item {item}, Batch {batch}, from Warehouse {warehouse} (rows "
                f"{', '.join(map(str, indexes))}). Please create separate Stock Entries for these rows."
            )
    return findings.result(context, "No two rows share item, batch and source warehouse.", details=details)


def stock_available(context: EvaluationContext) -> dict[str, Any]:
    """The source warehouses hold the quantity each item moves out (Bin.actual_qty, all batches)."""
    _header, rows, stop = _entry_rows(context, [], ["item_code", "qty", "transfer_qty", "conversion_factor", "s_warehouse"])
    if stop:
        return stop
    need: dict[tuple[str, str], Decimal] = {}
    for row in rows:
        if is_blank(row.get("s_warehouse")) or is_blank(row.get("item_code")):
            continue
        key = (row["item_code"], row["s_warehouse"])
        need[key] = need.get(key, _ZERO) + _stock_qty(row, "transfer_qty")
    if not need:
        return _not_applicable(context, "no row moves stock out of a warehouse")
    items = sorted({key[0] for key in need})
    warehouses = sorted({key[1] for key in need})
    bins: dict[tuple[str, str], Decimal] = {}
    for chunk in _chunks(items):
        for row in context.data.fetch_records(
            "Bin", ["item_code", "warehouse", "actual_qty"],
            [("item_code", "in", chunk), ("warehouse", "in", warehouses)], page_length=500,
        ):
            bins[(row["item_code"], row["warehouse"])] = _num(row.get("actual_qty"))
    findings = Findings()
    table = []
    for (item, warehouse), qty in sorted(need.items()):
        have = bins.get((item, warehouse), _ZERO)
        table.append({"item_code": item, "warehouse": warehouse, "needed": str(qty), "actual_qty": str(have)})
        if qty > have:
            findings.fail(f"{item} in {warehouse}: needs {_fmt(qty)}, only {_fmt(have)} in stock.")
    return findings.result(
        context,
        "The source warehouses hold the quantities moved.",
        details={"stock": table, "evidence": _evidence(
            "C", "erpnext stock_ledger NegativeStockError",
            "Bin.actual_qty per item and warehouse (all batches together); batch-level stock is checked by "
            "ERPNext at submit.")},
    )


def partial_putaway_confirmation(context: EvaluationContext) -> dict[str, Any]:
    """A putaway that moves less than the receipt still holds needs the user's approval (it still completes the receipt)."""
    key = context.param("confirmation_key", "partial_putaway_confirmed")
    _header, rows, stop = _entry_rows(context, [], ["item_code", "qty", "transfer_qty", "conversion_factor", "reference_purchase_receipt"])
    if stop:
        return stop
    receipt, refs = _referenced_receipt(rows)
    if not refs:
        return _not_applicable(context, "no row references a Purchase Receipt")
    if receipt is None or len(refs) > 1:
        return context.needs_input("The rows must reference exactly one receipt, starting with row 1.", ["items.reference_purchase_receipt"])
    accepted, _rows = _receipt_accepted(context, receipt)
    moved, _submitted, _drafts = _moved_for_receipt(context, receipt, generic.target_name(context))
    sent = _payload_by_item(rows, receipt)
    short = []
    for item, qty in sorted(accepted.items()):
        remaining = qty - moved.get(item, _ZERO)
        if remaining > 0 and sent.get(item, _ZERO) < remaining:
            short.append({"item_code": item, "remaining": str(remaining), "putaway": str(sent.get(item, _ZERO))})
    details = {"receipt": receipt, "short": short, "evidence": _evidence(
        "C", "StockEntryExtends.update_related_pr",
        "Submitting any entry that references the receipt sets it Completed, whatever quantity it moves.")}
    if not short:
        return context.passed(f"The entry puts away everything {receipt} still holds.", details)
    listing = ", ".join(f"{row['item_code']} {_fmt(_num(row['putaway']))} of {_fmt(_num(row['remaining']))}" for row in short)
    message = (f"This is a partial putaway of {receipt} ({listing}). Submitting it still marks {receipt} Completed. "
               "Confirm the partial putaway.")
    if context.is_confirmed(key):
        return context.warning("Confirmed by the user: " + message, details)
    return context.needs_confirmation(message, [key], details)


def scanning_complete(context: EvaluationContext) -> dict[str, Any]:
    """Serial-tracked or bundled rows have scanned qty equal to qty, unless scanning is skipped."""
    record, rows, stop = _stored_rows(
        context, _SE, _SE_ITEM, ["custom_skip_barcode_scanning"],
        ["item_code", "qty", "custom_scanned_qty", "serial_and_batch_bundle"],
    )
    if stop:
        return stop
    details: dict[str, Any] = {"document": record["name"], "evidence": _rule_evidence_scanning(context)}
    if _truthy(record.get("custom_skip_barcode_scanning")):
        return context.passed("Not applicable: custom_skip_barcode_scanning is set on the entry.", {**details, "applicable": False})
    codes = sorted({row["item_code"] for row in rows if not is_blank(row.get("item_code"))})
    serial = {row["name"]: _truthy(row.get("has_serial_no")) for row in context.data.fetch_by_names("Item", codes, ["name", "has_serial_no"])} if codes else {}
    pending = []
    for row in rows:
        if not serial.get(row.get("item_code")) and is_blank(row.get("serial_and_batch_bundle")):
            continue
        if int(_num(row.get("qty"))) != int(_num(row.get("custom_scanned_qty"))):
            pending.append({"row": row.get("idx"), "item_code": row.get("item_code"),
                            "qty": str(_num(row.get("qty"))), "scanned": str(_num(row.get("custom_scanned_qty")))})
    details["pending"] = pending
    if not pending:
        return context.passed("Scanning is complete for every serial-tracked row.", details)
    listing = ", ".join(f"row {row['row']} {row['item_code']} {_fmt(_num(row['scanned']))}/{_fmt(_num(row['qty']))}" for row in pending)
    return context.failed(f"Scanning is not completed: {listing}. Scan all serial numbers first.", details)


def _rule_evidence_scanning(context: EvaluationContext) -> dict[str, str]:
    return _evidence(
        "C" if context.operation == "Submit" else "P",
        "StockEntryExtends.validate_scanning_complete",
        "The server checks this in on_submit (Draft to Pending Scanning). Complete Scanning has no server "
        "check, so at that action this rule is policy.",
    )


def putaway_receipt_completed(context: EvaluationContext) -> dict[str, Any]:
    """After a putaway submit: the receipt is in the completed state and fully moved, else a warning."""
    expected = context.required_param("expected_state")
    _record, rows, stop = _stored_rows(context, _SE, _SE_ITEM, ["docstatus"], ["reference_purchase_receipt"], prefer_result=True)
    if stop:
        return stop
    receipt, refs = _referenced_receipt(rows)
    if not refs:
        return _not_applicable(context, "no row references a Purchase Receipt")
    findings = Findings()
    if receipt is None:
        findings.warn(f"Row 1 has no receipt reference, so the server did not update {', '.join(refs)}.")
        return findings.result(context, "No receipt was updated.", details={"references": refs})
    if len(refs) > 1:
        findings.warn(f"Rows reference {', '.join(refs)}; only {receipt} (row 1) was updated by the server.")
    state_rows = context.data.fetch_records(_PR, ["name", "workflow_state"], [("name", "=", receipt)])
    state = state_rows[0].get("workflow_state") if state_rows else None
    if state != expected:
        findings.warn(f"{receipt} is in state {state!r}, expected {expected!r} after the putaway.")
    accepted, _rows = _receipt_accepted(context, receipt)
    moved, submitted, _drafts = _moved_for_receipt(context, receipt, None)
    left = {item: qty - moved.get(item, _ZERO) for item, qty in accepted.items() if qty - moved.get(item, _ZERO) > 0}
    if left:
        findings.warn(
            f"{receipt} is marked {state} but {', '.join(f'{item} {_fmt(qty)}' for item, qty in sorted(left.items()))} "
            "is not yet put away (partial putaway)."
        )
    return findings.result(
        context,
        f"{receipt} is {expected} and fully put away.",
        details={"receipt": receipt, "workflow_state": state, "submitted_entries": submitted,
                 "not_put_away": {item: str(qty) for item, qty in left.items()},
                 "evidence": _evidence("C", "StockEntryExtends.update_related_pr",
                                       "Set by frappe.db.set_value on submit, without a quantity check.")},
    )


def receipt_revert_notice(context: EvaluationContext) -> dict[str, Any]:
    """Cancelling a putaway entry sends its receipt back to the putaway state, even if another putaway is submitted."""
    revert_state = context.required_param("revert_state")
    record, rows, stop = _stored_rows(context, _SE, _SE_ITEM, ["docstatus"], ["reference_purchase_receipt"])
    if stop:
        return stop
    receipt, refs = _referenced_receipt(rows)
    details: dict[str, Any] = {"document": record["name"], "references": refs, "evidence": _evidence(
        "C", "StockEntryExtends.on_cancel / update_related_pr",
        "frappe.db.set_value on cancel, with no check of other submitted putaway entries.")}
    if receipt is None:
        return context.passed("No receipt is linked through row 1; cancelling changes no receipt state.", details)
    _moved, submitted, _drafts = _moved_for_receipt(context, receipt, record["name"])
    details.update({"receipt": receipt, "other_submitted_entries": submitted})
    message = f"Cancelling {record['name']} sets {receipt} back to {revert_state}."
    if submitted:
        message += f" This happens even though {', '.join(submitted)} still put away goods of {receipt}; its state will then be wrong."
    return context.warning(message, details)


EVALUATORS: dict[str, Any] = {
    "stock_flow.receipt_po_links_valid": receipt_po_links_valid,
    "stock_flow.receipt_qty_within_pending": receipt_qty_within_pending,
    "stock_flow.receipt_warehouses_valid": receipt_warehouses_valid,
    "stock_flow.receipt_rejected_qty_consistent": receipt_rejected_qty_consistent,
    "stock_flow.receipt_batch_mandatory": receipt_batch_mandatory,
    "stock_flow.internal_supplier_stop": internal_supplier_stop,
    "stock_flow.receipt_duplicate_guard": receipt_duplicate_guard,
    "stock_flow.return_source_eligible": return_source_eligible,
    "stock_flow.return_qty_valid": return_qty_valid,
    "stock_flow.return_row_linkage": return_row_linkage,
    "stock_flow.return_serials_not_locked": return_serials_not_locked,
    "stock_flow.qc_outcome_confirmation": qc_outcome_confirmation,
    "stock_flow.putaway_receipt_valid": putaway_receipt_valid,
    "stock_flow.putaway_source_matches_receipt": putaway_source_matches_receipt,
    "stock_flow.entry_rows_valid": entry_rows_valid,
    "stock_flow.putaway_qty_within_receipt": putaway_qty_within_receipt,
    "stock_flow.batch_belongs_to_item": batch_belongs_to_item,
    "stock_flow.no_duplicate_entry_rows": no_duplicate_entry_rows,
    "stock_flow.stock_available": stock_available,
    "stock_flow.partial_putaway_confirmation": partial_putaway_confirmation,
    "stock_flow.scanning_complete": scanning_complete,
    "stock_flow.putaway_receipt_completed": putaway_receipt_completed,
    "stock_flow.receipt_revert_notice": receipt_revert_notice,
}


def register_all(registry: EvaluatorRegistry) -> None:
    """Register every stock-flow evaluator explicitly, with the applicability parameters."""
    for key, evaluator in EVALUATORS.items():
        registry.register(key, generic.applicable(evaluator), description=(evaluator.__doc__ or "").strip())

