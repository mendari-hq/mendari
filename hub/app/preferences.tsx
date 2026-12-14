// SPDX-License-Identifier: Apache-2.0
"use client";

import { useEffect, useState, useSyncExternalStore, type RefObject } from "react";
import { Icon } from "./icons";

const choices = {
  theme: ["System", "Light", "Dark"],
  density: ["Comfortable", "Compact"],
} as const;

type Setting = keyof typeof choices;
const settings = Object.keys(choices) as Setting[];

// The native form and :root read the same choice, including after hydration.
function subscribe(callback: () => void) {
  window.addEventListener("hub-display", callback);
  return () => window.removeEventListener("hub-display", callback);
}

function useChoice(key: Setting) {
  const fallback = choices[key][0].toLowerCase();
  return useSyncExternalStore(subscribe, () => document.documentElement.dataset[key] ?? fallback, () => fallback);
}

export function Preferences({ dialog }: { dialog: RefObject<HTMLDialogElement | null> }) {
  const current = { theme: useChoice("theme"), density: useChoice("density") };
  const [feedback, setFeedback] = useState("Changes apply to this browser.");

  useEffect(() => {
    for (const key of settings) {
      try {
        const saved = localStorage.getItem("hub." + key);
        if (!saved || !choices[key].some(value => value.toLowerCase() === saved)) continue;
        document.documentElement.setAttribute("data-" + key, saved);
      } catch {
        // Storage can be disabled. Changes still work for the current document.
      }
    }
    window.dispatchEvent(new Event("hub-display"));
  }, []);

  function choose(key: Setting, value: string) {
    document.documentElement.setAttribute("data-" + key, value);
    window.dispatchEvent(new Event("hub-display"));
    try {
      localStorage.setItem("hub." + key, value);
      setFeedback("Saved in this browser.");
    } catch {
      setFeedback("Storage unavailable. Changes apply until you reload.");
    }
  }

  return (
    <dialog ref={dialog} aria-labelledby="display-title">
      <div className="dialog-head">
        <h2 id="display-title">Display settings</h2>
        <button className="icon-button" aria-label="Close" onClick={() => dialog.current?.close()}><Icon name="close" /></button>
      </div>
      {settings.map(key => (
        <fieldset className="options" key={key}>
          <legend>{key === "theme" ? "Appearance" : "Content density"}</legend>
          {choices[key].map(label => (
            <label key={label}>
              <input type="radio" name={key} value={label.toLowerCase()} checked={current[key] === label.toLowerCase()}
                onChange={event => choose(key, event.target.value)} />
              {label}
            </label>
          ))}
        </fieldset>
      ))}
      <p className="dialog-hint" role="status">{feedback}</p>
    </dialog>
  );
}
