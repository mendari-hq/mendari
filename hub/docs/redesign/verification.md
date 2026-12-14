# Verification · final workspace

**The production build passed lint, TypeScript and 105 Playwright checks.** The suite includes 56 baseline checks, seven navigation checks, ten resilience checks, four workspace journeys, six chart checks and 22 visual reviews. The visual reviews cover 132 combinations of screen, viewport and appearance. The public website had a separate 32 desktop, tablet and mobile axe scans, plus a no-script pass.

## Evidence sources

- The [public Hub](https://mendari-agent-hub.vercel.app/) linked by [mendari.co](https://mendari.co/) publishes the public registry address in its evaluation badge. I used read-only GETs. The [published evaluation](https://mendari-agent-hub.vercel.app/agents/mendari/portal-message-agent/evaluation) was for Portal Message Agent 0.3.0 and the same digest as the catalog. The registry had one agent and zero shared site reports at inspection.
- The live check matched outcome counts, uncertainty bounds, detection and automation figures in both configurations, all four selectable comparison measures and the versioned accuracy cells against the response. The catalog and evaluation had no automated axe findings in those two additional checks. The workflow went from the public site preview into the Hub, through a risk filter, agent preview, site evidence and publisher keys and back to the site without a console error.
- The real [screenshots](workspace/) show this published release using synthetic cases. The static site's existing offline test of 12 examples is a different dataset. The [regression matrix](after/) uses an isolated fixture, including unavailable, hostile text and empty examples. It never supplies the public preview.
- For the static site, four routes at 1440, 820, 390 and 320 px in both themes had no axe violations. Checked the same routes without JS at 320 px, 46 local link destinations, the preview notice, unchanged legal draft markers, keyboard disclosures and locally loaded assets. The ten distinct external homepage destinations returned HTTP 200. The legal text and deployed website are untouched.

## Local performance

[Before samples](before.json) and [after samples](after.json) came from the same [harness](../../tests/measure.mjs), production Next server, Chromium 156.0.8078.4, local synthetic fixture, default CPU/network, light 1440 × 960 and three fresh contexts per workload. Median times are in ms. They include server and browser work. This does not estimate public network latency.

| Scenario | LCP before → after | Interaction proxy before → after | CLS before → after | Rows ready before → after |
| --- | ---: | ---: | ---: | ---: |
| Two agents | 166.6 → 84.3 | 56 → 48 | 0.000713 → 0 | 134.3 → 78.6 |
| 250 agents | 281.4 → 214.2 | 64 → 48 | 0.000882 → 0 | 256.9 → 214.9 |
| 200-row Decision Card | 194.6 → 129.9 | No interaction | 0.000927 → 0 | 179.8 → 124.2 |

The interaction proxy uses the maximum reported Event Timing duration for a click followed by typing in search. Events under 16 ms may be omitted. This short sequence cannot establish field INP. Row time runs from navigation through the first frame after the last target row has height. The table is below the fold.

| Initial encoded bytes | Baseline | Final |
| --- | ---: | ---: |
| Catalog JS | 139,592 | 149,117 |
| Catalog CSS | 6,633 | 10,970 |
| Catalog HTML | 6,437 | 7,818 |
| Large list HTML | 17,704 | 19,566 |
| Detail JS | 139,825 | 144,078 |
| Detail CSS | 6,633 | 7,584 |
| Detail HTML with table | 15,658 | 19,247 |

JS and CSS count resources initiated by the load event. Fonts, local SVG and HTML are outside those totals. Preloading the local text font, moving screen styles to individual routes and avoiding extra client links kept local render times down. The measured JS plus CSS cost of the new workspace, quick preview and charts is 13,862 additional bytes on the catalog. No rows were deferred to improve the measurement.

## Accessibility

[Before](before/) and [after](after/) are viewport captures of synthetic test data. Each per-screen text file records automated findings. The [review suite](../../tests/review.spec.ts) runs the existing axe-core 4.13.0 on the whole document for WCAG 2 A/AA, 2.1 A/AA and 2.2 AA tags. It checks for horizontal page overflow. No violations were reported in the final matrix. Chart legends and corresponding counts remain available without relying on color. Exact tables preserve the registry's intervals.

Ratios use the sRGB relative luminance formula on [theme tokens](../../app/globals.css). Text targets 4.5 to 1, graphical features and control boundaries 3 to 1.

| Pair | Light | Dark |
| --- | ---: | ---: |
| Body / canvas | 17.10 | 17.44 |
| Muted / canvas | 6.17 | 9.04 |
| Accent / paper | 6.77 | 10.73 |
| Accent / soft | 5.77 | 7.86 |
| Verified / soft | 6.25 | 8.20 |
| Warning / soft | 6.63 | 9.29 |
| Danger / soft | 6.38 | 7.30 |
| Control edge / paper | 3.87 | 5.37 |
| Automatic decisions / paper | 5.66 | 10.35 |
| Sent to a person / paper | 6.01 | 8.13 |
| Abstained / paper | 4.79 | 10.99 |
| Blocked / paper | 6.03 | 8.53 |

Chromium ran keyboard, focus return, forced colors, reduced motion, blocked storage, no-script, 320 px and 720 × 480 at device scale 2 checks. A separate test used a 2× visual viewport via CDP. ARIA snapshots checked dialog and evaluation semantics. These checks do not establish screen-reader speech, native toolbar zoom behavior, every contrast combination or full WCAG conformance. Test with assistive technology and additional browser engines before sign-off.
