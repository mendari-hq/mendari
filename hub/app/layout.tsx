// SPDX-License-Identifier: Apache-2.0
import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";
import "./shell.css";
import "./forms.css";
import { Navigation } from "./navigation";

export const metadata: Metadata = {
  title: { default: "Mendari Agent Hub", template: "%s · Mendari Agent Hub" },
  description:
    "Browse signed healthcare AI agents, check publisher claims and explore evaluation results and site evidence.",
};

function Brand() {
  return (
    <Link href="/" className="brand" aria-label="Mendari home">
      <svg width="34" height="34" viewBox="0 0 36 36" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">
        <g transform="translate(18 18) rotate(30)">
          <rect x="-16" y="-6.3" width="32" height="8" rx="4" fill="#159776" transform="rotate(-90) translate(0 -8)"/>
          <rect x="-18" y="-4" width="36" height="8" rx="4" fill="#087359" transform="rotate(-90)"/>
          <rect x="-16" y="-1.7" width="32" height="8" rx="4" fill="#19ad88" transform="rotate(-90) translate(0 8)"/>
        </g>
      </svg>
      Mendari
    </Link>
  );
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  // The local website preview can link back to this build. Public builds keep the canonical URL.
  const previewPort = Number(process.env.MENDARI_SITE_PREVIEW_PORT);
  const website = Number.isInteger(previewPort) && previewPort > 0 && previewPort <= 65535
    ? `http://127.0.0.1:${previewPort}/` : "https://mendari.co";
  const notice = <p className="preview-notice" role="note">Research preview. Not a medical device. Not for emergencies: patients should call 911.</p>;
  return (
    <html lang="en">
      <head>
        <link rel="preload" as="font" href="/fonts/public-sans.woff2" type="font/woff2" crossOrigin="anonymous" />
      </head>
      <body>
        <a className="skip-link" href="#content">Skip to content</a>
        <Navigation website={website} brand={<Brand />} notice={notice} />
        {/* Keep the research notice verbatim across layouts. */}
        {notice}
        <main id="content" tabIndex={-1} className="site-main">{children}</main>
        <footer className="site-footer">
          <div className="wrap foot-inner">
            <span>Mendari Agent Hub · Apache-2.0</span>
            <nav aria-label="Registry">
              <Link href="/">Browse agents</Link>
              <Link href="/publishers/mendari">Mendari releases</Link>
              <a href={website} rel="noopener noreferrer">mendari.co ↗</a>
            </nav>
          </div>
        </footer>
      </body>
    </html>
  );
}
