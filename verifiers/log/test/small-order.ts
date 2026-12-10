// SPDX-License-Identifier: Apache-2.0
// Heads that nobody signed, under Ed25519 keys of small order: WebCrypto takes some of them in one
// environment and none in another. Run in both, as the vectors are.
import * as log from "../src/index.js";

const ORIGIN = "engine.example/mendari/log";
const points = [`00${"00".repeat(31)}`, `01${"00".repeat(31)}`, `ec${"ff".repeat(30)}7f`].map(
  log.fromHex,
);

/** Each result but `signature`, over every pair of a key and a signature's first half. */
export async function smallOrderResults(): Promise<string[]> {
  const others: string[] = [];
  for (const publicKey of points) {
    const typed = log.concat(Uint8Array.of(1), publicKey);
    const id = (await log.H(log.text(`${ORIGIN}\n`), typed)).slice(0, 4);
    const key = `${ORIGIN}+${log.toHex(id)}+${log.toBase64(typed)}`;
    const entry = await log.trustEntry({ origin: ORIGIN, kind: "engine", from: 1n, keys: [key] });
    for (const point of points) {
      for (let time = 0; time < 8; time += 1) {
        const line = log.toBase64(log.concat(id, point, new Uint8Array(32)));
        const head = `${ORIGIN}\n1\n${log.toBase64(new Uint8Array(32))}\ntime ${time}\n`;
        const result = await log
          .verifyHead(log.text(`${head}\n\u2014 ${ORIGIN} ${line}\n`), { entry, introductions: [] })
          .then(
            () => "valid",
            (error: unknown) => `${error}`,
          );
        if (result !== "Refused: signature at 1") others.push(result);
      }
    }
  }
  return others;
}
