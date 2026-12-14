# Atlas design specification

## Where visitors lose time

Clinical staff encounter a clipped shell example before search. The same weight is given to publisher type and review, and a risk discrepancy appears only deep in details. The sign-off limits must stay in view. Developers need precise identifiers, version links, copy recovery and a fast path back from an evaluation. IT needs a direct route from a claim to its evidence and publisher keys. Long pages, inaccessible table overflow and interchangeable badges slow that audit. The existing busy retry, empty and partial failure cases deserve separate messages. A blank wait after submitting a filter gives no feedback.

## Direction study

Open any of the three files directly. Filter the two synthetic examples and follow Signing keys for the IT screen. Each ran in Chromium at 1280 and 390 px. Higher is better on each 1–5 scale. Equal weights avoid privileging a single audience. Hierarchy rewards first-action visibility, fit balances comfortable discovery and dense inspection, AA includes color and keyboard flow, risk favors existing CSS and native markup, cost rewards low payloads, alignment rewards restraint and legibility. Ratios are sRGB text, secondary text and accent against each base canvas.

| Concept | Hierarchy | Fit | AA | Low risk | Low cost | Alignment | Total | Contrast |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| [Atlas](concepts/atlas.html) | 5 | 5 | 5 | 5 | 4 | 5 | 29 | 13.51 / 6.44 / 6.58 |
| [Station](concepts/station.html) | 4 | 4 | 5 | 4 | 5 | 4 | 26 | 16.44 / 9.65 / 9.44 |
| [Folio](concepts/folio.html) | 4 | 3 | 4 | 5 | 5 | 3 | 24 | 14.75 / 7.26 / 7.30 |

Atlas wins. The horizontal navigation leaves room for comparable data. A small illustration costs more than plain rows but gives the public catalog a recognizable identity. Secondary text remains 6.00 on the tinted header. Station's permanent rail eats space on tablets. Folio reads well in sequence but makes repeated metadata harder to scan. These are design judgments, without a user study.

## Map and controls

Keep the four public routes. The header groups catalog, starter demos, getting started, global search and display preferences. Keep the research warning verbatim and in reading order. A skip link bypasses navigation. Catalog search uses the existing GET fields. Show counts for this result set, publisher identity, declared risk, conflicting review and standards. Card titles lead to details. Make the full evaluation easy to reach. On long pages use in-page links tied to the actual sections, with no hidden clinical limitations. Link to publisher verification and keep Decision Card provenance adjacent.

Use a native modal for commands (Ctrl/Command K), global registry search (Enter), settings and onboarding. Escape restores focus. Show useful actions on an empty query. Tab reaches all actions and arrow keys can move among commands. Persist only display choices locally, honor system appearance by default and tolerate disabled storage. Audience choices guide visitors through public evidence, keys or developer instructions. They do not assert identity or unlock capabilities. Keep the catalog GET form, links and CLI examples usable without JavaScript.

## System

Use local Public Sans at 14/16/18/22 px and a fluid 30–46 px page heading. IBM Plex Mono is for identifiers, figures and commands. Use 4, 8, 12, 16, 24, 32 and 48 px space, corners of 6, 10 and 16 px, hairline separators and a small shadow only on raised surfaces. Atlas light pairs #152d32 ink, #465e65 secondary and #00645e teal with #f4f8f8 canvas and white paper. Dark uses #edf7f6, #afc7c8 and #63e0cd on #0c191d and #13252a. Green, amber and red require matching status words. A 3 px keyboard ring is offset from controls. Motion is limited to 140 ms feedback, disabled with reduced motion. Forced colors keep outlines.

At 960 px adjust the grid and wrap navigation. At 760 px prioritize single-column reading, stack long comparisons and wrap tokens. Keep small screens usable at 320 CSS px. Comfortable density favors cards and explanation. Compact density reduces gutters and row height while retaining labels, warnings and touch targets. A focused table scrolls independently, with caption, scoped headers, aligned numbers and visible case counts. Charts always have tabular equivalents. Any future log view should use timestamp, source, level and summary columns, explicit pause, keyboard details and a polite count of new events. There is no log feed in this product.

## States and scope

Links underline on interaction, buttons and rows change surface on hover, and pressed or selected controls retain a visible shape or mark. Use native disabled controls when unavailable, a live pending label during search, a live result count on success, a reset link for no matches and a named retry for errors. Keep copy failure visible until retried. Never give missing evidence a passing color or turn an unavailable source into zero. Preserve recall warnings, excluded records, uncertainty intervals and the dataset-specific verdict. No clinical actions or model output exist in this client.

Build search commands, display choices, local workflow guidance, evidence navigation and copy improvements on the current data. Defer account management, private logs, actual execution and administration until contracts and permissions exist. No simulated operating state in product pages.

## Final workspace revision

The second pass supersedes the top navigation and title banner in the initial specification. A collapsible left rail contains the catalog, publisher profile, signing keys and resources. Narrow screens use the navigation drawer. Search and the three native filters sit directly above the results. A single result expands into a horizontal release summary on desktop and a vertical profile on mobile. Multiple results use cards or a compact list. Preview panels support Left, Right and Escape. Art is chosen only from the agent slug.

Public Sans, IBM Plex Mono, evergreen, white and charcoal are shared with the [website preview](mendari-co/). The current palette and contrast measurements are in [verification](verification.md). The public site remains script-free. The Hub needs no user record. Local storage holds appearance, density and layout choices only.

The versioned results explorer offers outcome counts, critical detection and automation, configuration intervals and direct links to exact counts. The catalog checks the version and digest before displaying an evaluation for a single result. Keys, names, claims and results come from the public registry. The standalone test server is excluded from the preview.
