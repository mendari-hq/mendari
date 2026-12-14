# mendari.co

The public page: static HTML and CSS, no scripts and no third-party requests. It is its own
Vercel project, separate from the engine's, and deploys from this directory with the CLI (run it
inside `web/`: with `--cwd web` the CLI reads the engine's `vercel.json` at the repository root):

```bash
cd web && vercel deploy --prod
```

Domains: `mendari.co`; `www.mendari.co`, `mendari.ai` and `www.mendari.ai` redirect to it (308).
Preview it locally with a static file server from `web/`, for example
`python3 -m http.server -d web 8080`: the page uses root paths (`/style.css`, `/fonts/`), so
opening `index.html` directly shows it unstyled.

`terms.html`, `privacy.html` and `acceptable-use.html` (served as `/terms`, `/privacy` and
`/acceptable-use` by `cleanUrls`, and linked from every page's footer) are **drafts pending
legal review**: each says so under its heading, is `noindex`, and marks every fact still to be
supplied as a bracketed placeholder (`class="placeholder"`), listed with the questions for the
owner and counsel in `notes/legal-pages-open-questions.md`. State in them only what the code and
docs support, and change the "last updated" date with the text (`tests/test_web_legal.py`).
Removing the draft marker is the owner's decision, after counsel's review.

The site uses evergreen (`#08684F` in light mode), Public Sans and IBM Plex Mono. The
fonts and their SIL Open Font License texts are in `fonts/` and listed in `NOTICE`.
The existing content security policy keeps fonts and artwork on this origin.
`orbit.svg` supplies the decorative illustration. `favicon.svg` supplies the brand mark,
with `favicon.ico` and `apple-touch-icon.png` for other clients. The 1200 × 630
`og.png` is the social link preview.

The decision in “How it works” and the 12 of 12 bundled example count come from the
offline `mendari/portal-message-agent` demo. The website displays them as static text.
`tests/test_agent_provider.py` checks both against the bundled agent. The linked
published evaluation uses its own dataset.

Run the website checks from the repository root after `uv sync --locked`.
The browser tests serve `web/` locally and require Playwright Chromium.

```bash
uv run pytest tests/test_web_legal.py tests/test_site_commands.py tests/test_security_txt.py tests/test_agent_provider.py::test_the_landing_pages_example_is_the_demo_agents_decision
uv run pytest -m browser tests/browser/test_site.py
```

`.well-known/security.txt` (RFC 9116) names the repository's private vulnerability reporting form
as the security contact and links `SECURITY.md`. Its `Expires` is at most a year ahead: renew it
and deploy again before it passes (`tests/test_security_txt.py` fails 30 days before).
