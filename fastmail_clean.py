# /// script
# requires-python = ">=3.11"
# dependencies = ["beautifulsoup4", "lxml"]
# ///
"""
fastmail_clean.py - sanitize email bodies for token-efficient LLM ingestion.

WHY THIS EXISTS
---------------
Fastmail's JMAP API (and the official Fastmail MCP server built on it) return the
sender's text/plain MIME part *verbatim*. There is no server-side sanitization.
Three failure modes blow up the context window:

  1. HTML-stuffed text/plain. Many ESP/transactional senders (PayPal, etc.) put
     full HTML - <table> scaffolding, inline CSS, image tags - into the text/plain
     part. Measured: a single "your statement is available" email = ~14,000 tokens
     for ~40 tokens of meaning (378x blowup).
  2. Tracking URLs. The same 900-char base64 click-tracker repeated a dozen times
     (euid=, tuid=, pid=, configId=, ss_campaign=, %opentrack%, ...).
  3. Invisible preview padding. Runs of U+034F (combining grapheme joiner) and
     U+00AD (soft hyphen) that marketers use to blank the inbox preview line.
     tiktoken expands a 59-char run into ~184 tokens.

clean() collapses all three to plain text. Pure Python, no network. Import it,
or run `uv run fastmail_clean.py --selftest` to benchmark on bundled fixtures.
"""
from __future__ import annotations

import re
import unicodedata

# --- URL / tracker handling -------------------------------------------------
# Query params whose presence marks a URL as pure noise regardless of length.
_TRACKER_PARAMS = re.compile(
    r"(?:[?&])(?:utm_[a-z]+|euid|tuid|pid|configId|mc_eid|mc_cid|s_id|ct|"
    r"ss_source|ss_campaign\w*|ss_email\w*|src_section)=",
    re.I,
)
_URL = re.compile(r"https?://[^\s<>()\[\]\"']+", re.I)
_ANGLE_URL = re.compile(r"<https?://[^>]+>")          # plaintext senders wrap links in <...>
_OPENTRACK = re.compile(r"%opentrack%")

# --- invisible padding ------------------------------------------------------
# Explicit zero-width / soft-hyphen / filler codepoints. Combined with a
# Unicode-category sweep (Cf = format, Mn = nonspacing mark) for completeness.
_ZERO_WIDTH = {
    0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF,   # ZWSP, ZWNJ, ZWJ, word-joiner, BOM
    0x00AD,                                    # soft hyphen
    0x034F,                                    # combining grapheme joiner (the big one)
    0x115F, 0x1160, 0x3164, 0xFFA0,            # Hangul filler family
}

# --- HTML detection ---------------------------------------------------------
_HTML_HINT = re.compile(r"<\s*(table|div|span|td|tr|tbody|html|body|a\s|img\s|style|p\s|br\b)", re.I)


def _looks_like_html(s: str) -> bool:
    """A text/plain part that is actually HTML (the PayPal failure mode)."""
    return bool(_HTML_HINT.search(s)) or s.count("<") > 15


def _html_to_text(s: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(s, "lxml")
    for tag in soup(["style", "script", "head", "title", "noscript"]):
        tag.decompose()
    return soup.get_text(separator=" ")


def _strip_invisibles(s: str) -> str:
    out = []
    for ch in s:
        if ord(ch) in _ZERO_WIDTH:
            continue
        if unicodedata.category(ch) in ("Cf", "Mn"):
            continue
        out.append(ch)
    return "".join(out)


def _kill_tracking_urls(s: str, max_url_len: int) -> str:
    s = _ANGLE_URL.sub(" ", s)
    s = _OPENTRACK.sub(" ", s)

    def repl(m: re.Match) -> str:
        url = m.group(0)
        if len(url) > max_url_len or _TRACKER_PARAMS.search(url):
            return " "          # drop noise; keep short, clean links
        return url

    return _URL.sub(repl, s)


def clean(
    body: str,
    *,
    is_html: bool = False,
    head_chars: int | None = None,
    max_url_len: int = 80,
) -> str:
    """Return token-lean plain text from an email body.

    body         raw text/plain or text/html part
    is_html      force HTML handling; otherwise auto-detected via _looks_like_html
    head_chars   if set, keep only the first N chars of useful text (the
                 "meaningful head" - usually plenty for triage/categorization)
    max_url_len  URLs longer than this, or carrying tracker params, are dropped
    """
    if is_html or _looks_like_html(body):
        body = _html_to_text(body)
    body = _strip_invisibles(body)
    body = _kill_tracking_urls(body, max_url_len=max_url_len)
    body = re.sub(r"[ \t\u00a0]+", " ", body)
    body = re.sub(r" *\n *", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if head_chars is not None:
        body = body[:head_chars].rstrip()
    return body


# ============================================================================
# selftest / benchmark   ->   uv run fastmail_clean.py --selftest
# ============================================================================
_PAYPAL_URL = (
    "https://data.service.paypal.com/ee/v1/click?params=v1.Qz7mK2pX9rLnT4vWbYcH8dF"
    "gJsNxAe6uPkZ3wRtVyB1iMoCqEgL5hDnXfUaShJ7Tr2WkYpRb4MtZ9vCxQwErTyUiOpAsDfGhJkLn"
    "&pid=v1.Rk4pNvX8mLqZ2cHbWtYdJ&tuid=a1b2c3d4e5f60718293a4b5c&configId=9f8e7d6c"
)

_FIXTURES = {
    "padded_marketing (Airbnb-class)": (
        "Guests can pay for additional flexibility "
        + ("\u034f " * 59)
        + "%opentrack%  <https://www.airbnb.com/?src_section=12246&euid=3758d64c> "
        "Introducing extended cancellation. Starting June 3, we are testing a new "
        "policy option where guests can add flexibility and your earnings are protected."
    ),
    "html_stuffed_text_plain (PayPal-class)": (
        '<table cellpadding="0"><tbody><tr><td style="padding:0px;">'
        '<a href="' + _PAYPAL_URL + '"><img src="' + _PAYPAL_URL + '"></a>'
        "Jordan Avery, your April account statement is available. View it online."
        '<a href="' + _PAYPAL_URL + '">Recover them here</a>'
        '<a href="' + _PAYPAL_URL + '">Help</a><a href="' + _PAYPAL_URL + '">Security</a>'
        "</td></tr></tbody></table>"
    ),
    "clean_prose (personal)": (
        "Thanks Riley! Great catching up earlier. I'll circle back once we're closer "
        "to launch — and thanks again for passing along the details along. Best, Sam"
    ),
}


def _selftest() -> None:
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        ntok = lambda s: len(enc.encode(s))  # noqa: E731
        tk = "tiktoken cl100k_base"
    except Exception:
        ntok = lambda s: max(1, len(s) // 4)  # noqa: E731
        tk = "chars/4 fallback"

    print(f"tokenizer: {tk}\n")
    print(f"{'fixture':<40} {'raw':>8} {'clean':>8} {'reduction':>10}")
    print("-" * 70)
    total_raw = total_clean = 0
    for name, raw in _FIXTURES.items():
        c = clean(raw)
        r_tok, c_tok = ntok(raw), ntok(c)
        total_raw += r_tok
        total_clean += c_tok
        print(f"{name:<40} {r_tok:>8} {c_tok:>8} {r_tok / max(c_tok, 1):>9.1f}x")
    print("-" * 70)
    print(f"{'TOTAL':<40} {total_raw:>8} {total_clean:>8} {total_raw / max(total_clean,1):>9.1f}x")
    print("\nSample clean() output (PayPal-class):")
    print("  " + clean(_FIXTURES["html_stuffed_text_plain (PayPal-class)"]))


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        _selftest()
    else:
        print("usage: uv run fastmail_clean.py --selftest")
