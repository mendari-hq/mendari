// SPDX-License-Identifier: Apache-2.0
export function SectionLinks({ items }: { items: [string, string][] }) {
  return (
    <nav className="section-links" aria-label="On this page">
      {items.map(([id, label]) => <a href={"#" + id} key={id}>{label}</a>)}
    </nav>
  );
}
