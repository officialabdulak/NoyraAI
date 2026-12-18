import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Noyra | Gas Receipt",
  description: "A secure receipt for your completed Noyra Gas purchase.",
  robots: { index: false, follow: false },
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
