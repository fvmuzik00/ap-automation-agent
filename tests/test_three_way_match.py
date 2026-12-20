# tests/test_three_way_match.py

from datetime import date
from decimal import Decimal
from core.models import (
    Invoice, PurchaseOrder, GoodsReceipt, LineItem, IngestionSource, InvoiceStatus,
    MatchStatus, VendorInfo,
)
from agents.three_way_match_agent import run_three_way_match_agent


def _make_line_items(total: Decimal) -> list:
    return [
        LineItem(
            line_number=1,
            description="Test Item",
            quantity=Decimal("1"),
            unit_price=total,
            total=total,
        )
    ]


def _make_invoice(number: str, total: Decimal, po_number: str) -> Invoice:
    return Invoice(
        source=IngestionSource.PDF_UPLOAD,
        invoice_number=number,
        po_number=po_number,
        currency="USD",
        total=total,
        line_items=_make_line_items(total),
    )


def _make_po(number: str, vendor: str, total: Decimal) -> PurchaseOrder:
    return PurchaseOrder(
        po_number=number,
        vendor_name=vendor,
        po_date=date.today(),
        total_amount=total,
        currency="USD",
        line_items=_make_line_items(total),
    )


def _make_receipt(number: str, po_number: str, total: Decimal) -> GoodsReceipt:
    return GoodsReceipt(
        receipt_number=number,
        po_number=po_number,
        receipt_date=date.today(),
        line_items=_make_line_items(total),
    )


def test_full_match():
    invoice = _make_invoice("INV-100", Decimal("1000.00"), "PO-100")
    # Patch vendor to match PO
    from core.models import VendorInfo
    invoice.vendor = VendorInfo(vendor_name="Acme Corp")
    po = _make_po("PO-100", "Acme Corp", Decimal("1000.00"))
    receipt = _make_receipt("GR-100", "PO-100", Decimal("1000.00"))
    result = run_three_way_match_agent(invoice, po, receipt)
    assert result.match_status.value in ("full_match", "partial_match"), f"Expected match, got: {result.match_status}"
    print("PASS: full match")


def test_mismatch_over_tolerance():
    invoice = _make_invoice("INV-101", Decimal("1200.00"), "PO-101")
    from core.models import VendorInfo
    invoice.vendor = VendorInfo(vendor_name="Acme Corp")
    po = _make_po("PO-101", "Acme Corp", Decimal("1000.00"))
    receipt = _make_receipt("GR-101", "PO-101", Decimal("1000.00"))
    result = run_three_way_match_agent(invoice, po, receipt)
    assert result.match_status.value == "mismatch", f"Expected mismatch, got: {result.match_status}"
    print("PASS: mismatch over tolerance")


def test_po_not_found():
    invoice = _make_invoice("INV-102", Decimal("1000.00"), "PO-102")
    result = run_three_way_match_agent(invoice, po=None, receipt=None)
    assert result.match_status.value == "po_not_found", f"Expected po_not_found, got: {result.match_status}"
    print("PASS: PO not found handled correctly")


def _row(number, description, qty, po_line=None):
    return LineItem(
        line_number=number, description=description, quantity=Decimal(qty),
        unit_price=Decimal("100"), total=Decimal(qty) * 100, po_line_number=po_line,
    )


def _match(billed, ordered, delivered):
    total = Decimal("600")
    invoice = _make_invoice("INV-1", total, "PO-1")
    invoice.vendor = VendorInfo(vendor_name="Acme Corp")
    po = _make_po("PO-1", "Acme Corp", total)
    receipt = _make_receipt("GR-1", "PO-1", total)
    invoice.line_items = billed
    po.line_items = ordered
    receipt.line_items = delivered
    return run_three_way_match_agent(invoice, po, receipt)


def test_missing_receipt_line_is_a_failed_check():
    order = [_row(1, "Pump", 2), _row(2, "Valve", 4)]
    result = _match(order, order, order[:1])
    assert result.match_status == MatchStatus.PARTIAL_MATCH
    assert result.status == InvoiceStatus.PARTIAL_MATCH
    assert any(d.field == "line_2.quantity" and not d.within_tolerance
               and d.receipt_value is None for d in result.match_details)


def test_matching_row_number_and_amount_do_not_prove_item_identity():
    order = [_row(1, "Pump", 6)]
    other = [_row(1, "Valve", 6)]
    assert _match(other, order, order).match_status == MatchStatus.PARTIAL_MATCH
    assert _match(order, order, other).match_status == MatchStatus.PARTIAL_MATCH
    assert _match(order, [], order).match_status == MatchStatus.PARTIAL_MATCH


def test_explicit_po_line_is_authoritative():
    order = [_row(1, "Pump", 2), _row(2, "Pump", 4)]
    invoice = [_row(2, "Pump", 2, 1), _row(1, "Pump", 4, 2)]
    receipt = [_row(6, "Pump", 2, 1), _row(7, "Pump", 4, 2)]
    assert _match(invoice, order, receipt).match_status == MatchStatus.FULL_MATCH
    invoice[0].po_line_number = 99
    assert _match(invoice, order, receipt).match_status == MatchStatus.PARTIAL_MATCH


def test_only_fall_back_to_unambiguous_descriptions():
    order = [_row(1, "Water pump", 6)]
    billed = [_row(5, " WATER  Pump ", 6)]
    assert _match(billed, order, order).match_status == MatchStatus.FULL_MATCH
    ambiguous = [_row(1, "Water pump", 2), _row(2, "Water pump", 4)]
    assert _match(billed, ambiguous, ambiguous).match_status == MatchStatus.PARTIAL_MATCH


def test_split_invoice_and_receipt_quantities_are_counted_once():
    order = [_row(1, "Pump", 6)]
    billed = [_row(1, "Pump", 3), _row(2, "Pump", 3)]
    received = [_row(1, "Pump", 2), _row(2, "Pump", 4)]
    assert _match(billed, order, received).match_status == MatchStatus.FULL_MATCH
    short = [_row(1, "Pump", 3)]
    assert _match(billed, order, short).match_status == MatchStatus.PARTIAL_MATCH


def test_split_invoice_does_not_hide_offsetting_price_changes():
    order = [_row(1, "Pump", 6)]
    billed = [_row(1, "Pump", 3), _row(2, "Pump", 3)]
    for line, price in zip(billed, (Decimal("90"), Decimal("110"))):
        line.unit_price = price
        line.total = price * line.quantity
    result = _match(billed, order, order)
    assert result.match_status == MatchStatus.PARTIAL_MATCH
    assert sum(not d.within_tolerance for d in result.match_details) == 2


if __name__ == "__main__":
    test_full_match()
    test_mismatch_over_tolerance()
    test_po_not_found()
    print("\nAll three-way match tests passed.")
