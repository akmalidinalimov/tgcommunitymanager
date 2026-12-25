"""Hand-written posts, keyed by slot.

The Writer drafts every slot by default. That is right for an unattended week,
and wrong for a week the founders have written themselves — there was no way to
put a specific post into a specific slot, so a post crafted with a founder
existed only in a conversation and never reached the channel.

A planned post wins over the Writer for its slot. Everything downstream is
unchanged: it still goes for approval, still passes lint before it is offered,
still publishes through the same path. The only thing that changes is where the
words came from.

Lint runs here rather than at publish time on purpose. A hand-written post can
break the caption cap or carry a banned construction exactly like a generated
one, and finding that out at 10:00 on the day is finding out too late.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.text.lint import blockers, lint, opening_problems
from app.text.orthography import normalize_apostrophes

log = logging.getLogger("planned")

DEFAULT_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "planned_posts.yaml"


@dataclass(frozen=True)
class PlannedPost:
    slot_key: str
    kind: str
    text: str
    seed_comment: str = ""
    asset: str = ""
    """Media library id, or 'card' to render one. Empty means pick automatically."""
    assets: tuple[str, ...] = ()
    """Several library ids, published as one Telegram album.

    A comparison is one post with two pictures, not two posts. `asset` still
    works and is the common case; this is for the week where the whole point is
    seeing both at once."""
    card_text: str = ""
    """What the rendered card should say, when `asset: card`.

    Without this the card is derived from the post itself, whose first line
    becomes the headline — right for a technique post, wrong for a poll, where
    the question belongs on the card and the preamble does not."""
    note: str = ""
    admin_note: str = ""
    """One short line shown above the post when it is approved: what must be true
    before this may go out. Never published."""

    @property
    def digest(self) -> str:
        """Identity of what the file says. A post is rebuilt from the plan only
        when this changes, so a founder's own edit is not overwritten by the
        text it replaced."""
        return hashlib.sha256("\x00".join(
            (self.kind, self.text, self.seed_comment, self.asset, *self.assets, self.card_text)
        ).encode()).hexdigest()[:16]

    @property
    def problems(self) -> list[str]:
        out = [str(p) for p in blockers(lint(self.text))]
        # A hand-written post never reaches the Voice Critic, so the opening
        # rule has to be checked here or it binds nothing.
        out += [str(p) for p in blockers(opening_problems(self.text))]
        if self.seed_comment:
            out += [f"seed: {p}" for p in blockers(lint(self.seed_comment))]
        return out


def _read(source: Path) -> dict:
    import yaml

    return yaml.safe_load(source.read_text(encoding="utf-8")) or {}


#: The shipped plan never changes while the process runs, and it is consulted
#: several times per slot per pass. Reading it once also keeps the log readable:
#: the last 300 lines used to be almost entirely "3 planned post(s) loaded".
_cache: dict[tuple[str, int], tuple[dict[str, PlannedPost], tuple[date, date] | None]] = {}


def campaign(path: Path | None = None) -> tuple[date, date] | None:
    """The dates the plan covers completely, if it declares any.

    Inside them the plan is the whole calendar. A day with no post is a day off,
    not a gap for the Writer or the backup pool to fill.
    """
    source = path or DEFAULT_PATH
    if not source.is_file():
        return None
    load(source)
    return _cache[(str(source), source.stat().st_mtime_ns)][1]


def load(path: Path | None = None) -> dict[str, PlannedPost]:
    source = path or DEFAULT_PATH
    if not source.is_file():
        return {}
    key = (str(source), source.stat().st_mtime_ns)
    if key not in _cache:
        data = _read(source)
        span = data.get("campaign") or {}
        _cache[key] = (_parse(data), (
            date.fromisoformat(str(span["from"])), date.fromisoformat(str(span["to"]))
        ) if span else None)
    return dict(_cache[key][0])


def _parse(data: dict) -> dict[str, PlannedPost]:
    planned: dict[str, PlannedPost] = {}
    for slot_key, entry in (data.get("posts") or {}).items():
        post = PlannedPost(
            slot_key=slot_key,
            kind=entry.get("kind", "technique"),
            text=normalize_apostrophes((entry.get("text") or "").strip()),
            seed_comment=normalize_apostrophes((entry.get("seed_comment") or "").strip()),
            asset=entry.get("asset", ""),
            assets=tuple(entry.get("assets") or ()),
            card_text=normalize_apostrophes((entry.get("card_text") or "").strip()),
            note=entry.get("note", ""),
            admin_note=normalize_apostrophes((entry.get("admin_note") or "").strip()),
        )
        if not post.text:
            log.warning("planned post %s has no text; ignoring", slot_key)
            continue
        if post.problems:
            # Refused rather than published. A planned post that fails lint is a
            # mistake worth catching in review, not at the slot.
            log.error("planned post %s fails lint: %s", slot_key, "; ".join(post.problems))
            continue
        planned[slot_key] = post
    if planned:
        log.info("%s planned post(s) loaded", len(planned))
    return planned
