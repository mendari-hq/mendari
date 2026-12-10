// SPDX-License-Identifier: Apache-2.0
// Section 7.2's ML-DSA-65 signature (FIPS 204). The one module of src/ that imports a package:
// WebCrypto's own ML-DSA is experimental in Node 24, and is not in every build of it.
import { ml_dsa65 } from "@noble/post-quantum/ml-dsa.js";

import type { Bytes } from "./bytes.js";

const SIGNATURE = 3_309;

/** FIPS 204's ML-DSA.Verify (not HashML-DSA), with an empty context. */
export function mldsa65Verifies(publicKey: Bytes, message: Bytes, signature: Bytes): boolean {
  // Refused here, since the library's releases differ: some give `false`, others throw.
  if (signature.length !== SIGNATURE) return false;
  // `false` for anything else a signer can get wrong. It throws for its caller's mistakes alone (a
  // key of another length, which no parser here gives): that is no verdict, so it is not caught.
  return ml_dsa65.verify(signature, message, publicKey);
}
