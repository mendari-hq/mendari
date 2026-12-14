// SPDX-License-Identifier: Apache-2.0
// Local preview only. Serve the redesigned site with the repository's unchanged
// legal pages and fonts. Point public Hub links at the new local client if given.
import { readFileSync } from "node:fs";
import { createServer } from "node:http";

const port = Number(process.argv[2]);
const hubPort = process.argv[3] ? Number(process.argv[3]) : undefined;
for (const n of [port, hubPort]) {
  if (n !== undefined && !(Number.isInteger(n) && n > 0 && n <= 65535)) throw Error("Choose a free port");
}
const site = new URL("../docs/redesign/mendari-co/", import.meta.url);
const base = new URL("../../web/", import.meta.url);
const files = new Set(["index.html", "favicon.svg", "style.css", "orbit.svg"]);
const pages = new Set(["terms", "privacy", "acceptable-use"]);
const types = {
  html: "text/html; charset=utf-8", css: "text/css; charset=utf-8", svg: "image/svg+xml",
  woff2: "font/woff2", ico: "image/x-icon", png: "image/png", txt: "text/plain; charset=utf-8",
};
const rules = JSON.parse(readFileSync(new URL("vercel.json", base), "utf8")).headers[0].headers;
const headers = Object.fromEntries(rules.map(({ key, value }) => [key, value]));

createServer((req, res) => {
  let path = new URL(req.url, "http://127.0.0.1").pathname.slice(1) || "index.html";
  if (pages.has(path)) path += ".html";
  const overlay = files.has(path);
  const fallback = pages.has(path.replace(/\.html$/, "")) || /^fonts\/[\w-]+\.woff2$/.test(path)
    || ["og.png", "apple-touch-icon.png", "favicon.ico", ".well-known/security.txt"].includes(path);
  if ((!overlay && !fallback) || !["HEAD", "GET"].includes(req.method)) {
    res.writeHead(404).end();
    return;
  }
  try {
    let body = readFileSync(new URL(path, overlay ? site : base));
    if (hubPort && path.endsWith(".html")) {
      body = body.toString().replaceAll("https://mendari-agent-hub.vercel.app", "http://127.0.0.1:" + hubPort);
    }
    res.writeHead(200, { ...headers, "content-type": types[path.split(".").pop()], "cache-control": "no-store" });
    res.end(req.method === "HEAD" ? undefined : body);
  } catch {
    res.writeHead(404).end();
  }
}).listen(port, "127.0.0.1", () => console.log("Website preview http://127.0.0.1:" + port));
