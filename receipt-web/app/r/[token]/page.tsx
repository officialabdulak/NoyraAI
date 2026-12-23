import { notFound } from "next/navigation";
import PrintButton from "./PrintButton";

export const dynamic = "force-dynamic";
export const revalidate = 0;
export const fetchCache = "force-no-store";

type Receipt = {
  asset: string; network: string; destination_address: string; native_amount: string;
  requested_usd: string; service_fee_usd: string; network_fee_usd: string;
  actual_network_fee_native: string | null; total_debited_usd: string;
  available_balance_usd: string; tx_hash: string; tx_url: string;
  test_only: boolean; completed_at: string;
};

function money(value: string) {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Number(value));
}
function amount(value: string, asset: string) {
  return `${Number(value).toLocaleString("en-US", { maximumFractionDigits: 12 })} ${asset}`;
}

export default async function ReceiptPage({ params }: { params: Promise<{ token: string }> }) {
  const { token } = await params;
  if (!/^[A-Za-z0-9_-]{32,128}$/.test(token)) notFound();
  const apiBase = process.env.NOYRA_API_BASE_URL?.replace(/\/$/, "");
  if (!apiBase) throw new Error("Receipt API is not configured.");
  const response = await fetch(`${apiBase}/gas/receipts/${encodeURIComponent(token)}`, {
    cache: "no-store", headers: { accept: "application/json", "Cache-Control": "no-cache" },
  }).catch(() => null);
  if (!response || response.status === 404) notFound();
  if (!response.ok) throw new Error("Receipt service is temporarily unavailable.");
  const payload = await response.json();
  const receipt: Receipt | undefined = payload?.receipt;
  if (!payload?.ok || !receipt) notFound();

  const brandingResponse = await fetch(`${apiBase}/gas/receipts/branding?v=${Date.now()}`, {
    cache: "no-store", headers: { "Cache-Control": "no-cache", Pragma: "no-cache" },
  }).catch(() => null);
  const brandingPayload = brandingResponse?.ok ? await brandingResponse.json().catch(() => null) : null;
  const logoDataUrl = typeof brandingPayload?.logo_data_url === "string" ? brandingPayload.logo_data_url : "";
  const key = receipt.network.toLowerCase();
  const networkBrand = key.includes("ethereum") ? {name:"Ethereum",slug:"ethereum"} : key.includes("base") ? {name:"Base",slug:"base"} : key.includes("arbitrum") ? {name:"Arbitrum",slug:"arbitrum"} : key.includes("optimism") ? {name:"Optimism",slug:"optimism"} : key.includes("polygon") ? {name:"Polygon",slug:"polygon"} : key.includes("bnb") || key.includes("binance") ? {name:"BNB Chain",slug:"smartchain"} : key.includes("avalanche") ? {name:"Avalanche",slug:"avalanchec"} : key.includes("solana") ? {name:"Solana",slug:"solana"} : key.includes("ton") ? {name:"TON",slug:"ton"} : {name:receipt.network,slug:""};
  const networkLogo = networkBrand.slug ? `https://raw.githubusercontent.com/trustwallet/assets/master/blockchains/${networkBrand.slug}/info/logo.png` : "";
  const date = new Date(receipt.completed_at);
  const dateLabel = new Intl.DateTimeFormat("en-US", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }).format(date) + " UTC";
  const delivered = amount(receipt.native_amount, receipt.asset);

  return (
    <main className="receipt-page">
      <div className="page-shell">
        <header className="page-brand">
          <div className="brand-lockup">
            {logoDataUrl ? <img className="brand-logo" src={logoDataUrl} alt="Noyra AI" /> : <span className="brand-logo-fallback">N</span>}
            <div><strong>NOYRA</strong><span>PAYMENTS &amp; DIGITAL SERVICES</span></div>
          </div>
          <span className="secure-label">SECURE RECEIPT</span>
        </header>

        <section className="payment-heading">
          <div className="success-mark" aria-label="Payment complete">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.3 4.2L19 7"/></svg>
          </div>
          <p className="eyebrow">PAYMENT COMPLETE{receipt.test_only ? " · TESTNET" : ""}</p>
          <h1>Gas Delivered</h1>
          <p className="delivered-amount">{delivered}</p>
          <p className="completed-date">{dateLabel}</p>
        </section>

        <article className="receipt-card" id="gas-receipt">
          <div className="receipt-card-head">
            <div><span className="eyebrow">NOYRA</span><h2>Transaction Receipt</h2></div>
            <div className="network-pill">
              {networkLogo ? <img src={networkLogo} alt="" /> : <span className="network-letter">{networkBrand.name.slice(0,1)}</span>}
              <strong>{networkBrand.name}</strong>
            </div>
          </div>

          <div className="receipt-status-row">
            <span>Transaction status</span><strong><i/> Completed</strong>
          </div>

          <section className="receipt-section">
            <h3>TRANSACTION DETAILS</h3>
            <div className="receipt-row"><span>Gas delivered</span><strong>{delivered}</strong></div>
            <div className="receipt-row"><span>Network</span><strong>{networkBrand.name}</strong></div>
            <div className="receipt-row"><span>Recipient wallet</span><strong className="mono">{receipt.destination_address}</strong></div>
            {receipt.actual_network_fee_native ? <div className="receipt-row"><span>Actual network fee</span><strong>{amount(receipt.actual_network_fee_native, receipt.asset)}</strong></div> : null}
          </section>

          <section className="receipt-section payment-breakdown">
            <h3>PAYMENT SUMMARY</h3>
            <div className="receipt-row"><span>Requested Gas</span><strong>{money(receipt.requested_usd)}</strong></div>
            <div className="receipt-row"><span>Service fee</span><strong>{money(receipt.service_fee_usd)}</strong></div>
            <div className="receipt-row"><span>Network fee</span><strong>{money(receipt.network_fee_usd)}</strong></div>
            <div className="receipt-row total-row"><span>Total debited</span><strong>{money(receipt.total_debited_usd)}</strong></div>
            <div className="receipt-row"><span>Remaining Gas balance</span><strong>{money(receipt.available_balance_usd)}</strong></div>
          </section>

          {receipt.tx_hash ? <section className="receipt-section transaction-reference">
            <h3>TRANSACTION REFERENCE</h3>
            <div className="hash-value mono">{receipt.tx_hash}</div>
            {receipt.tx_url ? <a className="explorer-link" href={receipt.tx_url} target="_blank" rel="noreferrer">View transaction on explorer <span>↗</span></a> : null}
          </section> : null}

          <footer className="receipt-card-footer">
            <span>Receipt generated by Noyra AI</span>
            <span>Keep this receipt for your records.</span>
          </footer>
        </article>

        <PrintButton />
        <p className="page-footnote">This is a digital confirmation of your completed Noyra Gas purchase.</p>
      </div>
    </main>
  );
}
