import { notFound } from "next/navigation";
import PrintButton from "./PrintButton";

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
    cache: "no-store", headers: { accept: "application/json" },
  }).catch(() => null);
  if (!response || response.status === 404) notFound();
  if (!response.ok) throw new Error("Receipt service is temporarily unavailable.");
  const payload = await response.json();
  const receipt: Receipt | undefined = payload?.receipt;
  if (!payload?.ok || !receipt) notFound();

  const brandingResponse = await fetch(`${apiBase}/gas/receipts/branding`, { cache: "no-store" }).catch(() => null);
  const brandingPayload = brandingResponse?.ok ? await brandingResponse.json().catch(() => null) : null;
  const logoDataUrl = typeof brandingPayload?.logo_data_url === "string" ? brandingPayload.logo_data_url : "";
  const key = receipt.network.toLowerCase();
  const networkBrand = key.includes("ethereum") ? {name:"Ethereum",slug:"ethereum"} : key.includes("base") ? {name:"Base",slug:"base"} : key.includes("arbitrum") ? {name:"Arbitrum",slug:"arbitrum"} : key.includes("optimism") ? {name:"Optimism",slug:"optimism"} : key.includes("polygon") ? {name:"Polygon",slug:"polygon"} : key.includes("bnb") || key.includes("binance") ? {name:"BNB Chain",slug:"smartchain"} : key.includes("avalanche") ? {name:"Avalanche",slug:"avalanchec"} : key.includes("solana") ? {name:"Solana",slug:"solana"} : key.includes("ton") ? {name:"TON",slug:"ton"} : {name:receipt.network,slug:""};
  const networkLogo = networkBrand.slug ? `https://raw.githubusercontent.com/trustwallet/assets/master/blockchains/${networkBrand.slug}/info/logo.png` : "";
  const date = new Date(receipt.completed_at);
  const dateLabel = new Intl.DateTimeFormat("en-US", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }).format(date) + " UTC";

  return (
    <main className="receipt-screen">
      <article className="ticket" id="gas-receipt">
        <header className="ticket-brands">
          <div className="brand-left">
            {logoDataUrl ? <img className="noyra-logo" src={logoDataUrl} alt="Noyra AI logo" /> : <span className="noyra-fallback">N</span>}
            <strong>Noyra AI</strong>
          </div>
          <div className="brand-right">
            {networkLogo ? <img src={networkLogo} alt="" /> : <span className="network-fallback">{networkBrand.name.slice(0,1)}</span>}
            <strong>{networkBrand.name}</strong>
          </div>
        </header>

        <section className="ticket-summary">
          <div className="amount">{amount(receipt.native_amount, receipt.asset)}</div>
          <div className="ticket-date">{dateLabel}</div>
          <div className="ticket-type">GAS PURCHASE RECEIPT{receipt.test_only ? " · TESTNET" : ""}</div>
        </section>

        <section className="ticket-details">
          <div className="ticket-field"><span>Type</span><strong>Native Gas Purchase</strong></div>
          <div className="ticket-field"><span>Status</span><strong>Completed</strong></div>
          <div className="ticket-field"><span>Delivered</span><strong>{amount(receipt.native_amount, receipt.asset)}</strong></div>
          <div className="ticket-field"><span>Network</span><strong>{networkBrand.name}</strong></div>
          <div className="ticket-field"><span>Recipient's Wallet</span><strong className="mono">{receipt.destination_address}</strong></div>
          {receipt.actual_network_fee_native ? <div className="ticket-field"><span>Actual Network Fee</span><strong>{amount(receipt.actual_network_fee_native, receipt.asset)}</strong></div> : null}
          <div className="ticket-field"><span>Requested Gas</span><strong>{money(receipt.requested_usd)}</strong></div>
          <div className="ticket-field"><span>Service Fee</span><strong>{money(receipt.service_fee_usd)}</strong></div>
          <div className="ticket-field"><span>Network Fee (USD)</span><strong>{money(receipt.network_fee_usd)}</strong></div>
          <div className="ticket-field"><span>Total Debited</span><strong>{money(receipt.total_debited_usd)} USD</strong></div>
          <div className="ticket-field"><span>Available Gas Balance</span><strong>{money(receipt.available_balance_usd)} USD</strong></div>
          {receipt.tx_hash ? <div className="ticket-field ticket-hash"><span>Transaction Hash</span><strong className="mono">{receipt.tx_hash}</strong></div> : null}
          <div className="ticket-field"><span>Receipt Date</span><strong>{dateLabel}</strong></div>
        </section>
        <div className="ticket-bottom">
          {receipt.tx_url ? <a href={receipt.tx_url} target="_blank" rel="noreferrer">View on block explorer</a> : <span>Verified Noyra AI transaction record</span>}
        </div>
      </article>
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
