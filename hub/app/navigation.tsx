// SPDX-License-Identifier: Apache-2.0
"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Guide } from "./guide";
import { Preferences } from "./preferences";
import { Icon } from "./icons";

const pages = [
  { href: "/", label: "Catalog", icon: "grid" },
  { href: "/publishers/mendari", label: "Starter demos", icon: "starter" },
] as const;

export function Navigation() {
  const path = usePathname();
  const dialog = useRef<HTMLDialogElement>(null);
  const guide = useRef<HTMLDialogElement>(null);
  const preferences = useRef<HTMLDialogElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");

  function openSearch() {
    setQuery("");
    dialog.current?.showModal();
    field.current?.focus();
  }

  useEffect(() => {
    function shortcut(event: globalThis.KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k" && !event.isComposing) {
        event.preventDefault();
        if (!document.querySelector("dialog[open]")) openSearch();
      }
    }
    document.addEventListener("keydown", shortcut);
    return () => document.removeEventListener("keydown", shortcut);
  }, []);

  function move(event: KeyboardEvent<HTMLDialogElement>) {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown" || event.nativeEvent.isComposing) return;
    const items = Array.from(event.currentTarget.querySelectorAll<HTMLElement>("input, .command"));
    const step = event.key === "ArrowUp" ? -1 : 1;
    event.preventDefault();
    items[(items.indexOf(document.activeElement as HTMLElement) + step + items.length) % items.length]?.focus();
  }

  const text = query.trim();
  const commands = pages.filter(page => page.label.toLowerCase().includes(text.toLowerCase()));
  return (
    <>
      <nav className="topbar-nav" aria-label="Main">
        {pages.map(page => (
          <Link key={page.href} href={page.href} aria-current={path === page.href ? "page" : undefined}>
            <Icon name={page.icon} />{page.label}
          </Link>
        ))}
        <button type="button" onClick={() => guide.current?.showModal()} aria-label="Getting started">
          <Icon name="book" /><span>Getting started</span>
        </button>
      </nav>
      <Guide dialog={guide} />
      <div className="tools">
        <button type="button" aria-label="Search and commands" aria-keyshortcuts="Meta+k Control+k"
          className="palette-trigger" onClick={openSearch}>
          <Icon name="search" /><span>Search</span><kbd>⌘ / Ctrl K</kbd>
        </button>
        <button type="button" title="Display settings" aria-label="Display settings" className="icon-button"
          onClick={() => preferences.current?.showModal()}>
          <Icon name="settings" size={21} />
        </button>
      </div>
      <Preferences dialog={preferences} />
      <dialog ref={dialog} aria-labelledby="commands-title" onKeyDown={move}>
        <div className="dialog-head">
          <h2 id="commands-title">Search and commands</h2>
          <button className="icon-button" aria-label="Close" onClick={() => dialog.current?.close()}><Icon name="close" /></button>
        </div>
        <form action="/" className="command-bar" onSubmit={() => dialog.current?.close()}>
          <input ref={field} type="search" name="q" aria-label="Search the registry or filter commands"
            value={query} onChange={e => setQuery(e.target.value)} autoComplete="off" placeholder="Agent name, task or command" />
          <button className="command" type="submit">
            <Icon name="search" /><span>Search agents{text ? " for “" + text + "”" : ""}</span><kbd>Enter</kbd>
          </button>
        </form>
        {commands.map(page => (
          <Link key={page.href} className="command" href={page.href} onClick={() => dialog.current?.close()}>
            <Icon name={page.icon} />{page.label}
          </Link>
        ))}
        {"getting started guide clinical staff hospital it developers".includes(text.toLowerCase()) && (
          <button type="button" className="command" onClick={() => {
            dialog.current?.close();
            guide.current?.showModal();
          }}>
            <Icon name="book" />Getting started
          </button>
        )}
        {"display settings appearance density theme".includes(text.toLowerCase()) && (
          <button type="button" className="command" onClick={() => {
            dialog.current?.close();
            preferences.current?.showModal();
          }}>
            <Icon name="settings" />Display settings
          </button>
        )}
        <p className="dialog-hint">Use ↑ ↓ to move, Enter to select and Esc to close. Only enter public search terms.</p>
      </dialog>
    </>
  );
}
