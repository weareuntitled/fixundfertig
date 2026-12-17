# =========================
# APP/API/INVOICES.PY
# =========================
"""
Invoice API: /api/invoices[/...]

Endpoints (Stand 2026-06-12):
- GET  /api/invoices                — Liste
- GET  /api/invoices/suggestions    — Line-Item-Vorschläge (unique description + unit_price)
- POST /api/invoices/bulk-status    — Bulk-Status-Transition (atomar)
- GET  /api/invoices/{id}           — Detail
- PUT  /api/invoices/{id}/status    — Status-Transition
- POST /api/invoices/{id}/duplicate — Duplicate (DRAFT, gleiche Items + Kunde)
- POST /api/invoices/{id}/payment-link — Stripe-Zahlungslink erzeugen
- POST /api/invoices/{id}/check-payment — Stripe-Zahlungsstatus prüfen
- POST /api/invoices/preview-pdf    — PDF-Bytes (Live-Preview, kein State)

Später (M5): POST /api/invoices (create + finalize), POST /api/invoices/{id}/correction.
"""

from __future__ import annotations

import logging
import os
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session, selectinload
from sqlalchemy.orm.exc import UnmappedInstanceError
from sqlmodel import Session, select

from data import Company, Customer, Document, Invoice, InvoiceItem as InvoiceItemModel
from data import DocumentType, InvoiceAttachment, InvoiceRevision, InvoiceStatus
from actions import delete_invoice
from dependencies import db_session, get_current_company, require_session_auth
from ownership import ensure_customer_access, ensure_invoice_access, require_own_invoice
from invoice_numbering import build_invoice_filename
from logic import document_vat_rate, finalize_invoice_logic, recompute_total_brutto
from logic.invoice import MixedVatRatesError, company_payment_term_days, invoice_net_total
from logic.belegsummen import Belegsummen
from logic.document_status import (
    accepted_quote_status_reason,
    creation_status_reason,
    is_accepted_quote,
    is_rejected_quote,
    status_not_allowed_reason,
)
from logic.belegsummen import Belegsummen
from logic.belegsummen_zugang import belegsummen_for_invoice
from logic.quote_billing import BillingConflict, lock_quote_for_billing, quote_billing, quote_settlement
from logic.quote_conversion import (
    create_down_payment_invoice,
    create_final_invoice,
    create_invoice_from_quote,
)
from logic.quote_decision import (
    decision_reset_reason,
    extended_valid_until,
    mark_sent_reason,
    quote_has_invoices,
    validity_extension_reason,
)
from renderer import render_invoice_to_pdf_bytes
from schemas.invoice import (
    BulkStatusUpdate,
    DownPaymentRequest,
    InvoiceAttachmentCreate,
    InvoiceAttachmentRead,
    DeductionRead,
    InvoiceDraft,
    InvoiceItem,
    InvoiceRead,
    LinkedInvoiceRead,
    QuoteBillingRead,
    QuoteSettlementRead,
    InvoiceSendRequest,
    InvoiceStatusUpdate,
    InvoiceUpdate,
    PaymentInstallmentRead,
    TotalsRead,
)
from services.documents import build_download_filename, read_document_bytes
from services.email import send_email
from services.payment_plan import dump_payment_plan, installments_with_amounts, parse_payment_plan
from services.invoice_email import build_invoice_email
from services.invoice_pdf_layout import format_amount, payment_term_days
from services.invoice_pdf_stamp import pdf_amount, pdf_matches_invoice
from services.payment import check_payment, create_payment_link

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/invoices", tags=["invoices"], dependencies=[Depends(require_own_invoice)])


def _company_of_document(session: Session, invoice: Invoice, selected: Company) -> Company:
    """Die Firma, die den Beleg ausstellt; nur Altbelege ohne Firma nutzen die ausgewählte."""
    company = session.get(Company, int(invoice.company_id)) if invoice.company_id else None
    return company or selected


@router.post("/{invoice_id}/duplicate", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def duplicate_invoice(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Duplicate an existing document as a new DRAFT with the same customer and items.

    A quote stays a quote: it gets its own quote number, validity and payment plan.
    """
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    company = _company_of_document(session, invoice, company)

    is_quote = getattr(invoice, "document_type", None) == DocumentType.QUOTE
    items = [
        {
            "description": it.description,
            "quantity": float(it.quantity),
            "unit_price": float(it.unit_price),
        }
        for it in (getattr(invoice, "items", None) or [])
    ]

    ust_enabled = True
    quote_options: dict = {}
    if is_quote:
        vat_percent = document_vat_rate(invoice)
        items = [item | {"tax_rate": vat_percent} for item in items]
        ust_enabled = vat_percent > 0
        quote_options = {
            "document_type": DocumentType.QUOTE,
            "valid_until": getattr(invoice, "valid_until", "") or "",
            "payment_plan": parse_payment_plan(getattr(invoice, "payment_plan", None)),
        }
    else:
        # Die Kopie behält das Zahlungsziel; Altbestand ohne Wert bekommt den Firmenstandard.
        quote_options = {"payment_term_days": getattr(invoice, "payment_term_days", None)}

    try:
        inv_id = finalize_invoice_logic(
            session=session,
            comp_id=int(company.id),
            cust_id=int(invoice.customer_id),
            title=invoice.title or ("Angebot" if is_quote else "Rechnung"),
            subject=invoice.subject or "",
            date_str="",
            delivery_str="",
            recipient_data={
                "recipient_name": invoice.recipient_name or "",
                "recipient_street": invoice.recipient_street or "",
                "recipient_postal_code": invoice.recipient_postal_code or "",
                "recipient_city": invoice.recipient_city or "",
            },
            items=items,
            ust_enabled=ust_enabled,
            status=InvoiceStatus.DRAFT,
            **quote_options,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    session.commit()

    new_invoice = session.get(Invoice, inv_id)
    if not new_invoice:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Invoice not found after duplicate")
    return _to_read_model(new_invoice)


@router.post("/{invoice_id}/convert", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def convert_quote_to_invoice(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Angebot in Rechnung umwandeln: neuer Rechnungsentwurf mit den Positionen des Angebots."""
    quote = _get_invoice_for_company(session, invoice_id, company)
    try:
        invoice = create_invoice_from_quote(session, quote)
    except BillingConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _to_read_model(invoice)


@router.post("/{invoice_id}/down-payment", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def create_quote_down_payment(
    invoice_id: int,
    payload: DownPaymentRequest,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Abschlagsrechnung aus einer Rate des Zahlungsplans eines Angebots."""
    quote = _get_invoice_for_company(session, invoice_id, company)
    try:
        invoice = create_down_payment_invoice(session, quote, payload.installment_index)
    except BillingConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _to_read_model(invoice)


@router.post("/{invoice_id}/final-invoice", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def create_quote_final_invoice(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Schlussrechnung zum Angebot: Positionen übernehmen, gestellte Abschläge abziehen (#491)."""
    quote = _get_invoice_for_company(session, invoice_id, company)
    try:
        invoice = create_final_invoice(session, quote)
    except BillingConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _to_read_model(invoice)


@router.post("/{invoice_id}/mark-sent", response_model=InvoiceRead)
def mark_quote_as_sent(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Angebot ohne Mailserver auf „Gesendet“ setzen (#497).

    Wer das PDF selbst verschickt, markiert das Angebot so als gesendet. Aus einer
    Entscheidung („Angenommen“, „Abgelehnt“) geht das nur zurück, solange das Angebot
    keine Rechnung hat; mit Rechnung bleibt die Entscheidung endgültig (409).
    """
    quote = _get_invoice_for_company(session, invoice_id, company)
    if getattr(quote, "document_type", None) != DocumentType.QUOTE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nur Angebote können als gesendet markiert werden",
        )
    reason = mark_sent_reason(quote, quote_has_invoices(session, quote))
    if reason:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)
    quote.status = InvoiceStatus.SENT
    quote.revision_nr = int(quote.revision_nr or 0) + 1
    session.add(quote)
    session.commit()
    session.refresh(quote)
    return _to_read_model(quote)


@router.post("/{invoice_id}/extend-validity", response_model=InvoiceRead)
def extend_quote_validity(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """„Gültigkeit verlängern“: „gültig bis“ = heute + 30 Tage (#497)."""
    quote = _get_invoice_for_company(session, invoice_id, company)
    if getattr(quote, "document_type", None) != DocumentType.QUOTE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nur Angebote haben eine Gültigkeit",
        )
    reason = validity_extension_reason(quote)
    if reason:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)
    quote.valid_until = extended_valid_until()
    quote.revision_nr = int(quote.revision_nr or 0) + 1
    session.add(quote)
    session.commit()
    session.refresh(quote)
    _rerender_document_pdf(session, quote)
    return _to_read_model(quote)


def _attachment_to_read(attachment: InvoiceAttachment) -> InvoiceAttachmentRead:
    document = attachment.document
    return InvoiceAttachmentRead(
        id=int(attachment.id),
        document_id=int(attachment.document_id),
        title=(document.title or "").strip(),
        filename=(document.original_filename or document.filename or "").strip(),
        mime=(document.mime or document.mime_type or "").strip(),
        size=int(document.size_bytes or document.size or 0),
        created_at=attachment.created_at.isoformat(),
    )


def _document_type_value(invoice: Invoice) -> str:
    doc_type = getattr(invoice, "document_type", None) or DocumentType.INVOICE
    return doc_type.value if hasattr(doc_type, "value") else str(doc_type)


def _document_summen(session: Session | None, invoice) -> Belegsummen:
    """Belegsummen eines gespeicherten Belegs; beschädigte Abzüge einer Schlussrechnung → 409."""
    try:
        return belegsummen_for_invoice(invoice, session)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _render_document_pdf(session: Session | None, invoice, company=None, customer=None) -> bytes:
    """PDF eines Dokuments mit seinen Belegsummen (Schlussrechnung: Abzüge und Rest)."""
    comp = company or getattr(invoice, "company", None)
    cust = customer or getattr(invoice, "customer", None)
    if session is not None:
        if comp is None and getattr(invoice, "company_id", None):
            comp = session.get(Company, int(invoice.company_id))
        if cust is None and getattr(invoice, "customer_id", None):
            cust = session.get(Customer, int(invoice.customer_id))
    return render_invoice_to_pdf_bytes(
        invoice=invoice,
        company=comp,
        customer=cust,
        summen=_document_summen(session, invoice),
    )


def _ensure_status_allowed(session: Session, invoice: Invoice, new_status: str) -> None:
    """Prüft, ob der Statuswechsel erlaubt ist; wirft 409 (Konflikt) oder 400 (ungültig)."""
    _ensure_down_payment_can_be_issued(session, invoice, new_status)
    # Das Zurücksetzen einer Entscheidung auf „Gesendet“ kommt vor der Endgültigkeit:
    # es ist der dokumentierte Rückweg, solange das Angebot keine Rechnung hat.
    reset = decision_reset_reason(invoice, new_status, quote_has_invoices(session, invoice))
    if reset:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reset)
    finality = accepted_quote_status_reason(invoice, new_status)
    if finality:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=finality)
    reason = status_not_allowed_reason(invoice, new_status)
    if reason:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)


def _ensure_down_payment_can_be_issued(session: Session, invoice: Invoice, new_status: str) -> None:
    if (getattr(invoice, "down_payment_index", None) is None or not getattr(invoice, "quote_id", None)
            or invoice.status not in (InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)
            or new_status in (InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)):
        return
    quote = session.get(Invoice, invoice.quote_id)
    if quote is None:
        return
    lock_quote_for_billing(session, quote)
    final = session.exec(select(Invoice).where(
        Invoice.quote_id == invoice.quote_id,
        Invoice.is_final_invoice == True,  # noqa: E712
        Invoice.status != InvoiceStatus.CANCELLED,
    )).first()
    if final:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Die Schlussrechnung {final.nr} rechnet den Rest bereits ab.")


_ADDRESS_CORRECTION_FIELDS = frozenset(
    {"recipient_name", "recipient_street", "recipient_postal_code", "recipient_city", "reason"}
)


def _ensure_quote_editable(invoice: Invoice) -> None:
    """Angenommene und abgelehnte Angebote sind nur noch lesbar."""
    if is_accepted_quote(invoice):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ein angenommenes Angebot lässt sich nicht mehr ändern",
        )
    if is_rejected_quote(invoice):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ein abgelehntes Angebot lässt sich nicht mehr ändern",
        )


def _billing_read(invoice: Invoice) -> QuoteBillingRead | None:
    """Erlaubte Abrechnungsaktionen eines Angebots (#495); None für Rechnungen."""
    if getattr(invoice, "document_type", None) != DocumentType.QUOTE:
        return None
    session = object_session(invoice)
    if session is None:
        return None
    return QuoteBillingRead(**quote_billing(session, invoice).as_dict())


def _settlement_read(invoice: Invoice) -> QuoteSettlementRead | None:
    """Abrechnungsstand eines Angebots (#499); None für Rechnungen."""
    if getattr(invoice, "document_type", None) != DocumentType.QUOTE:
        return None
    session = object_session(invoice)
    if session is None:
        return None
    return QuoteSettlementRead(**quote_settlement(session, invoice).as_dict())


def _summen(invoice: Invoice) -> Belegsummen | None:
    """Belegsummen des Belegs; None bei beschädigten Schlussrechnungs-Abzügen."""
    try:
        session = object_session(invoice)
    except UnmappedInstanceError:  # entkoppelte Testdoubles tragen keine Sitzung
        session = None
    try:
        return belegsummen_for_invoice(invoice, session)
    except ValueError:
        return None


def _totals_read(summen: Belegsummen | None) -> TotalsRead | None:
    """Belegsummen für die API-Antwort (#507)."""
    if summen is None:
        return None
    return TotalsRead(
        net=float(summen.net), vat_rate=float(summen.vat_rate), tax=float(summen.tax),
        gross=float(summen.gross),
        deductions=[
            DeductionRead(id=d.id, nr=d.nr, date=d.date, net=float(d.net), tax=float(d.tax), gross=float(d.gross))
            for d in summen.deductions
        ],
        rest_net=float(summen.rest_net), rest_tax=float(summen.rest_tax), payable=float(summen.payable),
    )


def _to_read_model(invoice: Invoice) -> InvoiceRead:
    """Convert SQLModel Invoice + Items to InvoiceRead (Pydantic)."""
    items: list[InvoiceItem] = []
    for it in (getattr(invoice, "items", None) or []):
        items.append(InvoiceItem(
            id=int(it.id) if it.id else None,
            description=it.description,
            quantity=float(it.quantity),
            unit_price=float(it.unit_price),
        ))
    attachments = [_attachment_to_read(attachment) for attachment in invoice.attachments]
    quote = getattr(invoice, "quote", None)
    summen = _summen(invoice)
    # Die Raten rechnen aus demselben Brutto, das der Beleg ausweist (#512).
    plan_gross = float(summen.gross) if summen is not None else float(invoice.total_brutto or 0.0)
    return InvoiceRead(
        id=int(invoice.id),
        customer_id=int(invoice.customer_id),
        document_type=_document_type_value(invoice),
        nr=invoice.nr,
        title=invoice.title or "Rechnung",
        subject=invoice.subject or "",
        intro_text=getattr(invoice, "intro_text", "") if isinstance(getattr(invoice, "intro_text", ""), str) else "",
        date=invoice.date or "",
        delivery_date=invoice.delivery_date or "",
        valid_until=getattr(invoice, "valid_until", "") or "",
        payment_term_days=(
            None if getattr(invoice, "document_type", None) == DocumentType.QUOTE else payment_term_days(invoice)
        ),
        recipient_name=invoice.recipient_name or "",
        recipient_street=invoice.recipient_street or "",
        recipient_postal_code=invoice.recipient_postal_code or "",
        recipient_city=invoice.recipient_city or "",
        legacy=bool(invoice.legacy) if hasattr(invoice, 'legacy') else False,
        total_brutto=float(invoice.total_brutto or 0.0),
        total_net=invoice_net_total(invoice),
        vat_rate=document_vat_rate(invoice),
        totals=_totals_read(summen),
        status=invoice.status.value if hasattr(invoice.status, "value") else str(invoice.status),
        revision_nr=int(invoice.revision_nr or 0),
        updated_at=invoice.updated_at or "",
        related_invoice_id=int(invoice.related_invoice_id) if invoice.related_invoice_id else None,
        quote_id=int(quote.id) if quote else None,
        quote_nr=quote.nr if quote else None,
        down_payment_index=(
            int(invoice.down_payment_index)
            if getattr(invoice, "down_payment_index", None) is not None
            else None
        ),
        is_final_invoice=bool(getattr(invoice, "is_final_invoice", False)),
        linked_invoices=[
            LinkedInvoiceRead(
                id=int(linked.id),
                nr=linked.nr,
                status=linked.status.value if hasattr(linked.status, "value") else str(linked.status),
                total_brutto=float(linked.total_brutto or 0.0),
                installment_index=(
                    int(linked.down_payment_index)
                    if getattr(linked, "down_payment_index", None) is not None
                    else None
                ),
                is_down_payment=getattr(linked, "down_payment_index", None) is not None,
                is_final_invoice=bool(getattr(linked, "is_final_invoice", False)),
            )
            for linked in (getattr(invoice, "quote_invoices", None) or [])
        ],
        payment_link_url=invoice.payment_link_url or "",
        payment_provider=invoice.payment_provider or "",
        items=items,
        attachments=attachments,
        payment_plan=[
            PaymentInstallmentRead(**rate)
            for rate in installments_with_amounts(
                getattr(invoice, "payment_plan", None), plan_gross
            )
        ],
        billing=_billing_read(invoice),
        settlement=_settlement_read(invoice),
    )


@router.get("/suggestions")
def get_line_item_suggestions(
    customer_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Return distinct line item descriptions + unit prices from past invoices for a customer."""
    stmt = (
        select(InvoiceItemModel.description, InvoiceItemModel.unit_price)
        .join(Invoice, InvoiceItemModel.invoice_id == Invoice.id)
        .where(
            Invoice.customer_id == customer_id,
            Invoice.document_type == DocumentType.INVOICE,
        )
        .distinct()
        .limit(50)
    )
    rows = session.exec(stmt).all()
    seen = set()
    result = []
    for desc, price in rows:
        key = (desc.strip().lower() if desc else "", float(price) if price else 0.0)
        if key not in seen:
            seen.add(key)
            result.append({"description": desc, "unit_price": float(price) if price else 0.0})
    return result


@router.post("/bulk-status", response_model=list[InvoiceRead])
def bulk_status_update(
    payload: BulkStatusUpdate,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Transition multiple invoices to a new status atomically."""
    updated = []
    for inv_id in payload.invoice_ids:
        invoice = session.get(Invoice, inv_id)
        if not invoice:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Invoice {inv_id} not found",
            )
        ensure_invoice_access(session, invoice, _user_id)
        _ensure_status_allowed(session, invoice, payload.status)
        invoice.status = payload.status
        invoice.revision_nr = int(invoice.revision_nr or 0) + 1
        session.add(invoice)
    session.commit()
    for inv_id in payload.invoice_ids:
        invoice = session.get(Invoice, inv_id)
        updated.append(_to_read_model(invoice))
    return updated


@router.post("/{invoice_id}/payment-link")
def generate_invoice_payment_link(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Generate a Stripe Checkout Session URL for an invoice."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    _ensure_down_payment_can_be_issued(session, invoice, InvoiceStatus.SENT)
    url = create_payment_link(invoice_id=invoice_id, company=company, session=session)
    return {"payment_link_url": url}


@router.post("/{invoice_id}/check-payment")
def check_invoice_payment(
    invoice_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Check Stripe for a completed payment on this invoice. Returns paid status."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    paid = check_payment(invoice_id=invoice_id, company=company, session=session)
    return {"paid": paid}


@router.get("", response_model=list[InvoiceRead])
def list_invoices(
    document_type: DocumentType = DocumentType.INVOICE,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
    company: Company = Depends(get_current_company),
):
    """List documents of one type (default invoices) for current company, newest first."""
    statement = (
        select(Invoice)
        .where(Invoice.company_id == int(company.id), Invoice.document_type == document_type)
        .options(selectinload(Invoice.attachments).selectinload(InvoiceAttachment.document))
        .order_by(Invoice.nr.desc())
    )
    invoices = session.exec(statement).all()
    return [_to_read_model(inv) for inv in invoices]


@router.get("/{invoice_id}", response_model=InvoiceRead)
def get_invoice(
    invoice_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Get one invoice by id."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return _to_read_model(invoice)


@router.put("/{invoice_id}/status", response_model=InvoiceRead)
def update_invoice_status(
    invoice_id: int,
    payload: InvoiceStatusUpdate,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Transition invoice status. Bumps revision_nr."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    _ensure_status_allowed(session, invoice, payload.status)
    invoice.status = payload.status
    invoice.revision_nr = int(invoice.revision_nr or 0) + 1
    invoice.updated_at = invoice.updated_at  # server-computed in real impl
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    return _to_read_model(invoice)


@router.put("/{invoice_id}", response_model=InvoiceRead)
def update_invoice(
    invoice_id: int,
    payload: InvoiceUpdate,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Update invoice header fields. Creates revision record, re-renders PDF."""
    from datetime import datetime

    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    # Die Empfängeradresse bleibt auch bei einem angenommenen Angebot korrigierbar.
    if payload.model_fields_set - _ADDRESS_CORRECTION_FIELDS:
        _ensure_quote_editable(invoice)
    _document_summen(session, invoice)

    if invoice.document_type == DocumentType.QUOTE:
        from datetime import date
        quote_date = payload.date if payload.date is not None else invoice.date
        valid_until = payload.valid_until if payload.valid_until is not None else invoice.valid_until
        try:
            date.fromisoformat(quote_date)
            if valid_until:
                date.fromisoformat(valid_until)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Bitte ein gültiges Datum eingeben.")
        if not quote_date or (valid_until and valid_until < quote_date):
            raise HTTPException(status_code=422, detail="Angebotsdatum ist erforderlich; gültig bis darf nicht davor liegen.")

    if (payload.customer_id is not None or payload.vat_rate is not None) and invoice.document_type != DocumentType.QUOTE:
        raise HTTPException(status_code=422, detail="Kunde und Umsatzsteuer können nur bei Angeboten geändert werden.")

    if payload.payment_term_days is not None:
        if invoice.document_type == DocumentType.QUOTE:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Angebote haben kein Zahlungsziel")
        # Gestellte Rechnungen behalten ihr Fälligkeitsdatum.
        if payload.payment_term_days != invoice.payment_term_days and invoice.status != InvoiceStatus.DRAFT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Das Zahlungsziel lässt sich nur im Entwurf ändern.",
            )

    new_customer = None
    if payload.customer_id is not None and payload.customer_id != invoice.customer_id:
        new_customer = session.get(Customer, payload.customer_id)
        if not new_customer or new_customer.company_id != invoice.company_id:
            raise HTTPException(status_code=422, detail="Kunde nicht gefunden.")

    company = session.get(Company, invoice.company_id)
    if payload.vat_rate and company and company.is_small_business:
        raise HTTPException(status_code=422, detail="Für Kleinunternehmer ist keine Umsatzsteuer vorgesehen.")

    changed = False
    if new_customer is not None:
        invoice.customer_id = new_customer.id
        invoice.recipient_name = (getattr(new_customer, "display_name", None) or new_customer.name or "").strip()
        invoice.recipient_street = (new_customer.recipient_street or new_customer.strasse or "").strip()
        invoice.recipient_postal_code = (new_customer.recipient_postal_code or new_customer.plz or "").strip()
        invoice.recipient_city = (new_customer.recipient_city or new_customer.ort or "").strip()
        changed = True
    if payload.vat_rate is not None and payload.vat_rate != invoice.vat_rate:
        invoice.vat_rate = payload.vat_rate
        recompute_total_brutto(invoice, payload.vat_rate, session)
        changed = True
    for field in ("title", "subject", "date", "delivery_date", "recipient_name",
                  "recipient_street", "recipient_postal_code", "recipient_city",
                  "valid_until"):
        val = getattr(payload, field, None)
        if val is not None and val != getattr(invoice, field, ""):
            setattr(invoice, field, val)
            changed = True
    if payload.payment_plan is not None:
        if invoice.document_type != DocumentType.QUOTE:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nur Angebote haben einen Zahlungsplan")
        plan_json = dump_payment_plan(payload.payment_plan)
        if plan_json != (invoice.payment_plan or "[]"):
            invoice.payment_plan = plan_json
            changed = True
    if payload.payment_term_days is not None and payload.payment_term_days != invoice.payment_term_days:
        invoice.payment_term_days = payload.payment_term_days
        changed = True
    if payload.intro_text is not None and payload.intro_text != (invoice.intro_text or ""):
        invoice.intro_text = payload.intro_text
        changed = True
    if payload.service_from is not None:
        f = payload.service_from
        t = payload.service_to or ""
        if t and t != f:
            invoice.delivery_date = f"{f} bis {t}"
        else:
            invoice.delivery_date = f or ""
        changed = True

    if changed:
        invoice.revision_nr = int(invoice.revision_nr or 0) + 1
        invoice.updated_at = datetime.now().isoformat()
        try:
            invoice.pdf_bytes = _render_document_pdf(session, invoice)
        except Exception as e:
            logger.exception("PDF re-render failed on invoice update")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"PDF-Neuerstellung fehlgeschlagen: {e}") from e

        session.add(InvoiceRevision(
            invoice_id=invoice_id,
            revision_nr=int(invoice.revision_nr),
            reason=payload.reason or "Bearbeitung",
            pdf_filename_previous=invoice.pdf_filename or "",
        ))
        session.add(invoice)
        session.commit()
        session.refresh(invoice)

    return _to_read_model(invoice)


@router.post("/{invoice_id}/regenerate-pdf")
def regenerate_invoice_pdf(
    invoice_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Replace the stored PDF from current invoice and company data, retaining its number."""
    from datetime import datetime

    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")

    pdf_bytes = _render_document_pdf(session, invoice)

    next_revision = int(invoice.revision_nr or 0) + 1
    invoice.pdf_bytes = pdf_bytes
    invoice.pdf_storage = "db"
    invoice.revision_nr = next_revision
    invoice.updated_at = datetime.now().isoformat()
    session.add(InvoiceRevision(
        invoice_id=invoice_id,
        revision_nr=next_revision,
        reason="PDF mit aktuellen Firmendaten neu erzeugt",
        pdf_filename_previous=invoice.pdf_filename or "",
    ))
    session.add(invoice)
    session.commit()
    return {"invoice_id": invoice_id, "invoice_number": invoice.nr, "revision_nr": next_revision}


@router.post("/preview-pdf", responses={200: {"content": {"application/pdf": {}}}})
def preview_pdf(
    payload: InvoiceDraft,
    _user_id: int = Depends(require_session_auth),
    company: Company = Depends(get_current_company),
) -> Response:
    """Generate PDF bytes for a draft invoice (no DB write, no invoice number assigned)."""
    draft = payload.model_dump()
    if draft.get("payment_term_days") is None:
        draft["payment_term_days"] = company_payment_term_days(company)
    pdf_bytes = render_invoice_to_pdf_bytes(draft, company=company)
    return Response(content=pdf_bytes, media_type="application/pdf")


def _resolve_invoice_pdf_bytes(invoice, session=None) -> bytes:
    """Liefert die PDF-Bytes: erst gespeichert, sonst live rendern.

    Beim Live-Render müssen Company und Customer aus den Relationships geladen
    werden, damit die PDF Absender (Firmenname, IBAN, BIC) + Empfänger hat.
    """
    from services.invoice_pdf import stored_invoice_pdf
    stored = stored_invoice_pdf(invoice)
    if stored:
        return stored
    return _render_document_pdf(session, invoice)


@router.get(
    "/{invoice_id}/preview-pdf",
    responses={
        200: {"content": {"application/pdf": {}}},
        404: {"description": "Invoice not found"},
    },
)
def preview_pdf_for_invoice(
    invoice_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
) -> Response:
    """PDF der finalisierten Rechnung (server-gespeichert oder on-the-fly gerendert)."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    pdf_bytes = _resolve_invoice_pdf_bytes(invoice, session)
    return Response(content=pdf_bytes, media_type="application/pdf")


@router.get(
    "/{invoice_id}/download",
    responses={
        200: {"content": {"application/pdf": {}}},
        404: {"description": "Invoice not found"},
    },
)
def download_invoice_pdf(
    invoice_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
) -> Response:
    """PDF als Download (Content-Disposition: attachment)."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    pdf_bytes = _resolve_invoice_pdf_bytes(invoice, session)
    fallback = "angebot" if getattr(invoice, "document_type", None) == DocumentType.QUOTE else "rechnung"
    filename = (getattr(invoice, "pdf_filename", "") or "").strip() or f"{fallback}-{invoice_id}.pdf"
    if getattr(invoice, "down_payment_index", None) is not None and filename == f"rechnung_{invoice.nr}.pdf":
        filename = f"abschlagsrechnung_{invoice.nr}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _items_with_rates(payload: InvoiceDraft) -> list[dict]:
    """Positionen mit Steuersatz: der eigene Satz einer Position, sonst der des Belegs.

    Ohne ausdrücklichen Belegsatz gilt ein einheitlicher Positionssatz als Belegsatz.
    """
    own_rates = {it.tax_rate for it in payload.items if it.tax_rate is not None}
    document_rate = payload.vat_rate
    if "vat_rate" not in payload.model_fields_set and len(own_rates) == 1:
        document_rate = own_rates.pop()
    return [
        it.model_dump(exclude={"tax_rate"})
        | {"tax_rate": document_rate if it.tax_rate is None else it.tax_rate}
        for it in payload.items
    ]


@router.post("", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def create_invoice(
    payload: InvoiceDraft,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Finalize a draft invoice: assign number, persist items, render PDF, store."""
    document_type = DocumentType(payload.document_type)
    if document_type == DocumentType.QUOTE and (
        not payload.date or (payload.valid_until and payload.valid_until < payload.date)
    ):
        raise HTTPException(status_code=422, detail="Angebotsdatum ist erforderlich; gültig bis darf nicht davor liegen.")
    doc_status = InvoiceStatus(payload.status)
    if "status" in payload.model_fields_set:
        # Ausdrücklich gewählter Status: die Regeln der Dokumentart gelten.
        reason = creation_status_reason(document_type, doc_status)
        if reason:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)
    else:
        # Ohne ausdrücklichen Status: ein Angebot startet im Entwurf, eine Rechnung offen.
        doc_status = InvoiceStatus.DRAFT if document_type == DocumentType.QUOTE else InvoiceStatus.OPEN
    customer = session.get(Customer, payload.customer_id)
    if customer is not None:
        ensure_customer_access(session, customer, _user_id)
    try:
        inv_id = finalize_invoice_logic(
            session=session,
            comp_id=int(company.id),
            cust_id=payload.customer_id,
            title=payload.title,
            date_str=payload.date,
            delivery_str=payload.delivery_date,
            recipient_data={
                "recipient_name": payload.recipient_name,
                "recipient_street": payload.recipient_street,
                "recipient_postal_code": payload.recipient_postal_code,
                "recipient_city": payload.recipient_city,
            },
            items=_items_with_rates(payload),
            ust_enabled=payload.ust_enabled,
            status=doc_status,
            subject=payload.subject,
            intro_text=payload.intro_text,
            service_from=payload.service_from,
            service_to=payload.service_to,
            document_type=document_type,
            valid_until=payload.valid_until,
            payment_plan=payload.payment_plan,
            payment_term_days=payload.payment_term_days,
        )
    except MixedVatRatesError as e:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    session.commit()

    invoice = session.get(Invoice, inv_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Invoice not found after finalize")
    return _to_read_model(invoice)


# ── Invoice Item CRUD ──


def _rerender_document_pdf(session: Session, invoice: Invoice) -> None:
    """Keep the stored PDF in step with the document's positions (preview = download)."""
    invoice.pdf_bytes = _render_document_pdf(session, invoice)
    session.add(invoice)
    session.commit()
    session.refresh(invoice)


def _pdf_showing_the_invoice(session: Session, invoice: Invoice, pdf_bytes: bytes) -> bytes:
    """The PDF to mail: the stored one while it shows the invoice, else a renewed one.

    The mail states the stored total live. A PDF stored before its positions
    changed (or before PDFs carried a stamp) is drawn again and kept as a new
    revision. If even the renewed PDF disagrees, the stored total does not fit
    the positions, and the mail would contradict its attachment: refuse.
    """
    from datetime import datetime

    if pdf_matches_invoice(pdf_bytes, invoice):
        return pdf_bytes
    renewed = _render_document_pdf(session, invoice)
    if not pdf_matches_invoice(renewed, invoice):
        shown = pdf_amount(renewed)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Der gespeicherte Rechnungsbetrag ({format_amount(float(invoice.total_brutto or 0))} €) "
                f"passt nicht zu den Positionen"
                + (f" ({format_amount(shown)} €)" if shown is not None else "")
                + ". Bitte die Rechnung prüfen und speichern, bevor sie versendet wird."
            ),
        )
    invoice.pdf_bytes = renewed
    invoice.pdf_storage = "db"
    invoice.revision_nr = int(invoice.revision_nr or 0) + 1
    invoice.updated_at = datetime.now().isoformat()
    session.add(InvoiceRevision(
        invoice_id=invoice.id,
        revision_nr=invoice.revision_nr,
        reason="PDF vor dem Versand an die aktuellen Positionen angepasst",
        pdf_filename_previous=invoice.pdf_filename or "",
    ))
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    return renewed


@router.post("/{invoice_id}/items", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def add_invoice_item(
    invoice_id: int,
    payload: InvoiceItem,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Add a line item to an existing invoice."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    _ensure_quote_editable(invoice)
    _document_summen(session, invoice)
    vat_rate = document_vat_rate(invoice)
    item = InvoiceItemModel(
        invoice_id=invoice_id,
        description=payload.description,
        quantity=payload.quantity,
        unit_price=payload.unit_price,
    )
    session.add(item)
    session.flush()
    session.refresh(invoice)
    recompute_total_brutto(invoice, vat_rate, session)
    invoice.revision_nr = int(invoice.revision_nr or 0) + 1
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    _rerender_document_pdf(session, invoice)
    return _to_read_model(invoice)


@router.put("/{invoice_id}/items/{item_id}", response_model=InvoiceRead)
def update_invoice_item(
    invoice_id: int,
    item_id: int,
    payload: InvoiceItem,
    _user_user: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Update a line item on an existing invoice."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    _ensure_quote_editable(invoice)
    _document_summen(session, invoice)
    item = session.get(InvoiceItemModel, item_id)
    if not item or item.invoice_id != invoice_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    vat_rate = document_vat_rate(invoice)
    item.description = payload.description
    item.quantity = payload.quantity
    item.unit_price = payload.unit_price
    session.add(item)
    session.flush()
    recompute_total_brutto(invoice, vat_rate, session)
    invoice.revision_nr = int(invoice.revision_nr or 0) + 1
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    _rerender_document_pdf(session, invoice)
    return _to_read_model(invoice)


@router.delete("/{invoice_id}/items/{item_id}", response_model=InvoiceRead)
def delete_invoice_item(
    invoice_id: int,
    item_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Delete a line item from an existing invoice."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    _ensure_quote_editable(invoice)
    _document_summen(session, invoice)
    item = session.get(InvoiceItemModel, item_id)
    if not item or item.invoice_id != invoice_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    vat_rate = document_vat_rate(invoice)
    session.delete(item)
    session.flush()
    session.refresh(invoice)
    recompute_total_brutto(invoice, vat_rate, session)
    invoice.revision_nr = int(invoice.revision_nr or 0) + 1
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    _rerender_document_pdf(session, invoice)
    return _to_read_model(invoice)


def _get_invoice_for_company(session: Session, invoice_id: int, company: Company) -> Invoice:
    invoice = session.get(Invoice, invoice_id)
    if not invoice or int(invoice.company_id) != int(company.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return invoice


def _get_document_for_company(session: Session, document_id: int, company: Company) -> Document:
    document = session.get(Document, document_id)
    if not document or int(document.company_id) != int(company.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    return document


@router.post("/{invoice_id}/attachments", response_model=InvoiceRead, status_code=status.HTTP_201_CREATED)
def add_invoice_attachment(
    invoice_id: int,
    payload: InvoiceAttachmentCreate,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Link an existing document (Beleg) to an invoice."""
    invoice = _get_invoice_for_company(session, invoice_id, company)
    document = _get_document_for_company(session, payload.document_id, company)
    session.add(InvoiceAttachment(invoice_id=invoice.id, document_id=document.id))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Beleg ist bereits angehängt")
    session.refresh(invoice)
    return _to_read_model(invoice)


@router.delete("/{invoice_id}/attachments/{attachment_id}", response_model=InvoiceRead)
def delete_invoice_attachment(
    invoice_id: int,
    attachment_id: int,
    company=Depends(get_current_company),
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Remove a document link from an invoice. The document itself stays in Belege."""
    invoice = _get_invoice_for_company(session, invoice_id, company)
    attachment = session.get(InvoiceAttachment, attachment_id)
    if not attachment or int(attachment.invoice_id) != invoice_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")
    session.delete(attachment)
    session.commit()
    session.refresh(invoice)
    return _to_read_model(invoice)


MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


def _attachment_filename(document: Document, taken: set[str]) -> str:
    """Mail filename of a receipt: title plus the file's own extension, unique within the mail."""
    mime_type = document.mime or document.mime_type or "application/pdf"
    name = build_download_filename(document.title or document.original_filename, mime_type)
    root, ext = os.path.splitext(name)
    if not ext:
        ext = os.path.splitext(document.original_filename or document.filename or "")[1]
    candidate, counter = f"{root}{ext}", 2
    while candidate.lower() in taken:
        candidate = f"{root} ({counter}){ext}"
        counter += 1
    taken.add(candidate.lower())
    return candidate


def _load_send_attachments(invoice: Invoice, invoice_filename: str) -> list[dict]:
    """Receipts as mail attachments. A missing file or an oversized mail aborts the send."""
    payloads: list[dict] = []
    taken = {invoice_filename.lower()}
    total = 0
    for attachment in invoice.attachments:
        document = attachment.document
        content = read_document_bytes(document)
        if not content:
            logger.warning(
                "Invoice attachment file missing invoice=%s document=%s",
                invoice.id,
                document.id,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Datei des Belegs „{document.title or document.original_filename}“ fehlt",
            )
        total += len(content)
        if total > MAX_ATTACHMENT_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Die Belege sind zusammen zu groß für eine E-Mail (max. 20 MB)",
            )
        payloads.append({
            "filename": _attachment_filename(document, taken),
            "content": content,
            "mime_type": document.mime or document.mime_type or "application/pdf",
        })
    return payloads


@router.post("/{invoice_id}/send")
def send_invoice_email_endpoint(
    invoice_id: int,
    payload: InvoiceSendRequest | None = None,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
    company: Company = Depends(get_current_company),
):
    """Send the invoice PDF as an email attachment to the customer."""
    invoice = session.get(Invoice, invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    company = _company_of_document(session, invoice, company)

    _ensure_down_payment_can_be_issued(session, invoice, InvoiceStatus.SENT)
    customer = session.get(Customer, invoice.customer_id) if invoice.customer_id else None
    if not customer or not customer.email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Customer has no email address",
        )

    quote = invoice.document_type == DocumentType.QUOTE
    if quote:
        # A quote may have changed since its PDF was stored: always send the current one.
        _rerender_document_pdf(session, invoice)
    pdf_bytes = _resolve_invoice_pdf_bytes(invoice, session)
    if not quote:
        pdf_bytes = _pdf_showing_the_invoice(session, invoice, pdf_bytes)
    filename = build_invoice_filename(company, invoice, customer)
    payload = payload or InvoiceSendRequest()

    extra_attachments = (
        _load_send_attachments(invoice, filename)
        if payload.include_attachments
        else []
    )

    email = build_invoice_email(
        company=company,
        customer=customer,
        invoice=invoice,
        message=payload.message,
        summen=_document_summen(session, invoice),
    )

    smtp_config = {
        "host": company.smtp_server,
        "port": company.smtp_port or 587,
        "user": company.smtp_user,
        "password": company.smtp_password,
        "sender": company.default_sender_email or company.email or company.smtp_user,
    }

    try:
        success = send_email(
            to=customer.email,
            subject=email.subject,
            text=email.text,
            html=email.html,
            smtp_config=smtp_config,
            attachments=[
                {
                    "filename": filename,
                    "content": bytes(pdf_bytes),
                    "mime_type": "application/pdf",
                },
                *extra_attachments,
            ],
        )
    except Exception:
        logger.exception("Failed to send invoice email")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Der E-Mail-Versand ist fehlgeschlagen.",
        )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Der E-Mail-Versand ist noch nicht eingerichtet.",
        )

    if invoice.document_type != DocumentType.QUOTE or invoice.status == InvoiceStatus.DRAFT:
        invoice.status = InvoiceStatus.SENT
    invoice.revision_nr = int(invoice.revision_nr or 0) + 1
    session.add(invoice)
    session.commit()

    label = "Angebot" if quote else "Rechnung"
    return {"status": "ok", "message": f"{label} an {customer.email} gesendet"}


@router.delete("/{invoice_id}")
def delete_invoice_endpoint(
    invoice_id: int,
    _user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
):
    """Delete an invoice and all associated records (items, revisions, audit logs, PDF)."""
    document = session.get(Invoice, invoice_id)
    if document is not None and document.quote_invoices:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ein Angebot mit Rechnungen lässt sich nicht löschen",
        )
    ok, msg = delete_invoice(invoice_id, session=session)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=msg)
    return {"status": "ok", "message": f"Rechnung #{invoice_id} gelöscht"}
