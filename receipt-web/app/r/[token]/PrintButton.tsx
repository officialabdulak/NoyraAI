"use client";

import { useState } from "react";

type ReceiptShare = {
  logo: string; network: string; asset: string; delivered: string; date: string;
  status: string; recipient: string; actualFee: string; requested: string;
  serviceFee: string; networkFee: string; total: string; balance: string;
  hash: string; testnet: boolean;
};

function xml(value: string) {
  return value.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&apos;");
}

export default function PrintButton({ receipt }: { receipt: ReceiptShare }) {
  const [sharing, setSharing] = useState(false);
  async function shareImage() {
    setSharing(true);
    try {
      const rows = [
        ["Type","Native Gas Purchase"],["Status",receipt.status],["Delivered",receipt.delivered],
        ["Network",receipt.network],["Recipient Wallet",receipt.recipient],
        ...(receipt.actualFee ? [["Actual Network Fee",receipt.actualFee]] : []),
        ["Requested Gas",receipt.requested],["Service Fee",receipt.serviceFee],
        ["Network Fee (USD)",receipt.networkFee],["Total Debited",receipt.total+" USD"],
        ["Available Gas Balance",receipt.balance+" USD"],
        ...(receipt.hash ? [["Transaction Hash",receipt.hash]] : []),["Receipt Date",receipt.date],
      ];
      const width=900, rowHeight=68, top=250, height=top+rows.length*rowHeight+90;
      const fields=rows.map(([label,value],i)=>`<g><text x="58" y="${top+i*rowHeight}" fill="#777" font-size="24">${xml(label)}</text><text x="842" y="${top+i*rowHeight}" fill="#111" font-size="24" text-anchor="end">${xml(value)}</text><path d="M58 ${top+i*rowHeight+24} H842" stroke="#bbb" stroke-dasharray="7 9"/></g>`).join("");
      const logo=receipt.logo ? `<rect x="48" y="28" width="96" height="96" rx="20" fill="#090909" stroke="#292929" stroke-width="2"/><image href="${receipt.logo}" x="58" y="38" width="76" height="76" preserveAspectRatio="xMidYMid meet"/>` : `<rect x="48" y="28" width="96" height="96" rx="20" fill="#090909" stroke="#292929" stroke-width="2"/><rect x="58" y="38" width="76" height="76" rx="14" fill="#111"/><text x="96" y="91" fill="#fff" text-anchor="middle" font-size="48" font-weight="bold">N</text>`;
      const svg=`<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}"><rect width="100%" height="100%" fill="#f7f7f7"/>${logo}<text x="150" y="83" fill="#111" font-size="35" font-weight="bold">Noyra AI</text><text x="842" y="83" fill="#111" text-anchor="end" font-size="29" font-weight="bold">${xml(receipt.network)}</text><path d="M58 142 H842" stroke="#111" stroke-width="3"/><text x="450" y="205" text-anchor="middle" font-size="48" font-weight="bold" fill="#111">${xml(receipt.delivered)}</text><text x="450" y="237" text-anchor="middle" font-size="20" fill="#666">${xml(receipt.date)}</text>${fields}<text x="450" y="${height-28}" text-anchor="middle" font-size="18" fill="#777">NOYRA AI · SECURE TRANSACTION RECORD</text></svg>`;
      const svgBlob=new Blob([svg],{type:"image/svg+xml;charset=utf-8"});
      const url=URL.createObjectURL(svgBlob);
      try {
        const img=new Image(); img.src=url; await img.decode();
        const canvas=document.createElement("canvas"); canvas.width=width*2; canvas.height=height*2;
        const ctx=canvas.getContext("2d"); if(!ctx) throw new Error("Image export is unavailable.");
        ctx.scale(2,2); ctx.drawImage(img,0,0,width,height);
        const blob=await new Promise<Blob>((resolve,reject)=>canvas.toBlob(b=>b?resolve(b):reject(new Error("Could not create image.")),"image/png"));
        const file=new File([blob],"noyra-gas-receipt.png",{type:"image/png"});
        if(navigator.share && navigator.canShare?.({files:[file]})) await navigator.share({files:[file],title:"Noyra AI Gas Receipt"});
        else { const link=document.createElement("a"); link.href=URL.createObjectURL(blob); link.download=file.name; link.click(); URL.revokeObjectURL(link.href); }
      } finally { URL.revokeObjectURL(url); }
    } catch(error) {
      if(error instanceof Error && error.name!=="AbortError") window.alert("Could not share the receipt image. Please try again.");
    } finally { setSharing(false); }
  }
  return <div className="receipt-actions">
    <button className="receipt-action" onClick={shareImage} disabled={sharing} type="button">
      <svg aria-hidden="true" viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="3" width="14" height="14" rx="2"/><circle cx="7" cy="7" r="1.2"/><path d="m4 14 4-4 3 3 2-2 3 3"/></svg>
      {sharing?"Preparing…":"Share image"}
    </button>
    <button className="receipt-action secondary" onClick={()=>window.print()} type="button">
      <svg aria-hidden="true" viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d="M5 2.5h7l3 3V17a.5.5 0 0 1-.5.5h-9A.5.5 0 0 1 5 17z"/><path d="M12 2.5V6h3M7.5 10h5M7.5 13h5"/></svg>
      Share PDF
    </button>
  </div>;
}
