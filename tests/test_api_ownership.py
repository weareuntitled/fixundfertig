"""Angemeldete Nutzer erreichen nur Belege und Kunden der eigenen Firmen."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "app"))

from test_api_invoice_artist_identity import artist_api  # noqa: F401  (fixture)

customers = importlib.import_module("customers")
invoices = importlib.import_module("invoices")
data = importlib.import_module("data")

BODIES = {
    "update_customer": {"name": "Übernommen"},
    "update_invoice": {"title": "Übernommen"},
    "update_invoice_status": {"status": "CANCELLED"},
    "add_invoice_item": {"description": "Fremd", "quantity": 1, "unit_price": 1},
    "update_invoice_item": {"description": "Fremd", "quantity": 1, "unit_price": 1},
    "create_quote_down_payment": {"installment_index": 0},
    "add_invoice_attachment": {"document_id": 1},
}
ROUTES = [
    (method, route.path, route.name)
    for router in (invoices.router, customers.router)
    for route in router.routes
    for method in sorted(route.methods)
    if "{invoice_id}" in route.path or "{customer_id}" in route.path
]


@pytest.fixture
def foreign(artist_api):
    """Beleg und Kunde eines anderen Nutzers; angemeldet ist Nutzer 1 mit eigener Firma."""
    client, own, payload, session = artist_api
    client.app.include_router(customers.router)
    own.user_id = 1
    company = data.Company(name="Fremd GmbH", user_id=2, is_small_business=True)
    session.add(company)
    session.commit()
    customer = data.Customer(company_id=company.id, kdnr=1, name="Fremder Kunde")
    session.add(customer)
    session.commit()
    invoice = data.Invoice(company_id=company.id, customer_id=customer.id, nr="1", title="Rechnung",
                           date="2026-12-01", total_brutto=100, status="OPEN", pdf_bytes=b"%PDF-fremd")
    session.add(invoice)
    session.commit()
    item = data.InvoiceItem(invoice_id=invoice.id, description="Geheim", quantity=1, unit_price=100)
    session.add(item)
    session.commit()
    return client, session, invoice, customer, item, payload


def _url(path: str, invoice, customer, item) -> str:
    return (path.replace("{invoice_id}", str(invoice.id)).replace("{customer_id}", str(customer.id))
            .replace("{item_id}", str(item.id)).replace("{attachment_id}", "1"))


@pytest.mark.parametrize("method,path,name", ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_every_route_hides_what_belongs_to_another_user(foreign, method, path, name):
    client, session, invoice, customer, item, _ = foreign

    response = client.request(method, _url(path, invoice, customer, item), json=BODIES.get(name))

    assert response.status_code == 404, response.text
    assert response.json()["detail"] in {"Invoice not found", "Customer not found"}
    session.expire_all()
    assert session.get(data.Invoice, invoice.id).status == "OPEN"
    assert session.get(data.Invoice, invoice.id).title == "Rechnung"
    assert [i.description for i in session.get(data.Invoice, invoice.id).items] == ["Geheim"]
    assert session.get(data.Customer, customer.id).name == "Fremder Kunde"


def test_bulk_status_changes_nothing_when_one_invoice_is_foreign(foreign):
    client, session, invoice, _, _, payload = foreign
    own = client.post("/api/invoices", json=payload).json()

    response = client.post("/api/invoices/bulk-status",
                           json={"invoice_ids": [own["id"], invoice.id], "status": "PAID"})

    assert response.status_code == 404
    session.rollback()
    session.expire_all()
    assert session.get(data.Invoice, own["id"]).status == "OPEN"
    assert session.get(data.Invoice, invoice.id).status == "OPEN"


def test_no_new_invoice_for_a_foreign_customer(foreign):
    client, _, _, customer, _, payload = foreign
    response = client.post("/api/invoices", json=payload | {"customer_id": customer.id})
    assert response.status_code == 404


def test_all_own_companies_stay_reachable_whichever_is_selected(foreign):
    client, session, *_ = foreign
    second = data.Company(name="Zweite Firma", user_id=1, is_small_business=True)
    session.add(second)
    session.commit()
    customer = data.Customer(company_id=second.id, kdnr=1, name="Kunde zwei")
    session.add(customer)
    session.commit()
    invoice = data.Invoice(company_id=second.id, customer_id=customer.id, nr="7", date="2026-12-01", total_brutto=1)
    legacy = data.Invoice(company_id=0, customer_id=customer.id, nr="8", date="2026-12-01", total_brutto=1)
    session.add(invoice)
    session.add(legacy)
    session.commit()

    assert client.get(f"/api/invoices/{invoice.id}").status_code == 200
    assert client.get(f"/api/invoices/{legacy.id}").status_code == 200
    assert client.get(f"/api/customers/{customer.id}").status_code == 200


def test_unknown_and_invalid_ids_answer_as_before(foreign):
    client, *_ = foreign
    assert client.get("/api/invoices/9999").status_code == 404
    assert client.get("/api/customers/9999").status_code == 404
    assert client.get("/api/invoices/abc").status_code == 422
