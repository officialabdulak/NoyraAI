import Link from "next/link";

export default function Home() {
  return (
    <main className="shell">
      <div className="brand"><span className="brand-mark">N</span><span>NOYRA</span></div>
      <section className="empty-card">
        <div className="eyebrow">GAS RECEIPTS</div>
        <h1>Your transactions,<br /><span>beautifully recorded.</span></h1>
        <p>Open the private receipt link sent to you by the Noyra Telegram bot to view a completed Gas purchase.</p>
        <Link className="back-link" href="https://t.me/NoyraAIBot">Open Noyra on Telegram ↗</Link>
      </section>
      <footer>SECURE TRANSACTION RECORDS <span>·</span> NOYRA</footer>
    </main>
  );
}
