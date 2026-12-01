"""Eine falsche Kundenadresse lässt sich nachträglich in allen Dokumenten korrigieren."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT))
sys.path.append(str(ROOT / "app"))

from pdf_text import pdf_text as _extract_text  # noqa: E402

invoices = importlib.import_module("app.api.invoices")
customers = importlib.import_module("app.api.customers")
dependencies = importlib.import_module("dependencies")
data = importlib.import_module("data")

OLD = {"strasse": "Falsche Straße 1", "plz": "86497", "ort": "Horgau"}
NEW = {"strasse": "Von-Lerchenfeld-Straße 4a", "plz": "86497", "ort": "Kühbach"}


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        company = data.Company(name="Daniel S.", first_name="Daniel", last_name="Beispiel",
                               street="Musterstraße 1", postal_code="10115", city="Berlin",
                               iban="DE89370400440532013000", is_small_business=True)
        session.add(company)
        session.commit()
        customer = data.Customer(company_id=company.id, kdnr=1, name="Candybar", **OLD)
        session.add(customer)
        session.commit()
        app = FastAPI()
        app.include_router(invoices.router)
        app.include_router(customers.router)
        app.dependency_overrides[dependencies.require_session_auth] = lambda: 1
        app.dependency_overrides[dependencies.get_current_company] = lambda: company

        def db_session():
            yield session

        app.dependency_overrides[dependencies.db_session] = db_session
        payload = {"customer_id": customer.id, "date": "2026-11-20", "vat_rate": 0,
                   "items": [{"description": "DJ-Set", "quantity": 1, "unit_price": 300}]}
        with TestClient(app) as client:
            yield client, customer, payload, session
    engine.dispose()


def _pdf_text(client, doc_id: int) -> str:
    response = client.get(f"/api/invoices/{doc_id}/download")
    assert response.status_code == 200, response.text
    return _extract_text(response.content)


def test_customer_address_change_reaches_existing_invoice_pdf(api):
    client, customer, payload, _ = api
    invoice = client.post("/api/invoices", json=payload).json()
    assert "Falsche Straße 1" in _pdf_text(client, invoice["id"])

    response = client.put(f"/api/customers/{customer.id}", json=NEW)

    assert response.status_code == 200, response.text
    stored = client.get(f"/api/invoices/{invoice['id']}").json()
    assert stored["recipient_street"] == NEW["strasse"]
    assert stored["recipient_city"] == NEW["ort"]
    text = _pdf_text(client, invoice["id"])
    assert "Von-Lerchenfeld-Straße 4a" in text
    assert "Kühbach" in text
    assert "Falsche Straße 1" not in text


def test_regenerated_pdf_keeps_corrected_address(api):
    client, customer, payload, _ = api
    invoice = client.post("/api/invoices", json=payload).json()
    client.put(f"/api/customers/{customer.id}", json=NEW)

    assert client.post(f"/api/invoices/{invoice['id']}/regenerate-pdf").status_code == 200

    assert "Von-Lerchenfeld-Straße 4a" in _pdf_text(client, invoice["id"])


def test_address_change_reaches_accepted_quote(api):
    client, customer, payload, _ = api
    quote = client.post("/api/invoices", json=payload | {"document_type": "QUOTE"}).json()
    assert client.put(f"/api/invoices/{quote['id']}/status", json={"status": "ACCEPTED"}).status_code == 200

    client.put(f"/api/customers/{customer.id}", json=NEW)

    assert client.get(f"/api/invoices/{quote['id']}").json()["recipient_street"] == NEW["strasse"]
    assert "Von-Lerchenfeld-Straße 4a" in _pdf_text(client, quote["id"])


def test_document_with_its_own_address_is_left_alone(api):
    client, customer, payload, _ = api
    other = client.post("/api/invoices", json=payload | {
        "recipient_street": "Festivalgelände 9", "recipient_postal_code": "12345", "recipient_city": "Irgendwo",
    }).json()

    client.put(f"/api/customers/{customer.id}", json=NEW)

    stored = client.get(f"/api/invoices/{other['id']}").json()
    assert stored["recipient_street"] == "Festivalgelände 9"
    assert stored["recipient_city"] == "Irgendwo"


def test_address_correction_is_recorded_as_revision(api):
    client, customer, payload, session = api
    invoice = client.post("/api/invoices", json=payload).json()

    client.put(f"/api/customers/{customer.id}", json=NEW)

    revisions = session.exec(
        select(data.InvoiceRevision).where(data.InvoiceRevision.invoice_id == invoice["id"])
    ).all()
    assert any("Adresse" in r.reason for r in revisions)


def test_changing_only_the_email_touches_no_document(api):
    client, customer, payload, _ = api
    invoice = client.post("/api/invoices", json=payload).json()

    client.put(f"/api/customers/{customer.id}", json={"email": "neu@example.com"})

    assert client.get(f"/api/invoices/{invoice['id']}").json()["revision_nr"] == invoice["revision_nr"]


def test_accepted_quote_address_can_be_edited_directly(api):
    client, _customer, payload, _ = api
    quote = client.post("/api/invoices", json=payload | {"document_type": "QUOTE"}).json()
    client.put(f"/api/invoices/{quote['id']}/status", json={"status": "ACCEPTED"})

    response = client.put(f"/api/invoices/{quote['id']}", json={
        "recipient_street": NEW["strasse"], "recipient_city": NEW["ort"],
    })

    assert response.status_code == 200, response.text
    assert "Von-Lerchenfeld-Straße 4a" in _pdf_text(client, quote["id"])


def test_accepted_quote_other_header_fields_stay_locked(api):
    client, _customer, payload, _ = api
    quote = client.post("/api/invoices", json=payload | {"document_type": "QUOTE"}).json()
    client.put(f"/api/invoices/{quote['id']}/status", json={"status": "ACCEPTED"})

    response = client.put(f"/api/invoices/{quote['id']}", json={
        "recipient_street": NEW["strasse"], "subject": "Geändert",
    })

    assert response.status_code == 409, response.text


def test_header_edit_pdf_matches_regenerated_pdf(api):
    """„Bearbeiten“ und „PDF neu erzeugen“ liefern dasselbe PDF (z. B. mit Betreff)."""
    client, _customer, payload, _ = api
    invoice = client.post("/api/invoices", json=payload).json()

    client.put(f"/api/invoices/{invoice['id']}", json={"subject": "Silvester 2026", "recipient_city": "Kühbach"})
    after_edit = _pdf_text(client, invoice["id"])
    client.post(f"/api/invoices/{invoice['id']}/regenerate-pdf")

    assert "Silvester 2026" in after_edit
    assert after_edit == _pdf_text(client, invoice["id"])
