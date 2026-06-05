# /// script
# requires-python = ">=3.11"
# dependencies = ["fastmcp", "httpx", "beautifulsoup4", "lxml"]
# ///
"""
server.py - Fastmail *sanitizing* MCP proxy.

Talks JMAP directly to api.fastmail.com with a personal API token, fetches email
bodies, and returns them ALREADY sanitized via fastmail_clean.clean() - so the
model never sees raw HTML, tracking URLs, or invisible preview padding.

This is the piece the official Fastmail MCP server cannot do: it passes the
sender's text/plain through verbatim. Here we intercept in the retrieval path,
which is the only place a strip actually reduces tokens before they hit context.

RUN
    export FASTMAIL_API_TOKEN=fmu1-...        # Settings > Privacy & Security > API tokens
    uv run server.py                          # stdio transport (Claude Desktop / Code)

The standalone sanitizer ships in fastmail_clean.py; debug it with
`uv run fastmail_clean.py --selftest` (no token needed).
"""
from __future__ import annotations

import os
import subprocess
from typing import Any

import httpx
from fastmcp import FastMCP

from fastmail_clean import clean

SESSION_URL = "https://api.fastmail.com/jmap/session"


def _load_token() -> str:
    """FASTMAIL_API_TOKEN if set, else the macOS login keychain.

    The keychain item (service 'fastmail-clean-mcp') is readable without a prompt
    while you're signed in, so Claude Desktop can launch this server with a plain
    `uv run server.py` — no op/1Password in the hot path. The env var still wins
    when present (CI, overrides, the legacy op-run config). Returns "" on any
    failure (e.g. non-macOS), and JMAP() raises clearly if the token is empty.
    """
    tok = os.environ.get("FASTMAIL_API_TOKEN", "")
    if tok:
        return tok
    try:
        r = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", "fastmail-clean-mcp", "-w"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return ""


TOKEN = _load_token()
MAIL_CAP = "urn:ietf:params:jmap:mail"
CORE_CAP = "urn:ietf:params:jmap:core"

mcp = FastMCP("fastmail-clean")


class JMAP:
    """Minimal JMAP client: session bootstrap + a single batched call() helper."""

    def __init__(self, token: str) -> None:
        if not token:
            raise RuntimeError("FASTMAIL_API_TOKEN is not set")
        self._h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self._client = httpx.Client(timeout=30.0, headers=self._h)
        self._api_url: str | None = None
        self._account_id: str | None = None

    def _session(self) -> None:
        if self._api_url:
            return
        r = self._client.get(SESSION_URL)
        r.raise_for_status()
        s = r.json()
        self._api_url = s["apiUrl"]
        self._account_id = s["primaryAccounts"][MAIL_CAP]

    @property
    def account_id(self) -> str:
        self._session()
        assert self._account_id
        return self._account_id

    def call(self, method_calls: list[list[Any]]) -> list[list[Any]]:
        self._session()
        body = {"using": [CORE_CAP, MAIL_CAP], "methodCalls": method_calls}
        r = self._client.post(self._api_url, json=body)  # type: ignore[arg-type]
        r.raise_for_status()
        return r.json()["methodResponses"]


_jmap: JMAP | None = None


def jmap() -> JMAP:
    global _jmap
    if _jmap is None:
        _jmap = JMAP(TOKEN)
    return _jmap


def _mailbox_id(role: str) -> str | None:
    resp = jmap().call([["Mailbox/get", {"accountId": jmap().account_id, "ids": None}, "0"]])
    for mb in resp[0][1]["list"]:
        if mb.get("role") == role:
            return mb["id"]
    return None


def _pick_body(email: dict, *, head_chars: int | None) -> str:
    """Prefer text/plain; fall back to html. clean() handles HTML-stuffed text too."""
    values = email.get("bodyValues", {})

    def value_for(part_list: str) -> str | None:
        for part in email.get(part_list, []):
            pid = part.get("partId")
            if pid and pid in values:
                return values[pid]["value"]
        return None

    raw = value_for("textBody") or value_for("htmlBody") or ""
    is_html = bool(value_for("textBody") is None and value_for("htmlBody") is not None)
    return clean(raw, is_html=is_html, head_chars=head_chars)


_BODY_PROPS = ["partId", "type"]
_EMAIL_PROPS = ["id", "threadId", "subject", "from", "to", "receivedAt", "preview", "keywords"]


@mcp.tool
def list_folders() -> list[dict]:
    """List mailbox folders: id, name, role, totalEmails, unreadEmails."""
    resp = jmap().call([["Mailbox/get", {"accountId": jmap().account_id, "ids": None}, "0"]])
    return [
        {k: mb.get(k) for k in ("id", "name", "role", "totalEmails", "unreadEmails")}
        for mb in resp[0][1]["list"]
    ]


@mcp.tool
def search_email(text: str = "", in_mailbox: str | None = None, limit: int = 25) -> list[dict]:
    """Search emails. Returns summaries (subject/from/receivedAt/preview) - no bodies.

    text         full-text query (optional)
    in_mailbox   mailbox id to scope to (optional; use list_folders)
    limit        max results (1-50)
    """
    flt: dict[str, Any] = {}
    if text:
        flt["text"] = text
    if in_mailbox:
        flt["inMailbox"] = in_mailbox
    acc = jmap().account_id
    resp = jmap().call(
        [
            [
                "Email/query",
                {
                    "accountId": acc,
                    "filter": flt or None,
                    "sort": [{"property": "receivedAt", "isAscending": False}],
                    "limit": max(1, min(limit, 50)),
                },
                "0",
            ],
            [
                "Email/get",
                {
                    "accountId": acc,
                    "#ids": {"resultOf": "0", "name": "Email/query", "path": "/ids"},
                    "properties": _EMAIL_PROPS,
                },
                "1",
            ],
        ]
    )
    return resp[1][1]["list"]


@mcp.tool
def read_email(email_id: str, head_chars: int | None = None) -> dict:
    """Fetch ONE email with a fully sanitized body (HTML flattened, trackers and
    invisible padding stripped). Set head_chars to cap the body length.
    """
    acc = jmap().account_id
    resp = jmap().call(
        [
            [
                "Email/get",
                {
                    "accountId": acc,
                    "ids": [email_id],
                    "properties": _EMAIL_PROPS + ["textBody", "htmlBody", "bodyValues"],
                    "bodyProperties": _BODY_PROPS,
                    "fetchTextBodyValues": True,
                    "fetchHTMLBodyValues": True,
                },
                "0",
            ]
        ]
    )
    lst = resp[0][1]["list"]
    if not lst:
        return {"error": f"email {email_id} not found"}
    e = lst[0]
    return {
        "id": e["id"],
        "subject": e.get("subject"),
        "from": e.get("from"),
        "receivedAt": e.get("receivedAt"),
        "body": _pick_body(e, head_chars=head_chars),
    }


@mcp.tool
def triage_bulk(in_mailbox: str | None = None, limit: int = 50, head_chars: int = 600) -> list[dict]:
    """Bulk triage primitive: pull N emails with sanitized, head-truncated bodies
    in one shot. This is the call to stream into the context window for
    categorization - lean enough that a 50-email inbox stays well under budget.

    in_mailbox   mailbox id (defaults to the inbox)
    limit        number of emails (1-50)
    head_chars   chars of clean body to keep per email
    """
    acc = jmap().account_id
    mbox = in_mailbox or _mailbox_id("inbox")
    resp = jmap().call(
        [
            [
                "Email/query",
                {
                    "accountId": acc,
                    "filter": {"inMailbox": mbox} if mbox else None,
                    "sort": [{"property": "receivedAt", "isAscending": False}],
                    "limit": max(1, min(limit, 50)),
                },
                "0",
            ],
            [
                "Email/get",
                {
                    "accountId": acc,
                    "#ids": {"resultOf": "0", "name": "Email/query", "path": "/ids"},
                    "properties": _EMAIL_PROPS + ["textBody", "htmlBody", "bodyValues"],
                    "bodyProperties": _BODY_PROPS,
                    "fetchTextBodyValues": True,
                    "fetchHTMLBodyValues": True,
                },
                "1",
            ],
        ]
    )
    out = []
    for e in resp[1][1]["list"]:
        sender = (e.get("from") or [{}])[0]
        out.append(
            {
                "id": e["id"],
                "from": sender.get("email"),
                "subject": e.get("subject"),
                "receivedAt": e.get("receivedAt"),
                "flags": [k for k in (e.get("keywords") or {})],
                "body": _pick_body(e, head_chars=head_chars),
            }
        )
    return out


if __name__ == "__main__":
    mcp.run()
