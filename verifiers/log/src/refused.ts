// SPDX-License-Identifier: Apache-2.0
// How a check ends when it does not pass (section 11).

export type Code =
  | "malformed"
  | "too_large"
  | "origin"
  | "missing_signature"
  | "signature"
  | "keys"
  | "leaf"
  | "event_hash"
  | "answer"
  | "artifact"
  | "inclusion"
  | "consistency"
  | "fork"
  | "rolled_back"
  | "stale_export"
  | "time"
  | "stale"
  | "bridge"
  | "chain"
  | "order"
  | "org_walk"
  | "tiles"
  | "recalls"
  | "recalled"
  | "pending";

/** The one code a check gives, and the leaf index or head size where it applies. Its message
 * never holds the bytes that were checked. */
export class Refused extends Error {
  override readonly name = "Refused";

  constructor(
    readonly code: Code,
    readonly at?: bigint,
  ) {
    super(at === undefined ? code : `${code} at ${at}`);
  }
}

/** Neither valid nor refused: the result rests on a signature this verifier cannot check yet.
 * It is never a `Refused`, and nothing here turns it into a result. */
export class Unsupported extends Error {
  override readonly name = "Unsupported";

  constructor() {
    super("unsupported: an ML-DSA-65 signature, which this verifier cannot check yet");
  }
}

/** A document, a text or a list out of its form or past its cap is at no leaf and no head. (A proof
 * past its cap names its own place.) */
const UNPLACED: ReadonlySet<Code> = new Set<Code>(["malformed", "too_large"]);

/** Runs `check`, placing at `at` a refusal that names no place and whose code has one. */
export async function placed<T>(at: bigint, check: () => T | Promise<T>): Promise<T> {
  try {
    return await check();
  } catch (error) {
    if (error instanceof Refused && error.at === undefined && !UNPLACED.has(error.code))
      throw new Refused(error.code, at);
    throw error;
  }
}
