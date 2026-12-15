// SPDX-License-Identifier: Apache-2.0
// A verifier of Mendari's log, `mendari.log/1` (docs/spec/log.md). Nothing here uses anything but
// the language, WebCrypto and one library in plain JavaScript (`mldsa65.ts`), so one build runs in
// Node and in a browser; `node-files.ts` and `cli.ts`, which read files, are apart. A check returns,
// or throws `Refused` with its one code. A caller's mistake (a trust entry or a pull in another form)
// is a `RangeError`, and no verdict, as any other error is.
export { type Bytes, fromBase64, fromBase64Url, fromHex, toBase64, toHex } from "./bytes.js";
export {
  type ClientState,
  engineStep,
  type Evidence,
  exportStep,
  newClient,
  receiptStep,
  type ServedHead,
  type Step,
} from "./client.js";
export {
  type CheckedLog,
  exportedProof,
  type ExportFiles,
  verifyDirectory,
} from "./directory.js";
export {
  type Covered,
  type Followed,
  type Follower,
  followExport,
  followHead,
  MAX_STATE,
  newFollower,
  openGap,
  readFollower,
  servedProof,
  writeFollower,
} from "./follower.js";
export { canonicalText } from "./json.js";
export {
  entryInForce,
  type Head,
  type Introduction,
  MAX_LOG_KEYS,
  parseTrustEntry,
  rootFromIntroduction,
  type Trust,
  type TrustEntry,
  trustEntry,
  verifyHead,
  verifyLogKeys,
} from "./keys.js";
export { decodeLeaf, encodeLeaf, eventHash, type Leaf, type LogKind, streamKey } from "./leaf.js";
export { MAX_NOTE, type VerifierKey } from "./note.js";
export {
  answerSha256,
  type CheckedReceipt,
  type GivenAnswer,
  MAX_RECEIPT,
  type Route,
  ROUTES,
  verifyReceipt,
} from "./receipt.js";
export { type Code, Refused } from "./refused.js";
export { type Pull, verifyPull } from "./registry.js";
export { type ServedLeaf, type ServedStream, verifyStream } from "./stream.js";
export { ms } from "./time.js";
export { leafHash, Tree, verifyConsistency, verifyInclusion } from "./tree.js";
