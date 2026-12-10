// SPDX-License-Identifier: Apache-2.0
// Section 10.6: the form of a version, and the hash of the recalled ones that a registry's head
// commits to.
import { type Bytes, framed, H, joined, text, u32 } from "./bytes.js";

const MAX_VERSION = 64;
const VERSION =
  /^([a-z0-9][a-z0-9-]{0,62}\/[a-z0-9][a-z0-9-]{0,62})@([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)$/;

/** `<namespace>/<name>@<version>` in its two parts, or nothing where it is not in that form. */
export function versionParts(value: string): { agent: string; version: string } | undefined {
  const [, agent, version] = VERSION.exec(value) ?? [];
  if (agent === undefined || version === undefined || version.length > MAX_VERSION)
    return undefined;
  return { agent, version };
}

/** One recall as the hash takes it: the version, and the hex hash of its `agent.yanked` event. */
export const recallText = (version: string, eventHash: string): string => `${version} ${eventHash}`;

/** The hash of these recalls, in the order given. */
export const recallsHash = (recalls: readonly string[]): Promise<Bytes> =>
  H(
    framed(text("mendari.recalls/1")),
    u32(recalls.length),
    joined(recalls.map((recall) => framed(text(recall)))),
  );
