// SPDX-License-Identifier: Apache-2.0
"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Guide } from "./guide";
import { Preferences } from "./preferences";
import { Icon } from "./icons";
import { SavedAgents, useBookmarks } from "./bookmarks";

const pages = [
  { href: "/", label: "Agent catalog", icon: "grid" },
  { href: "/publishers/mendari", label: "Starter demos", icon: "starter" },
  { href: "/#quick-start", label: "CLI reference", icon: "terminal" },
] as const;

export function Navigation({ brand, synthetic, notice }: { brand: ReactNode; notice: ReactNode; synthetic: boolean }) {
  const path = usePathname();
  const dialog = useRef<HTMLDialogElement>(null);
  const guide = useRef<HTMLDialogElement>(null);
  const preferences = useRef<HTMLDialogElement>(null);
  const saved = useRef<HTMLDialogElement>(null);
  const menu = useRef<HTMLDialogElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [collapsed, collapse] = useState(false);
  const [sections, setSections] = useState<{ label: string; hash: string }[]>([]);
  const bookmarks = useBookmarks();

  function openSearch() {
    setQuery("");
    setSections(Array.from(document.querySelectorAll<HTMLAnchorElement>(".section-links a"), a =>
      ({ hash: a.hash, label: a.innerText })));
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
    if ((event.key !== "ArrowUp" && event.key !== "ArrowDown") || event.nativeEvent.isComposing) return;
    const items = Array.from(event.currentTarget.querySelectorAll<HTMLElement>("input, .command"));
    const step = event.key === "ArrowUp" ? -1 : 1;
    event.preventDefault();
    items[(items.indexOf(document.activeElement as HTMLElement) + step + items.length) % items.length]?.focus();
  }

  const text = query.trim();
  const matches = (label: string) => label.toLowerCase().includes(text.toLowerCase());
  const actions = [
    { id: "saved", label: "Saved agents", icon: "bookmark", keywords: "bookmarks" },
    { id: "guide", label: "Getting started", icon: "book", keywords: "guide clinical staff hospital IT developers" },
    { id: "preferences", label: "Display settings", icon: "settings", keywords: "appearance dark light density theme" },
  ] as const;
  const title = path === "/" ? "Agent catalog" : path?.startsWith("/publishers/") ? "Publisher" :
    path?.endsWith("/evaluation") ? "Evaluation" : path?.startsWith("/agents/") ? "Agent details" : "Registry";

  const links = (
    <nav className="rail-nav" aria-label="Main">
      <span className="rail-label">Workspace</span>
      <Link href="/" onClick={() => menu.current?.close()} aria-current={path === "/" ? "page" : undefined}>
        <Icon name="grid" />Agent catalog
      </Link>
      <button type="button" onClick={() => { menu.current?.close(); saved.current?.showModal(); }}>
        <Icon name="bookmark" />Saved agents <span className="save-count">{bookmarks.length}</span>
      </button>
      <Link href="/publishers/mendari" onClick={() => menu.current?.close()}
        aria-current={path === "/publishers/mendari" ? "page" : undefined}>
        <Icon name="starter" />Starter demos
      </Link>
      <span className="rail-label">Resources</span>
      <button type="button" onClick={() => { menu.current?.close(); guide.current?.showModal(); }}>
        <Icon name="book" />Getting started
      </button>
      <Link href="/#quick-start" onClick={() => menu.current?.close()}><Icon name="terminal" />CLI reference</Link>
      <a href="https://mendari.co" rel="noopener noreferrer"><Icon name="external" />Mendari.co</a>
    </nav>
  );

  return (
    <>
      <aside className="workspace-rail" id="workspace-rail" aria-label="Registry navigation">
        {brand}
        {links}
        <div className="rail-end">
          <button className="rail-command" onClick={openSearch} aria-label="Search and commands" aria-keyshortcuts="Meta+k Control+k">
            <Icon name="shortcuts" />Commands<kbd>⌘ K</kbd>
          </button>
        </div>
        {notice}
      </aside>
      <header className="workspace-bar">
        <button className="icon-button rail-toggle" aria-expanded={!collapsed} aria-controls="workspace-rail"
          title={collapsed ? "Show sidebar" : "Hide sidebar"} aria-label="Toggle sidebar" onClick={() => collapse(!collapsed)}>
          <Icon name="panel" />
        </button>
        <button className="icon-button menu-trigger" onClick={() => menu.current?.showModal()} aria-label="Open navigation"><Icon name="menu" /></button>
        {brand}
        <div className="location">
          <Link href="/">Agent Hub</Link>
          <Icon name="next" size={14} />
          <span>{title}</span>
        </div>
        {synthetic && <span className="fixture-label"><Icon name="flask" size={15} />Synthetic demo</span>}
        <div className="tools">
          <button className="icon-button mobile-tool" onClick={openSearch} aria-label="Search and commands"><Icon name="search" /></button>
          <button className="icon-button mobile-tool" onClick={() => guide.current?.showModal()} aria-label="Getting started"><Icon name="help" /></button>
          <button title="Display settings" aria-label="Display settings" className="icon-button" onClick={() => preferences.current?.showModal()}>
            <Icon name="settings" size={20} />
          </button>
        </div>
      </header>

      <dialog ref={menu} className="drawer-menu" aria-label="Navigation">
        <div className="dialog-head">
          {brand}
          <button className="icon-button" aria-label="Close" onClick={() => menu.current?.close()}><Icon name="close" /></button>
        </div>
        {links}
      </dialog>
      <Guide dialog={guide} />
      <SavedAgents dialog={saved} />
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
        {sections.filter(item => matches(item.label)).map(item => (
          <a className="command" key={item.hash} href={item.hash} onClick={() => dialog.current?.close()}>
            <Icon name="next" />{item.label}
          </a>
        ))}
        {pages.filter(page => matches(page.label)).map(page => (
          <Link key={page.href} className="command" href={page.href} onClick={() => dialog.current?.close()}>
            <Icon name={page.icon} />{page.label}
          </Link>
        ))}
        {actions.filter(action => matches(action.label + " " + action.keywords)).map(action => (
          <button key={action.label} className="command" onClick={() => {
            dialog.current?.close();
            const target = { saved, guide, preferences }[action.id];
            target.current?.showModal();
          }}>
            <Icon name={action.icon} />{action.label}
          </button>
        ))}
        <p className="dialog-hint">Use ↑ ↓ to move, Enter to select and Esc to close. Only enter public search terms.</p>
      </dialog>
    </>
  );
}
