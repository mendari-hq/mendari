// SPDX-License-Identifier: Apache-2.0
"use client";

import Link from "next/link";
import { type ChangeEvent, useEffect, useRef, useState } from "react";
import { Icon } from "./icons";

type SearchBarProps = {
  filterKey: string;
  q?: string;
  risk?: string;
  standard?: string;
  publisherType?: string;
  filtered: boolean;
};

export function SearchBar({ filterKey, q, risk, standard, publisherType, filtered }: SearchBarProps) {
  const [pending, setPending] = useState(false);

  useEffect(() => {
    function restore() { setPending(false); }
    window.addEventListener("pageshow", restore);
    return () => window.removeEventListener("pageshow", restore);
  }, []);

  function submitOnSelect(event: ChangeEvent<HTMLSelectElement>) {
    event.currentTarget.form?.requestSubmit();
  }

  return (
    <form key={filterKey} className="search" role="search" action="/" onSubmit={() => setPending(true)}>
      <label className="search-input">
        <Icon name="search" size={21} />
        <span className="sr-only">Search agents</span>
        <input
          name="q"
          type="search"
          defaultValue={q ?? ""}
          placeholder="Search by name or task"
          autoComplete="off"
        />
      </label>
      <p className="filter-note" id="filter-note">Filters apply immediately. Use public search terms only.</p>
      <label>
        Risk level
        <select aria-describedby="filter-note" name="risk" defaultValue={risk ?? ""} onChange={submitOnSelect}>
          <option value="">Any</option>
          {[0, 1, 2, 3, 4].map((level) => (
            <option key={level} value={level}>{level}</option>
          ))}
        </select>
      </label>
      <label>
        Standard
        <select aria-describedby="filter-note" name="standard" defaultValue={standard ?? ""} onChange={submitOnSelect}>
          <option value="">Any</option>
          <option value="FHIR">FHIR R4</option>
          <option value="CDS Hooks">CDS Hooks</option>
        </select>
      </label>
      <label>
        Publisher
        <select aria-describedby="filter-note" name="publisher_type" defaultValue={publisherType ?? ""} onChange={submitOnSelect}>
          <option value="">Any</option>
          <option value="verified">Verified</option>
          <option value="institutional">Institutional</option>
          <option value="community">Community</option>
        </select>
      </label>
      <div className="search-actions">
        <button className="primary" type="submit" aria-live="polite">{pending ? "Searching…" : "Search"}</button>
        {filtered ? <Link href="/" className="clear-filters">Clear</Link> : null}
      </div>
    </form>
  );
}

export function LayoutSwitch() {
  const list = useRef<HTMLInputElement>(null);
  useEffect(() => {
    try {
      if (localStorage.getItem("hub.layout") === "list" && list.current) list.current.checked = true;
    } catch {
      // The native radio group still works without browser storage.
    }
  }, []);

  function remember(event: React.SyntheticEvent<HTMLInputElement>) {
    try {
      localStorage.setItem("hub.layout", event.currentTarget.value);
    } catch {
      // The layout remains selected on this page.
    }
  }

  return (
    <div className="view-switch" role="group" aria-label="Catalog layout">
      <label title="Grid view">
        <input type="radio" aria-label="Grid view" name="layout" value="grid" defaultChecked onInput={remember} />
        <Icon name="grid" />
      </label>
      <label title="List view">
        <input ref={list} type="radio" aria-label="List view" name="layout" value="list" onInput={remember} />
        <Icon name="list" />
      </label>
    </div>
  );
}
