"""Eine korrigierte Kundenadresse in die Dokumente des Kunden übernehmen.

Jedes Dokument (Rechnung, Angebot) speichert beim Anlegen eine Kopie der
Empfängeradresse (`invoice.recipient_*`); die PDF druckt diese Kopie. Ändert sich
die Kundenadresse, weil sie falsch war, muss die Korrektur auch in den Dokumenten
ankommen, sonst druckt „PDF neu erzeugen“ wieder die alte Adresse.

Übernommen wird ein Feld nur, wenn es im Dokument noch der alten Kundenadresse
entspricht (oder leer ist). Ein Dokument mit eigener, abweichender Adresse
(z. B. ein Festival als Rechnungsempfänger) bleibt unberührt.
"""
from __future__ import annotations

from typing import Any

# Dokumentfeld -> (Override-Feld am Kunden, Grundfeld am Kunden)
_FIELDS = {
    "recipient_name": ("recipient_name", "display_name"),
    "recipient_street": ("recipient_street", "strasse"),
    "recipient_postal_code": ("recipient_postal_code", "plz"),
    "recipient_city": ("recipient_city", "ort"),
}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def customer_address_snapshot(customer: Any) -> dict[str, tuple[str, str]]:
    """Je Dokumentfeld: (Override, Grundwert) des Kunden, wie sie gerade sind."""
    return {
        doc_field: (_clean(getattr(customer, override, "")), _clean(getattr(customer, base, "")))
        for doc_field, (override, base) in _FIELDS.items()
    }


def _effective(pair: tuple[str, str]) -> str:
    override, base = pair
    return override or base


def apply_address_change(
    documents: list[Any],
    before: dict[str, tuple[str, str]],
    after: dict[str, tuple[str, str]],
) -> list[Any]:
    """Setzt die neue Adresse in den Dokumenten, die noch die alte tragen.

    Gibt die tatsächlich geänderten Dokumente zurück.
    """
    changed_fields = {
        field: _effective(after[field])
        for field in _FIELDS
        if _effective(before[field]) != _effective(after[field])
    }
    if not changed_fields:
        return []
    touched = []
    for doc in documents:
        doc_changed = False
        for field, new_value in changed_fields.items():
            current = _clean(getattr(doc, field, ""))
            old_values = {"", *before[field]}
            if current in old_values and current != new_value:
                setattr(doc, field, new_value)
                doc_changed = True
        if doc_changed:
            touched.append(doc)
    return touched
