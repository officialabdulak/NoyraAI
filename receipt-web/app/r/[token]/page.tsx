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

  // The cache-buster ensures an updated admin logo is picked up even on an older receipt URL.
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

  return (
    <main className="receipt-screen">
      <div className="printer-slot" aria-hidden="true" />
      <div className="ticket-feed">
        <div className="ticket-feed-inner">
          <article className="ticket" id="gas-receipt">
        <header className="ticket-brands">
          <div className="brand-left">
            <span className="noyra-logo-card">{logoDataUrl ? <img key={logoDataUrl} className="noyra-logo" src={logoDataUrl} alt="Noyra AI logo" /> : <span className="noyra-fallback">N</span>}</span>
            <div className="brand-copy"><strong>Noyra AI</strong><span>PAYMENTS &amp; DIGITAL SERVICES</span></div>
          </div>
          <div className="brand-right">
            {networkLogo ? <img src={networkLogo} alt="" /> : <span className="network-fallback">{networkBrand.name.slice(0,1)}</span>}
            <strong>{networkBrand.name}</strong>
          </div>
        </header>

        <section className="ticket-summary">
          <div className="summary-eyebrow">YOU RECEIVED</div>
          <div className="amount">{amount(receipt.native_amount, receipt.asset)}</div>
          <div className="ticket-date">{dateLabel}</div>
          <div className="ticket-type">GAS PURCHASE RECEIPT{receipt.test_only ? " · TESTNET" : ""}</div>
        </section>

        <section className="ticket-details">
          <div className="detail-section-title">TRANSACTION DETAILS</div>
          <div className="ticket-field"><span>Type</span><strong>Native Gas Purchase</strong></div>
          <div className="ticket-field"><span>Status</span><strong className="status-complete">Completed</strong></div>
          <div className="ticket-field"><span>Delivered</span><strong>{amount(receipt.native_amount, receipt.asset)}</strong></div>
          <div className="ticket-field"><span>Network</span><strong>{networkBrand.name}</strong></div>
          <div className="ticket-field"><span>Recipient's Wallet</span><strong className="mono">{receipt.destination_address}</strong></div>
          {receipt.actual_network_fee_native ? <div className="ticket-field"><span>Actual Network Fee</span><strong>{amount(receipt.actual_network_fee_native, receipt.asset)}</strong></div> : null}
          <div className="detail-section-title financial-title">PAYMENT SUMMARY</div>
          <div className="ticket-field"><span>Requested Gas</span><strong>{money(receipt.requested_usd)}</strong></div>
          <div className="ticket-field"><span>Service Fee</span><strong>{money(receipt.service_fee_usd)}</strong></div>
          <div className="ticket-field"><span>Network Fee (USD)</span><strong>{money(receipt.network_fee_usd)}</strong></div>
          <div className="ticket-field ticket-total"><span>Total Debited</span><strong>{money(receipt.total_debited_usd)} USD</strong></div>
          <div className="ticket-field"><span>Available Gas Balance</span><strong>{money(receipt.available_balance_usd)} USD</strong></div>
          {receipt.tx_hash ? <div className="ticket-field ticket-hash"><span>Transaction Hash</span><strong className="mono">{receipt.tx_hash}</strong></div> : null}
          <div className="ticket-field"><span>Receipt Date</span><strong>{dateLabel}</strong></div>
        </section>
        <div className="ticket-bottom">
          {receipt.tx_url ? <a href={receipt.tx_url} target="_blank" rel="noreferrer">View on block explorer</a> : <span>Verified Noyra AI transaction record</span>}
          <p>THANK YOU FOR USING NOYRA AI</p>
          <small>Keep this receipt for your records.</small>
        </div>
          </article>
        </div>
      </div>
      <PrintButton receipt={{
        logo: logoDataUrl, network: networkBrand.name, asset: receipt.asset,
        delivered: amount(receipt.native_amount, receipt.asset), date: dateLabel,
        status: "Completed", recipient: receipt.destination_address,
        actualFee: receipt.actual_network_fee_native ? amount(receipt.actual_network_fee_native, receipt.asset) : "",
        requested: money(receipt.requested_usd), serviceFee: money(receipt.service_fee_usd),
        networkFee: money(receipt.network_fee_usd), total: money(receipt.total_debited_usd),
        balance: money(receipt.available_balance_usd), hash: receipt.tx_hash,
        testnet: receipt.test_only,
      }} />
    </main>
  );
}
