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
      <div className="query-field">
        <label className="search-input">
          <Icon name="search" size={19} />
          <span className="sr-only">Search agents</span>
          <input name="q" type="search" defaultValue={q ?? ""} placeholder="Search agents"
            aria-describedby="filter-note" autoComplete="off" />
        </label>
        <button type="submit" className="primary" aria-live="polite">{pending ? "Searching…" : "Search"}</button>
      </div>
      <div className="filters">
        <label className="filter">
          <span className="sr-only">Risk level</span>
          <select aria-describedby="filter-note" name="risk" defaultValue={risk ?? ""} onChange={submitOnSelect}>
            <option value="">Risk level</option>
            {[0, 1, 2, 3, 4].map(level => <option key={level} value={level}>Risk {level}</option>)}
          </select>
          <Icon name="down" size={15} />
        </label>
        <label className="filter">
          <span className="sr-only">Standard</span>
          <select aria-describedby="filter-note" name="standard" defaultValue={standard ?? ""} onChange={submitOnSelect}>
            <option value="">Standard</option>
            <option value="FHIR">FHIR R4</option>
            <option value="CDS Hooks">CDS Hooks</option>
          </select>
          <Icon name="down" size={15} />
        </label>
        <label className="filter">
          <span className="sr-only">Publisher</span>
          <select aria-describedby="filter-note" name="publisher_type" defaultValue={publisherType ?? ""} onChange={submitOnSelect}>
            <option value="">Publisher</option>
            <option value="verified">Verified</option>
            <option value="institutional">Institutional</option>
            <option value="community">Community</option>
          </select>
          <Icon name="down" size={15} />
        </label>
      </div>
      <p className="filter-note sr-only" id="filter-note">Filters apply immediately. Use public search terms only.</p>
      {filtered ? <Link href="/" className="clear-filters"><Icon name="close" size={14} />Clear</Link> : null}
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
