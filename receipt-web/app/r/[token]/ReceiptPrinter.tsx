"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

export default function ReceiptPrinter({ children }: { children: ReactNode }) {
  const contentRef = useRef<HTMLDivElement>(null);
  const [paperHeight, setPaperHeight] = useState(0);

  useEffect(() => {
    const content = contentRef.current;
    if (!content) return;

    const measure = () => setPaperHeight(content.scrollHeight);
    measure();

    const observer = new ResizeObserver(measure);
    observer.observe(content);
    return () => observer.disconnect();
  }, []);

  return (
    <>
      <div className="ticket-feed" style={{ height: paperHeight }}>
        <div className="ticket-feed-inner" ref={contentRef}>
          {children}
        </div>
      </div>
      <div className="printer-slot" aria-hidden="true" />
    </>
  );
}
