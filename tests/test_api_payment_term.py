"""Einstellbares Zahlungsziel: Standard pro Firma, pro Rechnung überschreibbar.

Ausgestellte Rechnungen ohne gespeichertes Zahlungsziel (Altbestand) behalten
die bisherigen 5 Tage, auch wenn die Firma später einen anderen Standard wählt.
"""
from __future__ import annotations

import importlib
from datetime import date, timedelta

from pdf_text import pdf_text
from test_api_invoice_artist_identity import artist_api  # noqa: F401  (fixture)
from test_api_quote_down_payment import _create_quote, _down_payment

invoices = importlib.import_module("invoices")


def _flat(pdf_bytes: bytes) -> str:
    return " ".join(pdf_text(pdf_bytes).split())


def _download(client, invoice_id: int) -> str:
    response = client.get(f"/api/invoices/{invoice_id}/download")
    assert response.status_code == 200, response.text
    return _flat(response.content)


def _set_company_term(session, company, days: int) -> None:
    company.payment_term_days = days
    session.add(company)
    session.commit()


# ── Datenbank ──


def test_startup_adds_the_payment_term_columns_without_moving_old_invoices(tmp_path):
    from sqlmodel import create_engine

    importlib.import_module("app.api")
    db = importlib.import_module("db")
    engine = create_engine(f"sqlite:///{tmp_path}/legacy.db")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE invoice (id INTEGER PRIMARY KEY, customer_id INTEGER, date TEXT)")
        conn.exec_driver_sql("INSERT INTO invoice (customer_id, date) VALUES (1, '2025-01-01')")
        conn.exec_driver_sql("CREATE TABLE company (id INTEGER PRIMARY KEY, name TEXT)")
        conn.exec_driver_sql("INSERT INTO company (name) VALUES ('Alt')")

    db.ensure_payment_term_fields(engine)
    db.ensure_payment_term_fields(engine)  # zweiter Start ändert nichts

    with engine.begin() as conn:
        assert tuple(conn.exec_driver_sql("SELECT payment_term_days FROM invoice").fetchone()) == (None,)
        assert tuple(conn.exec_driver_sql("SELECT payment_term_days FROM company").fetchone()) == (5,)


# ── Firmenstandard ──


def test_without_a_company_setting_an_invoice_is_due_after_five_days(artist_api):
    client, _, payload, _ = artist_api
    created = client.post("/api/invoices", json=payload)
    assert created.status_code == 201, created.text
    assert created.json()["payment_term_days"] == 5
    assert "Zahlbar bis 28.10.2026." in _download(client, created.json()["id"])


def test_a_new_invoice_takes_the_company_payment_term(artist_api):
    client, company, payload, session = artist_api
    _set_company_term(session, company, 14)

    created = client.post("/api/invoices", json=payload)

    assert created.status_code == 201, created.text
    assert created.json()["payment_term_days"] == 14
    assert "Zahlbar bis 06.11.2026." in _download(client, created.json()["id"])


def test_the_preview_uses_the_company_payment_term(artist_api):
    client, company, payload, session = artist_api
    _set_company_term(session, company, 14)
    response = client.post("/api/invoices/preview-pdf", json=payload)
    assert response.status_code == 200, response.text
    assert "Zahlbar bis 06.11.2026." in _flat(response.content)


# ── Pro Rechnung ──


def test_an_invoice_can_set_its_own_payment_term(artist_api):
    client, company, payload, session = artist_api
    _set_company_term(session, company, 14)

    created = client.post("/api/invoices", json=payload | {"payment_term_days": 30})

    assert created.status_code == 201, created.text
    assert created.json()["payment_term_days"] == 30
    assert "Zahlbar bis 22.11.2026." in _download(client, created.json()["id"])


def test_the_preview_uses_the_payment_term_of_the_draft(artist_api):
    client, _, payload, _ = artist_api
    response = client.post("/api/invoices/preview-pdf", json=payload | {"payment_term_days": 0})
    assert response.status_code == 200, response.text
    assert "Zahlbar bis 23.10.2026." in _flat(response.content)


def test_payment_term_must_be_between_zero_and_365_days(artist_api):
    client, _, payload, _ = artist_api
    for days in (-1, 366):
        response = client.post("/api/invoices", json=payload | {"payment_term_days": days})
        assert response.status_code == 422, (days, response.text)


def test_a_draft_invoice_can_change_its_payment_term(artist_api):
    client, _, payload, _ = artist_api
    draft = client.post("/api/invoices", json=payload | {"status": "DRAFT"}).json()

    response = client.put(f"/api/invoices/{draft['id']}", json={"payment_term_days": 14})

    assert response.status_code == 200, response.text
    assert response.json()["payment_term_days"] == 14
    assert response.json()["revision_nr"] == draft["revision_nr"] + 1
    assert "Zahlbar bis 06.11.2026." in _download(client, draft["id"])


def test_an_issued_invoice_keeps_its_payment_term(artist_api):
    client, _, payload, _ = artist_api
    issued = client.post("/api/invoices", json=payload).json()
    assert issued["status"] == "OPEN"

    response = client.put(f"/api/invoices/{issued['id']}", json={"payment_term_days": 14})

    assert response.status_code == 409, response.text
    assert "Entwurf" in response.json()["detail"]
    assert "Zahlbar bis 28.10.2026." in _download(client, issued["id"])


def test_a_quote_has_no_payment_term(artist_api):
    client, _, payload, _ = artist_api
    quote = client.post("/api/invoices", json=payload | {"document_type": "QUOTE"}).json()
    assert quote["payment_term_days"] is None

    response = client.put(f"/api/invoices/{quote['id']}", json={"payment_term_days": 14})

    assert response.status_code == 400, response.text


def test_a_duplicate_keeps_the_payment_term(artist_api):
    client, _, payload, _ = artist_api
    original = client.post("/api/invoices", json=payload | {"payment_term_days": 30}).json()
    copy = client.post(f"/api/invoices/{original['id']}/duplicate")
    assert copy.status_code == 201, copy.text
    assert copy.json()["payment_term_days"] == 30


# ── Rechnungen aus einem Angebot ──


def test_a_down_payment_invoice_takes_the_company_term_and_can_be_changed_while_draft(artist_api):
    client, company, payload, session = artist_api
    _set_company_term(session, company, 30)
    quote = _create_quote(client, payload)

    invoice = _down_payment(client, quote["id"], 0).json()

    assert invoice["status"] == "DRAFT"
    assert invoice["payment_term_days"] == 30
    changed = client.put(f"/api/invoices/{invoice['id']}", json={"payment_term_days": 14})
    assert changed.status_code == 200, changed.text
    assert changed.json()["payment_term_days"] == 14
    due = (date.fromisoformat(invoice["date"]) + timedelta(days=14)).strftime("%d.%m.%Y")
    assert f"Zahlbar bis {due}." in _download(client, invoice["id"])


def test_a_final_invoice_can_change_its_payment_term_while_draft(artist_api):
    client, _, payload, _ = artist_api
    quote = _create_quote(client, payload)
    down_payment = _down_payment(client, quote["id"], 0).json()
    # Eine Schlussrechnung setzt eine gestellte Abschlagsrechnung voraus.
    assert client.put(f"/api/invoices/{down_payment['id']}/status", json={"status": "SENT"}).status_code == 200

    final = client.post(f"/api/invoices/{quote['id']}/final-invoice").json()
    changed = client.put(f"/api/invoices/{final['id']}", json={"payment_term_days": 21})

    assert changed.status_code == 200, changed.text
    assert changed.json()["payment_term_days"] == 21


# ── Altbestand ──


def test_an_old_invoice_without_a_stored_term_stays_due_after_five_days(artist_api):
    """Wie Rechnung 10058: ihr Fälligkeitsdatum verschiebt sich nicht, auch nicht beim Neu-Erzeugen."""
    client, company, payload, session = artist_api
    created = client.post("/api/invoices", json=payload).json()
    stored = session.get(invoices.Invoice, created["id"])
    stored.payment_term_days = None  # Rechnung von vor der Änderung
    session.add(stored)
    session.commit()
    _set_company_term(session, company, 14)

    assert client.get(f"/api/invoices/{created['id']}").json()["payment_term_days"] == 5
    regenerated = client.post(f"/api/invoices/{created['id']}/regenerate-pdf")

    assert regenerated.status_code == 200, regenerated.text
    assert "Zahlbar bis 28.10.2026." in _download(client, created["id"])


# ── E-Mail ──


def test_the_email_names_the_same_due_date_as_the_pdf(artist_api, monkeypatch):
    client, _, payload, session = artist_api
    mails: list[dict] = []
    monkeypatch.setattr(invoices, "send_email", lambda **kwargs: mails.append(kwargs) or True)
    customer = session.get(invoices.Customer, payload["customer_id"])
    customer.email = "buchhaltung@club.example"
    session.add(customer)
    session.commit()
    created = client.post("/api/invoices", json=payload | {"payment_term_days": 14}).json()

    response = client.post(f"/api/invoices/{created['id']}/send")

    assert response.status_code == 200, response.text
    assert "06.11.2026" in mails[-1]["text"]
    assert "28.10.2026" not in mails[-1]["text"]
