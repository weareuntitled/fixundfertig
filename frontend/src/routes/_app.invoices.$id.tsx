/**
 * @schema InvoiceDetailPage
 * @purpose Full invoice detail matching Lumina Ledger HTML: status timeline, bento cards, client, items, summary
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { createFileRoute, Link, useNavigate, useParams } from "@tanstack/react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  useInvoice,
  useUpdateInvoiceStatus,
  useAddInvoiceItem,
  useUpdateInvoiceItem,
  useDeleteInvoiceItem,
} from "@/lib/use-invoices";
import { useInvoicePreviewPdf } from "@/lib/use-invoice-preview-pdf";
import { useCustomer } from "@/lib/use-customers";
import { useCompany } from "@/lib/use-company";
import { useNotification } from "@/lib/use-notifications";
import { useUploadDocument } from "@/lib/use-documents";
import { useAddInvoiceAttachment } from "@/lib/use-invoices";
import { api } from "@/lib/api";
import type { InvoiceStatus, InvoiceItem } from "@/lib/schemas/invoice";
import {
  Download,
  ExternalLink,
  Paperclip,
  Pencil,
  Send,
  Info,
  FileText,
  Loader2,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { StatusTimeline } from "@/components/ui/status-timeline";
import { ClientInfoCard } from "@/components/invoice/client-info-card";
import { InvoiceAttachmentsCard } from "@/components/invoice/invoice-attachments-card";
import { SummaryCard } from "@/components/invoice/summary-card";
import { FinalBreakdown } from "@/components/invoice/final-breakdown";
import { SendInvoiceSheet } from "@/components/invoice/send-invoice-sheet";
import { ActionMenu } from "@/components/ui/action-menu";
import { PageHeader } from "@/components/ui/page-header";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { LineItemDialog } from "@/components/forms/line-item-dialog";
import { PdfPreviewModal } from "@/components/ui/pdf-preview-modal";
import { germanDate } from "@/components/quote/quote-list";
import { dueDateLabel, isValidPaymentTerm, PAYMENT_TERM_DAYS } from "@/lib/invoice-draft";
import { PRIMARY_BUTTON, SECONDARY_BUTTON } from "@/components/quote/quote-ui";

export const Route = createFileRoute("/_app/invoices/$id")({
  component: InvoiceDetailPage,
});

const eur = (n: number) =>
  n.toLocaleString("de-DE", { minimumFractionDigits: 2 }) + " €";

function InvoiceDetailPage() {
  const { id } = useParams({ from: "/_app/invoices/$id" });
  const invoiceId = Number(id);
  const { data: invoice, isLoading, isError } = useInvoice(invoiceId);
  const updateStatus = useUpdateInvoiceStatus();
  const addItem = useAddInvoiceItem();
  const updateItem = useUpdateInvoiceItem();
  const deleteItem = useDeleteInvoiceItem();
  const preview = useInvoicePreviewPdf(invoiceId);
  const previewUrl = useMemo(
    () => (preview.data ? URL.createObjectURL(preview.data) : null),
    [preview.data],
  );
  const { data: customer } = useCustomer(invoice?.customer_id ?? 0);
  const { data: company } = useCompany();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingItem, setEditingItem] = useState<InvoiceItem | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [editingHeader, setEditingHeader] = useState(false);
  const [headerDraft, setHeaderDraft] = useState<Record<string, string>>({});
  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState(false);
  const [sendOpen, setSendOpen] = useState(false);
  const { notify } = useNotification();
  const qc = useQueryClient();
  const navigate = useNavigate();

  useEffect(() => {
    return () => {
      if (previewUrl) URL.revokeObjectURL(previewUrl);
    };
  }, [previewUrl]);

  const handleAddItem = () => { setEditingItem(null); setDialogOpen(true); };
  const handleEditItem = (item: InvoiceItem) => { setEditingItem(item); setDialogOpen(true); };

  const handleDeleteItem = (itemId: number) => {
    if (confirm("Position wirklich löschen?")) deleteItem.mutate({ invoiceId, itemId });
  };

  const handleSaveItem = (item: InvoiceItem) => {
    if (editingItem?.id) {
      updateItem.mutate({ invoiceId, itemId: editingItem.id, item: { description: item.description, quantity: item.quantity, unit_price: item.unit_price } });
    } else {
      addItem.mutate({ invoiceId, item: { description: item.description, quantity: item.quantity, unit_price: item.unit_price } });
    }
    setDialogOpen(false);
  };

  const headerFileInput = useRef<HTMLInputElement>(null);
  const uploadDocument = useUploadDocument();
  const addAttachment = useAddInvoiceAttachment();
  const addFileAsAttachment = (file: File) =>
    uploadDocument.mutate(file, {
      onSuccess: (document) =>
        addAttachment.mutate(
          { invoiceId, documentId: document.id },
          {
            onSuccess: () => notify("success", "Anlage hochgeladen und angehängt"),
            onError: (err: Error) => notify("error", err.message),
          },
        ),
      onError: (err: Error) => notify("error", err.message),
    });

  const sendEmail = useMutation({
    mutationFn: (payload: { message: string; includeAttachments: boolean }) =>
      api.post(`/api/invoices/${invoiceId}/send`, {
        message: payload.message,
        include_attachments: payload.includeAttachments,
      }),
    onSuccess: (data: unknown) => {
      const msg = (data as { message?: string })?.message || "Rechnung gesendet";
      setSendOpen(false);
      notify("success", msg);
      qc.invalidateQueries({ queryKey: ["invoices"] });
      qc.invalidateQueries({ queryKey: ["invoices", invoiceId] });
    },
    onError: (err: Error) => {
      notify("error", err.message);
    },
  });

  const paymentLink = useMutation({
    mutationFn: () => api.post<{ payment_link_url?: string }>(`/api/invoices/${invoiceId}/payment-link`),
    onSuccess: (data) => {
      const url = data?.payment_link_url;
      if (url) {
        window.open(url, "_blank", "noopener");
        notify("success", "Zahlungslink geöffnet");
      } else {
        notify("error", "Stripe nicht konfiguriert");
      }
    },
    onError: (err: Error) => {
      notify("error", err.message);
    },
  });

  const regeneratePdf = useMutation({
    mutationFn: () => api.post<{ invoice_number?: string }>(`/api/invoices/${invoiceId}/regenerate-pdf`),
    onSuccess: (result) => {
      notify("success", `PDF für Rechnung ${result.invoice_number || invoiceId} neu erzeugt`);
      qc.invalidateQueries({ queryKey: ["invoice-preview-pdf", invoiceId] });
    },
    onError: (err: Error) => notify("error", err.message),
  });

  const updateInvoice = useMutation({
    mutationFn: (data: Record<string, string | number>) =>
      api.put(`/api/invoices/${invoiceId}`, data),
    onSuccess: () => {
      notify("success", "Rechnung aktualisiert");
      setEditingHeader(false);
      qc.invalidateQueries({ queryKey: ["invoices"] });
      qc.invalidateQueries({ queryKey: ["invoices", invoiceId] });
      qc.invalidateQueries({ queryKey: ["invoice-preview-pdf", invoiceId] });
    },
    onError: (err: Error) => notify("error", err.message),
  });

  const handleEditHeader = () => {
    setHeaderDraft({
      title: invoice?.title || "Rechnung",
      subject: invoice?.subject || "",
      date: invoice?.date || "",
      delivery_date: invoice?.delivery_date || "",
      recipient_name: invoice?.recipient_name || "",
      recipient_street: invoice?.recipient_street || "",
      recipient_postal_code: invoice?.recipient_postal_code || "",
      recipient_city: invoice?.recipient_city || "",
      // Das Zahlungsziel lässt sich nur im Entwurf ändern; gestellte Rechnungen behalten ihr Datum.
      ...(invoice?.status === "DRAFT" ? { payment_term_days: String(invoice.payment_term_days ?? PAYMENT_TERM_DAYS) } : {}),
    });
    setEditingHeader(true);
  };

  const handleSaveHeader = () => {
    const changes: Record<string, string | number> = {};
    for (const [k, v] of Object.entries(headerDraft)) {
      const current = (invoice as Record<string, unknown>)?.[k] ?? "";
      if (String(v) !== String(current)) changes[k] = k === "payment_term_days" ? Number(v) : String(v);
    }
    if ("payment_term_days" in changes && !isValidPaymentTerm(changes.payment_term_days as number)) {
      notify("error", "Zahlungsziel: eine ganze Zahl von 0 bis 365 Tagen.");
      return;
    }
    if (Object.keys(changes).length === 0) {
      setEditingHeader(false);
      return;
    }
    changes.reason = "Manuelle Bearbeitung";
    updateInvoice.mutate(changes);
  };

  const deleteInvoice = useMutation({
    mutationFn: () => api.delete(`/api/invoices/${invoiceId}`),
    onSuccess: () => {
      notify("success", "Rechnung gelöscht");
      qc.invalidateQueries({ queryKey: ["invoices"] });
      navigate({ to: "/invoices" });
    },
    onError: (err: Error) => notify("error", err.message),
  });

  const handleDeleteInvoice = () => {
    setDeleteConfirmOpen(false);
    deleteInvoice.mutate();
  };

  const handleSend = () => {
    if (!invoice) return;
    if (!customer?.email) {
      notify("error", "Der Kunde hat keine E-Mail-Adresse.");
      return;
    }
    setSendOpen(true);
  };

  if (isLoading) return (
    <div className="flex items-center justify-center py-16">
      <div className="h-5 w-5 animate-spin rounded-full border-2 border-[var(--color-border)] border-t-[var(--color-brand-text)]" />
    </div>
  );

  if (isError || !invoice) return (
    <div className="flex flex-col items-center justify-center py-16">
      <p className="text-sm text-red-600">Rechnung nicht gefunden.</p>
      <Link to="/invoices" className="mt-2 text-xs text-[var(--color-brand-text)] hover:underline">Zurück zur Liste</Link>
    </div>
  );

  const validTransitions = getValidTransitions(invoice.status);
  const isDraft = invoice.status === "DRAFT";
  const needsDeductionReview = !!invoice.is_final_invoice && !invoice.final_breakdown;
  const canEditItems = isDraft && !needsDeductionReview;
  const items = invoice.items || [];
  const banner = needsDeductionReview
    ? { title: "Prüfung erforderlich", message: "Die historischen Abzüge müssen geprüft werden. Bearbeitung, PDF-Neuerstellung und E-Mail-Versand sind bis dahin gesperrt. Das gespeicherte PDF bleibt verfügbar." }
    : getStatusBanner(invoice.status);

  return (
    <div className="animate-fade-in">
      {/* ── Header ── */}
      <PageHeader
        backTo="/invoices"
        backLabel="Rechnungen"
        documentTitle={`${invoice.is_final_invoice ? "Schlussrechnung" : "Rechnung"} ${invoice.nr || invoice.id}`}
        title={<span>{invoice.is_final_invoice ? "Schlussrechnung" : invoice.down_payment_index != null ? "Abschlagsrechnung" : "Rechnung"} {invoice.nr || invoice.id}{invoice.legacy && <span className="ml-2 inline-flex items-center rounded-full bg-[var(--color-amber-100)] px-2.5 py-0.5 text-[10px] font-semibold uppercase tracking-[0.05em] text-[var(--color-amber-700)]">Legacy</span>}</span>}
        subtitle={
          <>
            Erstellt am {germanDate(invoice.date) || "Kein Datum"}
            {invoice.payment_term_days != null && dueDateLabel(invoice.date, invoice.payment_term_days) && (
              <> · Zahlbar bis {dueDateLabel(invoice.date, invoice.payment_term_days)} ({invoice.payment_term_days} Tage)</>
            )}
            {invoice.quote_id != null && (
              <>
                {" · "}
                {invoice.down_payment_index != null && "Abschlagsrechnung · "}
                <Link
                  to="/quotes/$id"
                  params={{ id: String(invoice.quote_id) }}
                  className="text-[var(--color-brand-text)] underline underline-offset-2"
                >
                  Aus Angebot {invoice.quote_nr || `#${invoice.quote_id}`}
                </Link>
              </>
            )}
          </>
        }
actions={
          <>
            <a
              href={`/api/invoices/${invoice.id}/download`}
              className={SECONDARY_BUTTON}
            >
              <Download size={16} />
              PDF herunterladen
            </a>
            <input
              ref={headerFileInput}
              type="file"
              accept=".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"
              className="hidden"
              aria-label="Anlage für die E-Mail auswählen"
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) addFileAsAttachment(file);
              }}
            />
            <button
              type="button"
              onClick={() => headerFileInput.current?.click()}
              disabled={uploadDocument.isPending || addAttachment.isPending}
              className={SECONDARY_BUTTON}
            >
              {uploadDocument.isPending || addAttachment.isPending ? <Loader2 size={16} className="animate-spin" /> : <Paperclip size={16} />}
              Anlage hochladen
              {!!invoice.attachments?.length && (
                <span className="rounded-full bg-[var(--color-surface-container-high)] px-1.5 text-[11px] normal-case tracking-normal text-[var(--color-text-secondary)]">
                  {invoice.attachments.length}
                </span>
              )}
            </button>
            {validTransitions.includes("SENT" as InvoiceStatus) && (
              <button
                type="button"
                onClick={handleSend}
                disabled={sendEmail.isPending || needsDeductionReview}
                className={PRIMARY_BUTTON}
              >
                {sendEmail.isPending ? (
                  <Loader2 size={16} className="animate-spin" />
                ) : (
                  <Send size={16} />
                )}
                {sendEmail.isPending ? "Sende…" : "An Kunde senden"}
              </button>
            )}
            <ActionMenu
              items={[
                { label: "Vorschau", icon: <ExternalLink size={15} />, onSelect: () => setPreviewOpen(true) },
                { label: "Bearbeiten", icon: <Pencil size={15} />, onSelect: handleEditHeader, disabled: editingHeader || needsDeductionReview },
                ...(!isDraft && invoice.status !== "PAID"
                  ? [{ label: "Zahlungslink", icon: <ExternalLink size={15} />, onSelect: () => paymentLink.mutate(), disabled: paymentLink.isPending }]
                  : []),
                {
                  label: "PDF neu erzeugen",
                  icon: <RefreshCw size={15} />,
                  onSelect: () => confirm(`Gespeicherte PDF von Rechnung ${invoice.nr || invoice.id} mit aktuellen Firmendaten ersetzen? Rechnungsnummer und Rechnungsdaten bleiben gleich.`) && regeneratePdf.mutate(),
                  disabled: regeneratePdf.isPending || needsDeductionReview,
                },
                { label: "Löschen", icon: <Trash2 size={15} />, onSelect: () => setDeleteConfirmOpen(true), danger: true },
              ]}
            />
          </>
        }
      />

      {/* ── Inline Edit Form ── */}
      {editingHeader && (
        <div className="bg-white border border-[var(--color-border)] rounded-[var(--radius-xl)] p-[var(--space-lg)] mb-[var(--space-xl)] shadow-sm animate-fade-in">
          <h2 className="text-[20px] font-semibold text-[var(--color-text-heading)] mb-[var(--space-md)]">Bearbeiten</h2>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-[var(--space-md)]">
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Titel</span>
              <input value={headerDraft.title || "Rechnung"} onChange={(e) => setHeaderDraft({...headerDraft, title: e.target.value})} className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Betreff</span>
              <input value={headerDraft.subject || ""} onChange={(e) => setHeaderDraft({...headerDraft, subject: e.target.value})} placeholder="E-Mail-Betreff (optional)" className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Datum</span>
              <input type="date" value={headerDraft.date || ""} onChange={(e) => setHeaderDraft({...headerDraft, date: e.target.value})} className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Lieferdatum</span>
              <input value={headerDraft.delivery_date || ""} onChange={(e) => setHeaderDraft({...headerDraft, delivery_date: e.target.value})} className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
            </label>
            {headerDraft.payment_term_days !== undefined && (
              <label className="flex flex-col gap-1">
                <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Zahlungsziel (Tage)</span>
                <input type="number" inputMode="numeric" min={0} max={365} step={1} value={headerDraft.payment_term_days} onChange={(e) => setHeaderDraft({...headerDraft, payment_term_days: e.target.value})} className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
                <span className="text-[12px] text-[var(--color-text-secondary)]">
                  {dueDateLabel(headerDraft.date || "", Number(headerDraft.payment_term_days)) && isValidPaymentTerm(Number(headerDraft.payment_term_days))
                    ? `Zahlbar bis ${dueDateLabel(headerDraft.date || "", Number(headerDraft.payment_term_days))}`
                    : "Ab Rechnungsdatum, 0 bis 365 Tage."}
                </span>
              </label>
            )}
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Empfänger</span>
              <input value={headerDraft.recipient_name || ""} onChange={(e) => setHeaderDraft({...headerDraft, recipient_name: e.target.value})} className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">Strasse</span>
              <input value={headerDraft.recipient_street || ""} onChange={(e) => setHeaderDraft({...headerDraft, recipient_street: e.target.value})} className="border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[11px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-muted)]">PLZ / Ort</span>
              <div className="flex gap-2">
                <input value={headerDraft.recipient_postal_code || ""} onChange={(e) => setHeaderDraft({...headerDraft, recipient_postal_code: e.target.value})} placeholder="PLZ" className="w-1/3 border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
                <input value={headerDraft.recipient_city || ""} onChange={(e) => setHeaderDraft({...headerDraft, recipient_city: e.target.value})} placeholder="Ort" className="flex-1 border border-[var(--color-border)] rounded-[var(--radius-lg)] px-3 py-2 text-[14px] text-[var(--color-text-primary)]" />
              </div>
            </label>
          </div>
          <div className="flex gap-[var(--space-sm)] mt-[var(--space-md)] pt-[var(--space-md)] border-t border-[var(--color-border)]">
            <button type="button" onClick={handleSaveHeader} disabled={updateInvoice.isPending} className={PRIMARY_BUTTON}>
              {updateInvoice.isPending ? "Speichere…" : "Speichern"}
            </button>
            <button type="button" onClick={() => setEditingHeader(false)} className={SECONDARY_BUTTON}>
              Abbrechen
            </button>
          </div>
        </div>
      )}

      {/* ── Status Timeline Card ── */}
      <div className="bg-white rounded-[var(--radius-xl)] border border-[var(--color-border)] p-[var(--space-lg)] mb-[var(--space-xl)] shadow-sm">
        <h2 className="text-[20px] font-semibold text-[var(--color-text-heading)] mb-[var(--space-md)]">Statusverfolgung</h2>
        <StatusTimeline currentStatus={invoice.status} />

        {banner && (
          <div className="mt-[var(--space-lg)] p-[var(--space-sm)] bg-[var(--color-surface-container-low)] rounded-[var(--radius-lg)] border border-[var(--color-border)] flex items-start gap-3">
            <Info size={18} className="text-[var(--color-brand-text)] mt-0.5 shrink-0" />
            <div>
              <p className="text-[14px] font-semibold text-[var(--color-text-heading)]">{banner.title}</p>
              <p className="text-[14px] text-[var(--color-text-secondary)]">{banner.message}</p>
            </div>
          </div>
        )}
      </div>

      {/* ── Bento Grid: 3 cols ── */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-[var(--space-gutter)]">
        {/* Left 2/3 */}
        <div className="lg:col-span-2 space-y-[var(--space-xl)]">
          <ClientInfoCard
            client={{
              name: invoice.recipient_name || customer?.name || "",
              email: customer?.email,
              strasse: invoice.recipient_street || customer?.recipient_street || customer?.strasse || "",
              plz: invoice.recipient_postal_code || customer?.recipient_postal_code || customer?.plz || "",
              ort: invoice.recipient_city || customer?.recipient_city || customer?.ort || "",
            }}
            dueDate={invoice.delivery_date.replace(/\d{4}-\d{2}-\d{2}/g, germanDate)}
          />

          {/* Line Items */}
          <div className="bg-white rounded-[var(--radius-xl)] border border-[var(--color-border)] shadow-sm overflow-hidden">
            <div className="px-[var(--space-lg)] py-[var(--space-md)] border-b border-[var(--color-border)] flex justify-between items-center">
              <h2 className="text-[20px] font-semibold text-[var(--color-text-heading)]">Positionen</h2>
              {canEditItems && (
                <button
                  type="button"
                  onClick={handleAddItem}
                  className={SECONDARY_BUTTON}
                >
                  + Position
                </button>
              )}
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="bg-[var(--color-surface-container-low)] border-b border-[var(--color-border)]">
                    <th className="py-[var(--space-sm)] px-[var(--space-lg)] text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)]">Beschreibung</th>
                    <th className="py-[var(--space-sm)] px-[var(--space-md)] text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)] text-right">Menge</th>
                    <th className="py-[var(--space-sm)] px-[var(--space-md)] text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)] text-right">Preis</th>
                    <th className="py-[var(--space-sm)] px-[var(--space-lg)] text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)] text-right">Betrag</th>
                    {canEditItems && <th className="w-16 py-[var(--space-sm)]" />}
                  </tr>
                </thead>
                <tbody>
                  {items.length === 0 && (
                    <tr><td colSpan={canEditItems ? 5 : 4} className="px-[var(--space-lg)] py-8 text-center text-[14px] text-[var(--color-text-secondary)]">Keine Positionen</td></tr>
                  )}
                  {items.map((it) => (
                    <tr key={it.id} className="border-b border-[var(--color-border)] hover:bg-[var(--color-surface-bright)] transition-colors group">
                      <td className="py-[var(--space-md)] px-[var(--space-lg)]">
                        <p className="font-semibold text-[var(--color-text-heading)]">{it.description}</p>
                      </td>
                      <td className="py-[var(--space-md)] px-[var(--space-md)] text-right font-mono text-[14px] text-[var(--color-text-primary)]">{it.quantity}</td>
                      <td className="py-[var(--space-md)] px-[var(--space-md)] text-right font-mono text-[14px] text-[var(--color-text-primary)]">{eur(it.unit_price)}</td>
                      <td className="py-[var(--space-md)] px-[var(--space-lg)] text-right font-mono text-[14px] font-bold text-[var(--color-text-primary)]">{eur(it.quantity * it.unit_price)}</td>
                      {canEditItems && (
                        <td className="py-[var(--space-md)] px-2 text-right">
                          <div className="flex items-center justify-end gap-0.5 opacity-0 transition-opacity group-hover:opacity-100">
                            <button type="button" onClick={() => handleEditItem(it)} className="rounded p-1 text-[var(--color-text-muted)] hover:bg-[var(--color-surface-overlay)] hover:text-[var(--color-brand-text)] transition-colors" title="Bearbeiten"><Pencil size={14} /></button>
                            <button type="button" onClick={() => handleDeleteItem(it.id!)} disabled={deleteItem.isPending} className="rounded p-1 text-[var(--color-text-muted)] hover:bg-red-500/10 hover:text-red-500 transition-colors" title="Löschen"><FileText size={14} className="rotate-45" /></button>
                          </div>
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>

        {/* Right 1/3 */}
        <div className="space-y-[var(--space-gutter)]">
          {invoice.final_breakdown ? <FinalBreakdown breakdown={invoice.final_breakdown} /> : invoice.is_final_invoice ? (
            <div role="alert" className="rounded-[var(--radius-xl)] border border-amber-300 bg-amber-50 p-[var(--space-md)] text-sm text-amber-900">
              <strong>Abzüge prüfen</strong><p>Die historischen Abzüge sind nicht verlässlich gespeichert. Das gespeicherte PDF bleibt verfügbar; Bearbeitung, PDF-Neuerstellung und E-Mail-Versand sind bis zur Prüfung gesperrt.</p>
              <p>Gespeicherter Restbetrag: {invoice.total_brutto.toLocaleString("de-DE", { style: "currency", currency: "EUR" })}</p>
            </div>
          ) : <SummaryCard subtotal={invoice.total_brutto} taxRate={19} ustEnabled={!company?.is_small_business} />}

          {/* Status Actions */}
          {validTransitions.length > 0 && (
            <div className="bg-white rounded-[var(--radius-xl)] border border-[var(--color-border)] p-[var(--space-md)] shadow-sm">
              <h3 className="text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)] mb-3">Status ändern</h3>
              <div className="space-y-1.5">
                {validTransitions.map((status) => (
                  <button key={status} type="button" onClick={() => updateStatus.mutate({ id: invoice.id, status })} disabled={updateStatus.isPending}
                    className="flex min-h-[44px] w-full items-center gap-2 rounded-[var(--radius-lg)] border border-[var(--color-border)] bg-white px-3 py-2 text-[12px] font-medium text-[var(--color-text-secondary)] transition-all hover:border-[var(--color-brand-text)]/30 hover:bg-[var(--color-brand-text)]/[0.05] hover:text-[var(--color-brand-text)] disabled:opacity-50">
                    {STATUS_LABELS_FULL[status as InvoiceStatus] || status}
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Payment Link */}
          {invoice.payment_link_url && (
            <div className="bg-white rounded-[var(--radius-xl)] border border-[var(--color-border)] p-[var(--space-md)] shadow-sm">
              <h3 className="text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)] mb-3">Zahlungslink</h3>
              <a href={invoice.payment_link_url} target="_blank" rel="noopener"
                className="flex items-center gap-2 text-[13px] text-[var(--color-brand-text)] hover:underline break-all">
                <ExternalLink size={14} />
                {invoice.payment_link_url}
              </a>
            </div>
          )}

          {/* Anlagen: upload here, they go out with the email */}
          <InvoiceAttachmentsCard
            invoiceId={invoice.id}
            attachments={invoice.attachments ?? []}
          />

          {/* Internal Notes */}
          <div className="bg-[var(--color-surface-bright)] rounded-[var(--radius-xl)] border border-[var(--color-border)] p-[var(--space-md)] shadow-sm">
            <h3 className="text-[12px] font-semibold uppercase tracking-[0.05em] text-[var(--color-text-secondary)] mb-[var(--space-xs)]">Interne Notizen</h3>
            <p className="text-[14px] text-[var(--color-text-primary)]">{"notes" in invoice && typeof invoice.notes === "string" ? (invoice.notes as string) || "Keine Notizen." : "Keine Notizen."}</p>
          </div>
        </div>
      </div>

      <LineItemDialog open={dialogOpen} initial={editingItem ?? undefined} onSave={handleSaveItem} onCancel={() => setDialogOpen(false)} />
      <PdfPreviewModal
        open={previewOpen}
        pdfUrl={previewUrl}
        error={preview.isError}
        refreshing={preview.isFetching}
        onRetry={() => void preview.refetch()}
        invoiceNr={invoice.nr || undefined}
        downloadUrl={`/api/invoices/${invoiceId}/download`}
        onClose={() => setPreviewOpen(false)}
      />

      <SendInvoiceSheet
        open={sendOpen}
        recipientName={invoice.recipient_name || customer?.name || ""}
        recipientEmail={customer?.email}
        attachmentCount={invoice.attachments?.length ?? 0}
        uploading={uploadDocument.isPending || addAttachment.isPending}
        onAddFile={addFileAsAttachment}
        pending={sendEmail.isPending}
        onSend={(message, includeAttachments) => sendEmail.mutate({ message, includeAttachments })}
        onCancel={() => setSendOpen(false)}
      />

      <ConfirmDialog
        open={deleteConfirmOpen}
        title="Rechnung löschen?"
        message={`Rechnung #${invoice.nr || invoice.id} wird endgültig gelöscht. Diese Aktion kann nicht rückgängig gemacht werden.`}
        confirmLabel={deleteInvoice.isPending ? "Lösche…" : "Endgültig löschen"}
        destructive
        pending={deleteInvoice.isPending}
        onConfirm={handleDeleteInvoice}
        onCancel={() => setDeleteConfirmOpen(false)}
      />
    </div>
  );
}

const STATUS_LABELS_FULL: Record<string, string> = {
  DRAFT: "Entwurf", OPEN: "Als gestellt markieren", SENT: "Gesendet", PAID: "Bezahlt", FINALIZED: "Als gestellt markieren", CANCELLED: "Storniert",
};

function getValidTransitions(current: InvoiceStatus): InvoiceStatus[] {
  const t: Record<InvoiceStatus, InvoiceStatus[]> = { DRAFT: ["OPEN","CANCELLED"], OPEN: ["SENT","PAID","CANCELLED"], SENT: ["PAID","CANCELLED"], PAID: [], FINALIZED: [], CANCELLED: [], ACCEPTED: [], REJECTED: [] };
  return t[current] || [];
}

function getStatusBanner(status: string): { title: string; message: string } | null {
  const banners: Record<string, { title: string; message: string }> = {
    DRAFT: { title: "Entwurf", message: "Diese Rechnung ist ein Entwurf. Stellen Sie sie, um sie an den Kunden zu senden." },
    OPEN: { title: "Aktion erforderlich", message: "Diese Rechnung ist gestellt und bereit, an den Kunden gesendet zu werden." },
    FINALIZED: { title: "Aktion erforderlich", message: "Diese Rechnung ist gestellt und bereit, an den Kunden gesendet zu werden." },
    SENT: { title: "Warten auf Zahlung", message: "Die Rechnung wurde an den Kunden gesendet. Zahlung steht aus." },
    PAID: { title: "Bezahlt", message: "Diese Rechnung wurde vollständig beglichen." },
    CANCELLED: { title: "Storniert", message: "Diese Rechnung wurde storniert und ist nicht mehr aktiv." },
  };
  return banners[status] || null;
}
