"""Ein Beleg gehört zu seiner Firma, auch wenn in der App gerade eine andere ausgewählt ist."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "app"))

from pdf_text import pdf_text
from test_api_invoice_artist_identity import artist_api  # noqa: F401  (fixture)

invoices = importlib.import_module("invoices")
dependencies = importlib.import_module("dependencies")
data = importlib.import_module("data")


@pytest.fixture
def untitled_invoice(artist_api, monkeypatch):
    """Eine Rechnung von Untitled-UX, während „Daniel S.“ ausgewählt ist."""
    client, artist, payload, session = artist_api
    mails: list[dict] = []
    monkeypatch.setattr(invoices, "send_email", lambda **kwargs: mails.append(kwargs) or True)
    artist.email, artist.smtp_server = "booking@artist.example", "smtp.artist.example"
    company = data.Company(
        name="Untitled-UX", first_name="Daniel", last_name="Beispiel", is_small_business=True,
        email="hallo@untitled.example", smtp_server="smtp.untitled.example", user_id=1,
    )
    session.add(company)
    session.commit()
    customer = data.Customer(company_id=company.id, kdnr=1, name="Kunde GmbH", email="kunde@kunde.example")
    session.add(customer)
    session.commit()

    overrides = client.app.dependency_overrides
    overrides[dependencies.get_current_company] = lambda: company
    body = payload | {"customer_id": customer.id, "recipient_name": "Kunde GmbH",
                      "items": [{"description": "Neue Website", "quantity": 1, "unit_price": 800}]}
    created = client.post("/api/invoices", json=body)
    assert created.status_code == 201, created.text
    overrides[dependencies.get_current_company] = lambda: artist
    return client, session, company, created.json()["id"], mails


def test_mail_comes_from_the_company_of_the_invoice(untitled_invoice):
    client, _, _, invoice_id, mails = untitled_invoice

    response = client.post(f"/api/invoices/{invoice_id}/send")

    assert response.status_code == 200, response.text
    mail = mails[-1]
    assert mail["smtp_config"]["sender"] == "hallo@untitled.example"
    assert mail["smtp_config"]["host"] == "smtp.untitled.example"
    shown = " ".join([mail["subject"], mail["text"], mail["html"], mail["attachments"][0]["filename"],
                      pdf_text(mail["attachments"][0]["content"])])
    assert "Untitled-UX" in shown
    assert "daniel s." not in shown.lower()


def test_a_copy_stays_with_the_company_of_the_original(untitled_invoice):
    client, session, company, invoice_id, _ = untitled_invoice

    response = client.post(f"/api/invoices/{invoice_id}/duplicate")

    assert response.status_code == 201, response.text
    copy_id = response.json()["id"]
    assert session.get(data.Invoice, copy_id).company_id == company.id
    text = pdf_text(client.get(f"/api/invoices/{copy_id}/download").content)
    assert "Untitled-UX" in text
    assert "DANIEL S." not in text


@pytest.mark.parametrize("action", ["send", "duplicate"])
def test_documents_of_another_user_stay_out_of_reach(untitled_invoice, action):
    client, session, company, invoice_id, mails = untitled_invoice
    company.user_id = 2
    session.add(company)
    session.commit()

    assert client.post(f"/api/invoices/{invoice_id}/{action}").status_code == 404
    assert mails == []
