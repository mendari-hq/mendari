// SPDX-License-Identifier: Apache-2.0
"use client";

import { useMemo, useState, useSyncExternalStore, type RefObject } from "react";
import { Icon } from "./icons";

type Entry = { id: string; title: string };
const key = "hub.bookmarks";
function subscribe(notify: () => void) {
  window.addEventListener("storage", notify);
  window.addEventListener(key, notify);
  return () => {
    window.removeEventListener("storage", notify);
    window.removeEventListener(key, notify);
  };
}

function read() {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function parse(raw: string | null): Entry[] {
  if (!raw) return [];
  try {
    const records = JSON.parse(raw);
    if (Array.isArray(records)) return records.filter(item =>
      typeof item?.title === "string" && typeof item.id === "string" && /^[^/]+\/[^/]+$/.test(item.id));
  } catch { /* An unreadable local list has no usable entries. */ }
  return [];
}

export function useBookmarks() {
  const raw = useSyncExternalStore(subscribe, read, () => null);
  return useMemo(() => parse(raw), [raw]);
}

export function Bookmark({ entry }: { entry: Entry }) {
  const items = useBookmarks();
  const [message, announce] = useState("");
  const saved = items.some(item => item.id === entry.id);
  function toggle() {
    const current = parse(read());
    const rest = current.filter(item => item.id !== entry.id);
    try {
      localStorage.setItem(key, JSON.stringify(saved ? rest : [entry, ...rest]));
      window.dispatchEvent(new Event(key));
      announce(saved ? "Removed from saved agents" : "Saved in this browser");
    } catch {
      announce("Could not save. Allow browser storage and try again.");
    }
  }
  const label = saved ? "Remove from saved agents" : "Save agent";
  return (
    <span className="bookmark">
      <button className="icon-button" type="button" title={label} onClick={toggle}
        aria-label={label + " · " + entry.title} aria-pressed={saved}>
        <Icon name="bookmark" size={19} />
      </button>
      <span role="status" className={message.startsWith("Could") ? "save-error" : "sr-only"}>{message}</span>
    </span>
  );
}

export function SavedAgents({ dialog }: { dialog: RefObject<HTMLDialogElement | null> }) {
  const items = useBookmarks();
  return (
    <dialog ref={dialog} aria-labelledby="saved-title">
      <div className="dialog-head">
        <h2 id="saved-title">Saved agents</h2>
        <button className="icon-button" aria-label="Close" onClick={() => dialog.current?.close()}><Icon name="close" /></button>
      </div>
      {items.map(entry => (
        <div className="saved-row" key={entry.id}>
          <a href={"/agents/" + entry.id.split("/").map(encodeURIComponent).join("/")}>
            <strong>{entry.title}</strong>
            <span className="mono muted">{entry.id}</span>
          </a>
          <Bookmark entry={entry} />
        </div>
      ))}
      {items.length === 0 && <p role="status">Choose the bookmark on an agent to save it here.</p>}
      <p className="dialog-hint">Saved on this browser. Open an agent to check its current release and any recalls.</p>
    </dialog>
  );
}
