// SPDX-License-Identifier: Apache-2.0
// Decorative wireforms depend only on the package slug, never on status or performance.
export function formName(name: string) {
  let hash = 1480;
  for (let i = 0; i < name.length; i++) hash = (Math.imul(hash, 31) + name.charCodeAt(i)) >>> 0;
  return "form-" + (hash % 9);
}
