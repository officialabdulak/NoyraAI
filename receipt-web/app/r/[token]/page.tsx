import Link from "next/link";
import { notFound } from "next/navigation";

type Receipt = {
  asset: string;
  network: string;
  destination_address: string;
  native_amount: string;
  requested_usd: string;
  service_fee_usd: string;
  network_fee_usd: string;
  actual_network_fee_native: string | null;
  total_debited_usd: string;
  available_balance_usd: string;
  tx_hash: string;
  tx_url: string;
  test_only: boolean;
  completed_at: string;
};

function money(value: string) {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Number(value));
}

function amount(value: string, asset: string) {
  return `${Number(value).toLocaleString("en-US", { maximumFractionDigits: 12 })} ${asset}`;
}

function short(value: string) {
  if (!value) return "—";
  return value.length > 24 ? `${value.slice(0, 12)}…${value.slice(-8)}` : value;
}

export default async function ReceiptPage({ params }: { params: Promise<{ token: string }> }) {
  const { token } = await params;
  if (!/^[A-Za-z0-9_-]{32,128}$/.test(token)) notFound();

  const apiBase = process.env.NOYRA_API_BASE_URL?.replace(/\/$/, "");
  if (!apiBase) throw new Error("Receipt API is not configured.");
  const response = await fetch(`${apiBase}/gas/receipts/${encodeURIComponent(token)}`, {
    cache: "no-store",
    headers: { accept: "application/json" },
  }).catch(() => null);

  if (!response || response.status === 404) notFound();
  if (!response.ok) throw new Error("Receipt service is temporarily unavailable.");
  const payload = await response.json();
  const receipt: Receipt | undefined = payload?.receipt;
  if (!payload?.ok || !receipt) notFound();

  const date = new Date(receipt.completed_at);
  const dateLabel = new Intl.DateTimeFormat("en-US", {
    dateStyle: "long", timeStyle: "short", timeZone: "UTC",
  }).format(date) + " UTC";

  return (
    <main className="shell">
      <div className="brand"><span className="brand-mark">N</span><span>NOYRA</span><span className="brand-tail">GAS RECEIPT</span></div>
      <article className="receipt">
        <div className="receipt-top">
          <div className="success-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 4.2 4.2L19 6.5" /></svg></div>
          <div className="eyebrow">PAYMENT CONFIRMED</div>
          <h1>Gas delivered<span>.</span></h1>
          <p className="muted">Your transaction has been completed successfully.</p>
          <div className="amount">{amount(receipt.native_amount, receipt.asset)}</div>
          <div className="network-pill">{receipt.network}{receipt.test_only ? " · TESTNET" : ""}</div>
        </div>

        <div className="receipt-body">
          <div className="section-heading"><span>TRANSACTION DETAILS</span><span className="verified"><i /> VERIFIED</span></div>
          <div className="detail-row"><span>Asset delivered</span><strong>{receipt.asset}</strong></div>
          <div className="detail-row"><span>Network</span><strong>{receipt.network}</strong></div>
          <div className="detail-row stacked"><span>Recipient wallet</span><strong className="mono">{short(receipt.destination_address)}</strong></div>
          {receipt.tx_hash && <div className="detail-row stacked"><span>Transaction hash</span><strong className="mono">{short(receipt.tx_hash)}</strong></div>}
          <div className="detail-row"><span>Requested Gas</span><strong>{money(receipt.requested_usd)}</strong></div>
          <div className="detail-row"><span>Service fee</span><strong>{money(receipt.service_fee_usd)}</strong></div>
          <div className="detail-row"><span>Network fee</span><strong>{money(receipt.network_fee_usd)}</strong></div>
          <div className="total-row"><span>Total debited</span><strong>{money(receipt.total_debited_usd)}</strong></div>
          <div className="balance-row"><span>Available Gas balance</span><strong>{money(receipt.available_balance_usd)}</strong></div>
          <div className="date-row"><span>Completed</span><strong>{dateLabel}</strong></div>
        </div>

        <div className="receipt-actions">
          {receipt.tx_url ? <a className="primary-action" href={receipt.tx_url} target="_blank" rel="noreferrer">View on block explorer <span>↗</span></a> : null}
          <button className="secondary-action" onClick={undefined} type="button" data-print="true">Print / Save PDF</button>
        </div>
        <div className="receipt-foot">This receipt was issued by Noyra. Keep this link private.</div>
      </article>
      <footer>SECURE TRANSACTION RECORDS <span>·</span> NOYRA</footer>
    </main>
  );
}
