"""Besitzprüfung: Wer angemeldet ist, erreicht nur Belege und Kunden der eigenen Firmen.

Die Prüfungen hängen am Router, nicht an der einzelnen Funktion. So ist auch jede
neue Route mit ``{invoice_id}`` oder ``{customer_id}`` im Pfad geschützt. Fremdes
antwortet wie Unbekanntes (404), damit niemand IDs ausprobieren kann.
"""
from __future__ import annotations

from typing import Iterator

from fastapi import Depends, HTTPException, Request, status

from data import Company, Customer, Invoice
from dependencies import db_session, require_session_auth


def _owns_company(session, company_id, user_id: int) -> bool:
    """True, wenn die Firma dem Nutzer gehört (oder, wie bei der Firmenauswahl, niemandem)."""
    company = session.get(Company, int(company_id)) if company_id else None
    return company is not None and (company.user_id is None or int(company.user_id) == int(user_id))


def ensure_customer_access(session, customer: Customer, user_id: int) -> None:
    if not _owns_company(session, customer.company_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")


def ensure_invoice_access(session, invoice: Invoice, user_id: int) -> None:
    company_id = invoice.company_id
    if not company_id and invoice.customer_id:
        # Altbelege ohne Firma gehören zur Firma ihres Kunden.
        customer = session.get(Customer, int(invoice.customer_id))
        company_id = customer.company_id if customer else None
    if not _owns_company(session, company_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")


def _path_id(request: Request, name: str) -> int | None:
    """Die ID aus dem Pfad; None ohne ID oder bei einer ungültigen (die Route antwortet dann 422)."""
    try:
        return int(request.path_params[name])
    except (KeyError, ValueError):
        return None


def require_own_invoice(
    request: Request,
    user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
) -> None:
    """Router-Dependency: der Beleg im Pfad gehört dem Nutzer. Unbekannte IDs meldet die Route selbst."""
    invoice_id = _path_id(request, "invoice_id")
    invoice = session.get(Invoice, invoice_id) if invoice_id is not None else None
    if invoice is not None:
        ensure_invoice_access(session, invoice, user_id)


def require_own_customer(
    request: Request,
    user_id: int = Depends(require_session_auth),
    session: Iterator = Depends(db_session),
) -> None:
    """Router-Dependency: der Kunde im Pfad gehört dem Nutzer. Unbekannte IDs meldet die Route selbst."""
    customer_id = _path_id(request, "customer_id")
    customer = session.get(Customer, customer_id) if customer_id is not None else None
    if customer is not None:
        ensure_customer_access(session, customer, user_id)
