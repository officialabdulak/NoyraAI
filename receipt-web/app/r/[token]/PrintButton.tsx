"use client";

export default function PrintButton() {
  return (
    <div className="receipt-actions">
      <button className="download-receipt" onClick={() => window.print()} type="button">
        <svg aria-hidden="true" viewBox="0 0 20 20" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
          <path d="M10 2.5v9m0 0 3.5-3.5M10 11.5 6.5 8M4 13.5v3a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1v-3"/>
        </svg>
        Download Receipt
      </button>
      <p>Use “Save as PDF” in the print dialog to keep a digital copy.</p>
    </div>
  );
}
