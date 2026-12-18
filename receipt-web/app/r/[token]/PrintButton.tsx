"use client";

export default function PrintButton() {
  return (
    <button className="secondary-action" onClick={() => window.print()} type="button">
      Print / Save PDF
    </button>
  );
}
