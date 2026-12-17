import { percentLabel, planPercentTotal } from "./payment-plan";
import type { InvoiceDraft } from "./schemas/invoice";

/**
 * Payment term of invoices stored before it was settable, and the company default out of the box.
 * Keep in step with PAYMENT_TERM_DAYS in the backend.
 */
export const PAYMENT_TERM_DAYS = 5;

/** A payment term the backend accepts: whole days from 0 to 365; empty means the company default. */
export function isValidPaymentTerm(days: number | null | undefined): boolean {
  return days == null || (Number.isInteger(days) && days >= 0 && days <= 365);
}

/** The due date as DD.MM.YYYY for an ISO invoice date, or "" when the date is not set. */
export function dueDateLabel(isoDate: string, termDays: number = PAYMENT_TERM_DAYS): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(isoDate);
  if (!match) return "";
  const due = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]) + termDays));
  const day = String(due.getUTCDate()).padStart(2, "0");
  const month = String(due.getUTCMonth() + 1).padStart(2, "0");
  return `${day}.${month}.${due.getUTCFullYear()}`;
}

/** What is still missing before the invoice can be created, in the order a person would fix it. */
export function invoiceDraftProblems(draft: InvoiceDraft): string[] {
  const problems: string[] = [];
  if (!(draft.customer_id > 0)) problems.push("Kunde auswählen");
  if (draft.document_type === "QUOTE") {
    if (!draft.date) problems.push("Angebotsdatum eintragen");
    if (draft.date && draft.valid_until && draft.valid_until < draft.date) problems.push("Gültig bis darf nicht vor dem Angebotsdatum liegen");
  }
  if (draft.document_type !== "QUOTE" && !isValidPaymentTerm(draft.payment_term_days)) {
    problems.push("Zahlungsziel zwischen 0 und 365 Tagen eintragen");
  }
  if (draft.items.length === 0) problems.push("mindestens eine Position anlegen");
  draft.items.forEach((item, index) => {
    const label = `Position ${index + 1}`;
    if (!item.description.trim()) problems.push(`${label} beschreiben`);
    else if (!(item.quantity > 0)) problems.push(`${label}: Menge größer 0 eintragen`);
    else if (item.unit_price < 0) problems.push(`${label}: Preis darf nicht negativ sein`);
  });
  // A plan that does not add up to 100 % only warns (see PaymentPlanEditor); an empty rate blocks.
  (draft.payment_plan ?? []).forEach((rate, index) => {
    if (!(rate.percent > 0)) problems.push(`Rate ${index + 1}: Prozent größer 0 eintragen`);
  });
  // Über 100 % fordert mehr als das Angebot: das lässt sich nicht speichern (#495).
  const planTotal = planPercentTotal(draft.payment_plan ?? []);
  if (planTotal > 100) problems.push(`Zahlungsplan über 100 % (${percentLabel(planTotal)}) kürzen`);
  return problems;
}
