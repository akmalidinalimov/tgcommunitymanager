"""The one piece of formatting a post or a reply may carry: a copyable block.

A ready prompt is the most useful thing this channel gives away, and on a phone it
is only useful if one tap copies it. Text is stored with ``` fences — readable in
the plan file, survives an edit — and becomes a Telegram <pre> only at send time.

Everything outside the fence is escaped, so model-written or hand-typed text can
never break Telegram's HTML parser and lose the message.
"""

from __future__ import annotations

import re
from html import escape

FENCE = re.compile(r"```\s*\n?(.*?)\n?\s*```", re.DOTALL)


def has_block(text: str) -> bool:
    return bool(FENCE.search(text or ""))


def to_html(text: str) -> str:
    out, last = [], 0
    for m in FENCE.finditer(text):
        out.append(escape(text[last:m.start()], quote=False))
        out.append(f"<pre>{escape(m.group(1), quote=False)}</pre>")
        last = m.end()
    out.append(escape(text[last:], quote=False))
    return "".join(out)


def from_message(text: str, entities: list[dict] | None) -> str:
    """Put the fences back into a message a founder typed or pasted.

    Telegram strips the markers and reports the block as an entity, with offsets
    counted in UTF-16 units. Without this, correcting one word of a post with a
    prompt in it would silently turn the prompt into ordinary text.
    """
    blocks = [e for e in entities or [] if e.get("type") == "pre"]
    if not blocks:
        return text
    raw = text.encode("utf-16-le")
    for e in sorted(blocks, key=lambda e: -e["offset"]):
        start, end = e["offset"] * 2, (e["offset"] + e["length"]) * 2
        raw = (raw[:start] + "```\n".encode("utf-16-le") + raw[start:end]
               + "\n```".encode("utf-16-le") + raw[end:])
    return raw.decode("utf-16-le")
