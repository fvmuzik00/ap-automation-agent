# agents/three_way_match_agent.py

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Optional

from core.config import get_settings
from core.logger import get_logger
from core.models import (
    GoodsReceipt,
    Invoice,
    InvoiceStatus,
    LineItem,
    MatchDetail,
    MatchStatus,
    PurchaseOrder,
)

logger = get_logger(__name__)
settings = get_settings()


# ─── Tolerance Helpers ────────────────────────────────────────────────────────

def _within_tolerance(
    invoice_val: Decimal,
    reference_val: Decimal,
    tolerance_pct: Decimal,
) -> tuple[bool, Decimal]:
    """
    Check if invoice_val is within tolerance_pct of reference_val.
    Returns (within_tolerance, variance_percent).
    """
    if reference_val == Decimal("0"):
        within = invoice_val == Decimal("0")
        return within, Decimal("0")

    variance_pct = abs(invoice_val - reference_val) / reference_val * Decimal("100")
    return variance_pct <= tolerance_pct, variance_pct


# ─── Header-Level Match ───────────────────────────────────────────────────────

def _match_header(
    invoice: Invoice,
    po: PurchaseOrder,
    receipt: GoodsReceipt,
    tolerance_pct: Decimal,
) -> list[MatchDetail]:
    """
    Compare invoice header fields against PO and receipt.
    Checks: vendor name, total amount, currency, PO number.
    """
    details: list[MatchDetail] = []

    # Vendor name match (case-insensitive)
    inv_vendor = (invoice.vendor.vendor_name if invoice.vendor else "").lower().strip()
    po_vendor = po.vendor_name.lower().strip()
    vendor_match = inv_vendor == po_vendor

    details.append(
        MatchDetail(
            field="vendor_name",
            invoice_value=invoice.vendor.vendor_name if invoice.vendor else "",
            po_value=po.vendor_name,
            within_tolerance=vendor_match,
            variance_percent=None,
        )
    )

    # Total amount match (invoice vs PO)
    if invoice.total is not None and po.total_amount is not None:
        within, variance = _within_tolerance(
            invoice.total, po.total_amount, tolerance_pct
        )
        details.append(
            MatchDetail(
                field="total_amount",
                invoice_value=str(invoice.total),
                po_value=str(po.total_amount),
                within_tolerance=within,
                variance_percent=variance,
            )
        )

    # Currency match
    currency_match = invoice.currency.upper() == po.currency.upper()
    details.append(
        MatchDetail(
            field="currency",
            invoice_value=invoice.currency,
            po_value=po.currency,
            within_tolerance=currency_match,
        )
    )

    # PO number match
    inv_po = (invoice.po_number or "").strip()
    po_number = po.po_number.strip()
    po_match = inv_po == po_number

    details.append(
        MatchDetail(
            field="po_number",
            invoice_value=inv_po,
            po_value=po_number,
            within_tolerance=po_match,
        )
    )

    return details


# ─── Line-Level Match ─────────────────────────────────────────────────────────

def _description(line: LineItem) -> str:
    return " ".join(line.description.casefold().split())


def _match_line_items(
    invoice: Invoice,
    po: PurchaseOrder,
    receipt: GoodsReceipt,
    tolerance_pct: Decimal,
) -> list[MatchDetail]:
    """Resolve each row to a PO line before comparing quantities and prices."""
    details: list[MatchDetail] = []
    if not invoice.line_items:
        logger.info("No line items to match", invoice_id=str(invoice.id))
        return details

    by_number: dict[int, list[LineItem]] = defaultdict(list)
    by_description: dict[str, list[LineItem]] = defaultdict(list)
    for line in po.line_items:
        by_number[line.line_number].append(line)
        by_description[_description(line)].append(line)

    def resolve(line: LineItem) -> Optional[LineItem]:
        # Document-local row numbers can differ. An explicit PO reference
        # must agree with the item and must never fall back to another line.
        description = _description(line)
        if not description:
            return None
        ref = line.po_line_number
        candidates = by_number.get(ref if ref is not None else line.line_number, [])
        if len(candidates) == 1 and _description(candidates[0]) == description:
            return candidates[0]
        if ref is None and len(by_description[description]) == 1:
            candidate = by_description[description][0]
            if len(by_number[candidate.line_number]) == 1:
                return candidate
        return None

    received: dict[int, Decimal] = defaultdict(Decimal)
    for line in receipt.line_items:
        order_line = resolve(line)
        if order_line is not None:
            received[order_line.line_number] += line.quantity

    billed: dict[int, list[LineItem]] = defaultdict(list)
    for line in invoice.line_items:
        order_line = resolve(line)
        if order_line is None:
            details.append(MatchDetail(
                field=f"line_{line.line_number}.po_line",
                invoice_value=line.description,
                within_tolerance=False,
            ))
            continue

        billed[order_line.line_number].append(line)
        within, variance = _within_tolerance(
            line.unit_price, order_line.unit_price, tolerance_pct
        )
        details.append(MatchDetail(
            field=f"line_{line.line_number}.unit_price",
            invoice_value=str(line.unit_price),
            po_value=str(order_line.unit_price),
            within_tolerance=within,
            variance_percent=variance,
        ))

    # Share the received quantity and PO total across all rows for this line.
    for number, lines in billed.items():
        order_line = by_number[number][0]
        quantity = sum((line.quantity for line in lines), Decimal("0"))
        total = sum((line.total for line in lines), Decimal("0"))
        receipt_qty = received.get(number)
        if receipt_qty is None:
            within, variance = False, None
        else:
            within, variance = _within_tolerance(quantity, receipt_qty, tolerance_pct)
        details.append(MatchDetail(
            field=f"line_{number}.quantity",
            invoice_value=str(quantity),
            po_value=str(order_line.quantity),
            receipt_value=str(receipt_qty) if receipt_qty is not None else None,
            within_tolerance=within,
            variance_percent=variance,
        ))

        within, variance = _within_tolerance(total, order_line.total, tolerance_pct)
        details.append(MatchDetail(
            field=f"line_{number}.total",
            invoice_value=str(total),
            po_value=str(order_line.total),
            within_tolerance=within,
            variance_percent=variance,
        ))

    return details


# ─── Match Status Resolver ────────────────────────────────────────────────────

def _resolve_match_status(details: list[MatchDetail]) -> MatchStatus:
    """
    Determine overall match status from all match detail results.

    Rules:
    - All within tolerance: FULL_MATCH
    - Any critical field (vendor, total, currency) fails: MISMATCH
    - Only line-level variances: PARTIAL_MATCH
    """
    if not details:
        return MatchStatus.PARTIAL_MATCH

    critical_fields = {"vendor_name", "total_amount", "currency", "po_number"}
    failed_fields = {d.field for d in details if not d.within_tolerance}

    if not failed_fields:
        return MatchStatus.FULL_MATCH

    if failed_fields & critical_fields:
        return MatchStatus.MISMATCH

    return MatchStatus.PARTIAL_MATCH


# ─── Main Agent ───────────────────────────────────────────────────────────────

def run_three_way_match_agent(
    invoice: Invoice,
    po: Optional[PurchaseOrder] = None,
    receipt: Optional[GoodsReceipt] = None,
    tolerance_pct: Optional[float] = None,
) -> Invoice:
    """
    Main entry point for the Three-Way Match Agent.

    Compares the invoice against a Purchase Order and Goods Receipt.
    Sets invoice.match_status and invoice.match_details.
    Routes to MATCHED or MISMATCH status for downstream agents.

    Args:
        invoice: Validated Invoice model.
        po: Matching PurchaseOrder. If None, routes to PO_NOT_FOUND.
        receipt: Matching GoodsReceipt. If None, routes to RECEIPT_NOT_FOUND.
        tolerance_pct: Override for match tolerance percentage.
                       Defaults to settings.match_tolerance_percent.

    Returns:
        Invoice with updated match_status and match_details.
    """
    tol = Decimal(str(tolerance_pct or settings.match_tolerance_percent))

    logger.info(
        "Three-way match started",
        invoice_id=str(invoice.id),
        invoice_number=invoice.invoice_number,
        tolerance_pct=str(tol),
    )

    invoice.status = InvoiceStatus.MATCHING

    # Guard: PO not found
    if po is None:
        invoice.match_status = MatchStatus.PO_NOT_FOUND
        invoice.status = InvoiceStatus.EXCEPTION
        logger.warning(
            "PO not found for invoice",
            invoice_id=str(invoice.id),
            po_number=invoice.po_number,
        )
        return invoice

    # Guard: Receipt not found
    if receipt is None:
        invoice.match_status = MatchStatus.RECEIPT_NOT_FOUND
        invoice.status = InvoiceStatus.EXCEPTION
        logger.warning(
            "Goods receipt not found for invoice",
            invoice_id=str(invoice.id),
            po_number=invoice.po_number,
        )
        return invoice

    # Run header and line-level matching
    header_details = _match_header(invoice, po, receipt, tol)
    line_details = _match_line_items(invoice, po, receipt, tol)
    all_details = header_details + line_details

    invoice.match_details = all_details
    invoice.match_status = _resolve_match_status(all_details)

    # Set invoice status based on match result
    if invoice.match_status == MatchStatus.FULL_MATCH:
        invoice.status = InvoiceStatus.MATCHED
        logger.info(
            "Three-way match passed",
            invoice_id=str(invoice.id),
            match_status=invoice.match_status,
        )
    elif invoice.match_status == MatchStatus.PARTIAL_MATCH:
        invoice.status = InvoiceStatus.PARTIAL_MATCH
        logger.warning(
            "Partial match — line variances detected",
            invoice_id=str(invoice.id),
            failed_fields=[d.field for d in all_details if not d.within_tolerance],
        )
    else:
        invoice.status = InvoiceStatus.MISMATCH
        logger.warning(
            "Three-way match failed",
            invoice_id=str(invoice.id),
            match_status=invoice.match_status,
            failed_fields=[d.field for d in all_details if not d.within_tolerance],
        )

    return invoice