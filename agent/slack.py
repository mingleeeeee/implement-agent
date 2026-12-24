"""Slack incoming-webhook posts, laid out like the review agent's cards. A failed post is logged and never stops the run.

A card is: a header (emoji + short title), one context line naming the run (agent · run id · task · PR link),
the body in sections, and an optional context line of facts (cost, turns, time). `text` carries a plain fallback.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

SECTION_MAX = 2900   # Slack: 3000 characters per section text
HEADER_MAX = 150     # Slack: 150 characters per header


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _esc(text) -> str:
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def neutralize_mentions(text: str) -> str:
    """Posts must never ping: <!channel>, <!here>, <@U…> (for example in Claude's own text) become inert."""
    return (text or "").replace("<!", "&lt;!").replace("<@", "&lt;@")


def run_line(state: dict) -> str:
    """The context line under the header: which agent, which run, which task, which PR."""
    parts = ["🤖 *implement-agent*", f"`{_esc(state.get('run_id', ''))}`", _esc(state.get("title") or "task")]
    if state.get("pr_url") and state.get("pr_number"):
        parts.append(f"<{state['pr_url']}|PR #{state['pr_number']}>")
    return "  ·  ".join(parts)


def _sections(body: str) -> list[dict]:
    """The body split over as many sections as Slack's 3000-character limit needs (at line breaks when it can)."""
    out, text = [], (body or "").strip()
    while text:
        if len(text) <= SECTION_MAX:
            chunk, text = text, ""
        else:
            cut = text.rfind("\n", 0, SECTION_MAX - 10)
            cut = cut if cut > SECTION_MAX // 2 else SECTION_MAX - 10
            chunk, text = text[:cut], text[cut:].lstrip("\n")
            if chunk.count("```") % 2:          # never leave a code block open across sections
                chunk += "\n```"
                text = "```\n" + text
        out.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk}})
    return out


def fallback_text(state: dict, title: str, body: str = "", facts=()) -> str:
    """Plain text of a card: the notification preview, and what is sent if Slack refuses the blocks."""
    head = f"{title}  ·  implement-agent `{state.get('run_id', '')}` · {state.get('title') or 'task'}"
    full = "\n".join(x for x in (head, (body or "").strip(), "  ·  ".join(facts or ())) if x)
    return _cut(neutralize_mentions(full), 3800)


def card(state: dict, title: str, body: str = "", facts=()) -> dict:
    """The webhook payload for one card. `title` is plain text (emoji shortcodes work, mrkdwn does not)."""
    title = " ".join(str(title or "").split()) or "update"
    body = neutralize_mentions(body or "")
    facts = [neutralize_mentions(str(f)) for f in facts or () if f]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": _cut(title, HEADER_MAX), "emoji": True}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": run_line(state)}]},
    ]
    blocks += _sections(body)[:45]
    if facts:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": _cut("  ·  ".join(facts), SECTION_MAX)}]})
    return {"text": fallback_text(state, title, body, facts), "blocks": blocks,
            "unfurl_links": False, "unfurl_media": False}


def _send(webhook: str, data: dict, opener) -> int:
    req = urllib.request.Request(webhook, data=json.dumps(data).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener(req, timeout=20) as resp:
            return int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as e:
        return int(e.code)


def post(webhook: str | None, state: dict, title: str, body: str = "", facts=(), opener=urllib.request.urlopen) -> bool:
    if not webhook:
        print("slack: SLACK_WEBHOOK_URL not set, message not sent", file=sys.stderr)
        return False
    if not webhook.startswith("https://hooks.slack.com/"):
        print("slack: SLACK_WEBHOOK_URL is not a hooks.slack.com URL, message not sent", file=sys.stderr)
        return False
    data = card(state, title, body, facts)
    try:
        status = _send(webhook, data, opener)
        if status == 400:   # Slack refused the layout: still deliver the text version
            data = {k: v for k, v in data.items() if k != "blocks"}
            status = _send(webhook, data, opener)
    except Exception as e:  # noqa: BLE001 - progress posts must never fail the run
        print(f"slack: post failed: {type(e).__name__}", file=sys.stderr)
        return False
    ok = 200 <= status < 300
    if not ok:
        print("slack: post was refused", file=sys.stderr)
    return ok
