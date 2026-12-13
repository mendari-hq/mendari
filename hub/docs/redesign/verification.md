# Verification

The final production build passed ESLint, TypeScript and 92 Playwright checks. That run included all 56 baseline checks, seven navigation and preference checks, ten resilience checks and 19 visual reviews. The last group covers 114 combinations of screen, viewport and appearance. Test-only special cases require the synthetic registry. No run reached a live registry or modified registry data.

## Local performance

[Before samples](before.json) and [after samples](after.json) came from the same [harness](../../tests/measure.mjs), production Next server, Chromium 156.0.8078.4, local synthetic fixture, default CPU/network, light 1440 × 960 and three fresh contexts per workload. Median times are in ms. Results include server and browser work, with no statistical significance claimed.

| Scenario | LCP before → after | Interaction proxy before → after | CLS before → after | Rows ready before → after |
| --- | ---: | ---: | ---: | ---: |
| Two agents | 166.6 → 99.3 | 56 → 48 | 0.000713 → 0 | 134.3 → 91.4 |
| 250 agents | 281.4 → 200.3 | 64 → 48 | 0.000882 → 0 | 256.9 → 191.1 |
| 200-row Decision Card | 194.6 → 104.5 | No interaction | 0.000927 → 0 | 179.8 → 97.7 |

The interaction proxy takes the maximum reported Event Timing duration for a click followed by typing in search. Events under 16 ms may be omitted. This short synthetic sequence cannot establish field INP. Row time runs from navigation to the first frame after the last target row has height. The table is below the fold.

| Initial encoded bytes | Baseline | Final |
| --- | ---: | ---: |
| Catalog JS | 139,592 | 143,077 |
| Catalog CSS | 6,633 | 6,260 |
| Catalog HTML | 6,437 | 7,723 |
| Large list HTML | 17,704 | 24,723 |
| Detail JS | 139,825 | 142,964 |
| Detail CSS | 6,633 | 5,925 |
| Detail HTML with table | 15,658 | 18,153 |

JS and CSS count resources initiated by the load event. Fonts, the new local SVG and HTML are outside those two totals. Splitting page styles reduced the first redesign's catalog CSS from 8,218 to 6,260 bytes. Preloading local Public Sans helped stabilize text. Secondary links in each result use ordinary anchors to avoid hundreds of extra client components. The remaining 3,112 bytes of catalog JS plus CSS growth accompany commands, settings, audience guides and layout persistence. The richer metadata increases HTML, most noticeably in the large list. Nothing was deferred below the fold to improve the measurement.

## Accessibility and screenshots

[Before](before/) and [after](after/) contain viewport captures of synthetic data. Each per-screen text file records the automated findings. The opt-in [review suite](../../tests/review.spec.ts) runs the already locked axe-core 4.13.0 against the entire document for WCAG 2 A/AA, 2.1 A/AA and 2.2 AA tags and checks for horizontal page overflow. The 19 final review cases returned zero violations. They include the shell and catalog, list, detail, site evidence, evaluation and comparison, developer panel, publisher with active keys, revoked keys and empty state, no results, failed and denied searches, partial evidence, 404, palette, settings and guide.

Ratios use the sRGB relative luminance formula on [theme tokens](../../app/globals.css). Text targets 4.5 to 1, control boundaries 3 to 1. The secondary rows below pair status text with its own tinted surface.

| Pair | Light | Dark |
| --- | ---: | ---: |
| Body / canvas | 13.51 | 16.41 |
| Muted / canvas | 6.44 | 10.09 |
| Accent / paper | 7.04 | 9.86 |
| Accent / soft | 6.13 | 7.24 |
| Verified / soft | 6.26 | 7.69 |
| Warning / soft | 7.03 | 8.68 |
| Danger / soft | 6.28 | 7.48 |
| Control edge / light canvas or dark paper | 3.83 | 5.60 |

Chromium ran keyboard, focus return, forced colors, reduced motion, blocked storage, no-script, 320 px and 720 × 480 at device scale 2 checks. A separate test used a 2× visual viewport via CDP. ARIA snapshots checked dialog and evaluation semantics. These checks do not establish screen-reader speech, native toolbar zoom behavior, every contrast combination or full WCAG conformance. Test with assistive technology and additional browser engines before sign-off.
