// SPDX-License-Identifier: Apache-2.0
const strokes = {
  bookmark: "M6 4q0-1 1-1h10q1 0 1 1v17l-6-4-6 4Z",
  external: "M6 18 18 6M7 6h11v11",
  terminal: "m4 6 6 6-6 6m8 0h8",
  flask: "M9 3h6m-5 0v7L4 19q-1 2 2 2h12q3 0 2-2l-6-9V3M8 14h8",
  building: "M3 21h18M5 21V4h11v17m0-12h4v12M9 8h3m-3 4h3m-3 4h3",
  panel: "M3 5q0-1 1-1h16q1 0 1 1v14q0 1-1 1H4q-1 0-1-1zM9 4v16",
  help: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM9 9a3 3 0 1 1 4 2.84c-.8.25-1 1-1 1.8m0 3h.01",
  info: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 11v5M12 8h.01",
  next: "m9 6 6 6-6 6",
  down: "m6 9 6 6 6-6",
  menu: "M3 6h18M3 12h18M3 18h18",
  shortcuts: "M8.5 8.5H5.75a2.75 2.75 0 1 1 2.75-2.75v12.5a2.75 2.75 0 1 1-2.75-2.75h12.5a2.75 2.75 0 1 1-2.75 2.75V5.75a2.75 2.75 0 1 1 2.75 2.75H8.5Z",
  sliders: "M4 5h16M7 12h10m-7 7h4",
  preview: "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Zm13 0a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
  badge: "M12 2 15 4l3.5.5 1 3.5 2 4-2 3-1 4-3.5.5-3 2-3-2-3.5-.5-1-4-2-3 2-4 1-3.5L9 4ZM8 12l3 3 5-6",
  chart: "M4 4v16h17M9 16v-5m5 5V5m5 11v-8",
  search: "M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 1 1 13 0ZM15.5 15.5 21 21",
  close: "M6 6l12 12M6 18 18 6",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  starter: "m12 3 10 5-10 5L2 8l10-5ZM2 12l10 5 10-5M2 16l10 5 10-5",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  settings: "M3 7h4m5 0h9M3 17h9m5 0h4M7 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0Zm5 10a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0Z",
  book: "M12 6c-3-2-6-2-10-1v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-4-1-7-1-10 1v14",
  check: "m5 12 4 4L19 6",
  list: "M8 5h13M8 12h13M8 19h13M3 5h1m-1 7h1m-1 7h1",
  shield: "m12 2 8 3v6q0 7-8 11-8-4-8-11V5l8-3Zm-4 9 3 3 5-5",
  message: "M3 6q0-2 2-2h14q2 0 2 2v10q0 2-2 2H9l-5 4v-4q-1 0-1-2V6Zm5 3h8m-8 4h5",
};

export function Icon({ name, size = 18 }: { name: keyof typeof strokes; size?: number }) {
  return (
    <svg className="icon" width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={strokes[name]} />
    </svg>
  );
}
