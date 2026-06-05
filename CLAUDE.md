# fastmail-clean-mcp

A **sanitizing Fastmail MCP proxy**. It talks JMAP directly to `api.fastmail.com`
and returns email bodies already stripped of HTML, tracking URLs, and invisible
preview padding, so the model never pays for that noise.

## Why this exists

The official Fastmail MCP server (`https://api.fastmail.com/mcp`) is great
(OAuth, zero-maintenance, works on mobile) but it does **no body sanitization** -
it returns the sender's `text/plain` part verbatim. That part is frequently
garbage:

- **HTML-stuffed `text/plain`** (PayPal and many ESP/transactional senders dump
  full `<table>` + inline CSS into it). Measured: one "statement available" email
  = ~14,000 tokens for ~40 tokens of meaning (378x).
- **Tracking URLs**: the same ~900-char base64 click-tracker repeated a dozen
  times per email.
- **Invisible padding**: runs of U+034F / U+00AD used to blank the preview line;
  tiktoken expands a 59-char run into ~184 tokens.

A real strip can only reduce tokens if it happens *in the retrieval path*, before
the bytes enter the context window. The official server won't do it and exposes
no knob, so we intercept here. The goal is to stream full-ish bodies of an entire
inbox sweep into context and categorize with actual compute - not guess from
previews (which is never good enough) and not hard-pull raw bodies (which blows
up every time).

## Files

| file | role |
|------|------|
| `fastmail_clean.py` | pure-Python sanitizer. `clean()` is the whole point. Network-free; run `--selftest` to benchmark. |
| `server.py` | FastMCP server. JMAP client + tools: `list_folders`, `search_email`, `read_email`, `triage_bulk`. |

`server.py` imports `clean()` from `fastmail_clean.py`. Keep them in the same dir.

## Run

Both files use PEP 723 inline metadata, so `uv run` resolves deps automatically.
No venv to manage; **use `uv` only** (no pip / conda / pyenv).

```fish
# Debug the sanitizer with zero credentials (uses bundled fixtures):
uv run fastmail_clean.py --selftest

# Run the live server (stdio transport):
set -x FASTMAIL_API_TOKEN fmu1-...      # Settings > Privacy & Security > API tokens
uv run server.py
```

Wire it into Claude Code / Desktop as a custom MCP server pointing at
`uv run /abs/path/server.py`. Pull the token from 1Password rather than hardcoding.

## Sanitizer design (`clean()`)

Pipeline: detect-or-forced HTML -> BeautifulSoup(`lxml`) `get_text` -> strip
invisibles (explicit zero-width set + Unicode categories `Cf`/`Mn`) -> drop URLs
that are >`max_url_len` or carry tracker params (`euid`, `tuid`, `pid`,
`configId`, `ss_campaign*`, `utm_*`, `%opentrack%`, ...) while keeping short clean
links -> collapse whitespace -> optional `head_chars` truncation.

Knobs: `is_html` (force), `head_chars` (keep only the meaningful head),
`max_url_len` (default 80).

## Acceptance targets (from real inbox measurements)

- PayPal-class HTML-stuffed email: ~14,000 -> **< 100 tokens**.
- Airbnb-class padded marketing: ~1,000 -> **< 400**.
- Clean personal prose: unchanged (no false stripping).
- A 50-email inbox `triage_bulk` (head_chars=600): **< 20K tokens total**
  (vs ~83K raw), i.e. 500+ bodies fit a 200K window.

Current `--selftest` shows 37x on the PayPal fixture, 6.9x on padded, 1.0x on
clean prose. If a regression drops these, check `_TRACKER_PARAMS` and
`_looks_like_html` first.

## JMAP notes / gotchas

- Session: `GET https://api.fastmail.com/jmap/session` -> `apiUrl` +
  `primaryAccounts["urn:ietf:params:jmap:mail"]` for the account id.
- Bodies: `Email/get` with `fetchTextBodyValues` + `fetchHTMLBodyValues`, then map
  `textBody[].partId` / `htmlBody[].partId` into `bodyValues`. We prefer text,
  fall back to html, and `clean()` flattens HTML-stuffed text either way.
- **Calendar is not available** via API token (JMAP Calendars is still an IETF
  draft) - this proxy is mail-only by design. Keep the official server connected
  for calendar/contacts if needed.
- Respect rate limits; `triage_bulk` batches query+get into one request.

## Invariants

Load-bearing for *this* design; if you fork toward a different goal, change them
deliberately:

- **Read-only.** No send/move/flag/delete tools — the official Fastmail server
  owns writes; this proxy only reads and sanitizes. A write tool here defeats
  the point of running the two side by side.
- **Mail-only.** No calendar/contacts (JMAP Calendars is still an IETF draft,
  unavailable via API token anyway).
- **Sanitize in the retrieval path.** The token win exists only because
  `clean()` runs before bytes enter context. Don't move it downstream.
- **`uv` only.** PEP 723 inline metadata is the whole dependency story; no
  pip/conda/pyenv/venv.

## Roadmap

- Tune `_TRACKER_PARAMS` against more senders (Mailchimp `mc_*`, SparkPost,
  SendGrid `wf/open`). Add domains to a denylist if URL-length heuristic misses.
- Consider `multipart/alternative` edge cases where the only part is HTML with a
  useless text/plain stub - currently handled by the html fallback.
- Optional: a `clean_thread` tool over `Thread/get` for full-conversation review.
- Optional: emit a token estimate per body (import tiktoken lazily) for metering.
