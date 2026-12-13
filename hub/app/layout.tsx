// SPDX-License-Identifier: Apache-2.0
import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";
import "./shell.css";
import { Navigation } from "./navigation";

export const metadata: Metadata = {
  title: { default: "Mendari Agent Hub", template: "%s · Mendari Agent Hub" },
  description:
    "Browse signed healthcare AI agents, check publisher claims and explore evaluation results and site evidence.",
};

function BrandMark() {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 36 36" width="36" height="36" aria-hidden="true">
      <path fill="#008379" d="M12 2h7a5 5 0 0 1 5 5v5H12V2Zm12 10h10v7a5 5 0 0 1-5 5h-5V12Z"/>
      <path fill="#11b6a0" d="M24 34h-7a5 5 0 0 1-5-5v-5h12v10ZM12 24H2v-7a5 5 0 0 1 5-5h5v12Z"/>
      <path fill="#00645e" d="m12 12 12 12V12Z"/>
    </svg>
  );
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <head>
        <link rel="preload" as="font" href="/fonts/public-sans.woff2" type="font/woff2" crossOrigin="anonymous" />
      </head>
      <body>
        <a className="skip-link" href="#content">Skip to content</a>
        {/* The notice (src/mendari/notices.py NOTICE; tests/test_notice.py holds them equal). */}
        <p className="preview-notice" role="note">Research preview. Not a medical device. Not for emergencies: patients should call 911.</p>
        <header className="topbar">
          <div className="wrap topbar-inner">
            <Link href="/" className="brand">
              <BrandMark />
              <span className="brand-wordmark">Mendari</span>
              <span className="brand-sub">Agent Hub</span>
            </Link>
            <Navigation />
          </div>
        </header>
        <main id="content" tabIndex={-1} className="site-main">{children}</main>
        <footer className="site-footer">
          <div className="wrap foot-inner">
            <span>Apache-2.0 · Research preview · Synthetic data only</span>
            <nav aria-label="Registry">
              <Link href="/">Browse agents</Link>
              <Link href="/publishers/mendari">Starter demos</Link>
              <a href="https://mendari.co" rel="noopener noreferrer">mendari.co ↗</a>
            </nav>
          </div>
        </footer>
      </body>
    </html>
  );
}
