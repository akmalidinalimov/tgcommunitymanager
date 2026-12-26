"""The shipped January plan, run through the real publisher from first post to last."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest

from app.agents.guard import problems
from app.media.library import get as asset
from app.runtime import Runtime
from app.spine.planned import campaign, load
from app.spine.scheduler import slot_from_key
from app.spine.states import State
from app.spine.store import Store
from app.text.lint import unsupported_numbers
from app.text.markup import to_html
from tests.test_desk import press
from tests.test_runtime import BOT, CHANNEL, FakeAPI, SETTINGS, TASHKENT

FIRST, LAST = campaign()
PLAN = {k: p for k, p in load().items() if FIRST <= slot_from_key(k).at.date() <= LAST}


def test_the_whole_plan_loads():
    """load() drops what fails lint, so a typo would quietly cost an evening."""
    import yaml

    from app.spine.planned import DEFAULT_PATH

    written = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))["posts"]
    assert set(load()) == set(written) and len(PLAN) == 31


@pytest.mark.parametrize("key", sorted(PLAN))
def test_every_post_is_safe_to_publish(key):
    post = PLAN[key]
    assert asset(post.asset).path.is_file()
    assert len(to_html(post.text)) < 950, "header and note must still fit in one caption"
    assert not problems(post.text), "only our own links and accounts"
    claims = [c for c in unsupported_numbers(post.text, {"747 kishi"})
              if not re.match(r"\d\. ", c)]   # "1. Mijoz…" is a numbered step
    assert not claims
    assert len(post.admin_note) <= 80


def test_no_post_gives_a_live_date_before_the_founders_do():
    for key, post in PLAN.items():
        assert not re.search(r"yanvar|chorshanba|\d\d:\d\d", post.text + post.seed_comment, re.I), key
        assert not post.asset.startswith("efir-"), "the posters carry the dates in type"
    assert all(slot_from_key(k).at.hour == 21 for k in PLAN)


def test_approved_posts_go_out_once_each_at_their_own_time(tmp_path, monkeypatch):
    clock = {"now": datetime(2026, 12, 26, 12, 0, tzinfo=TASHKENT)}
    for name in ("app.runtime.now_tashkent", "app.desk.now_tashkent"):
        monkeypatch.setattr(name, lambda *a: clock["now"])
    monkeypatch.setattr("app.runtime.due_slots", lambda last, slots=None: (
        [s for s in slots if last < s.at <= clock["now"]], []))
    monkeypatch.setattr("app.runtime.slots_needing_approval", lambda *a, **k: [])
    rt = Runtime(settings=SETTINGS, store=Store(tmp_path / "c.db"), api=FakeAPI(), bot_id=BOT)
    rt.store.last_seen = clock["now"]
    rt.prepare_upcoming()
    for key in PLAN:
        rt.handle_update(press(f"ok:{key}"))

    published = {}
    while clock["now"].date() <= LAST:
        clock["now"] += timedelta(minutes=5)
        before = len(rt.api.sent)
        rt.publish_due()
        for s in rt.api.sent[before:]:
            if s["chat_id"] == CHANNEL:
                published.setdefault(s["text"], []).append(clock["now"])

    assert len(published) == 31 and all(len(v) == 1 for v in published.values())
    for key, post in PLAN.items():
        text = to_html(post.text) if "```" in post.text else post.text
        assert timedelta(0) <= published[text][0] - slot_from_key(key).at < timedelta(minutes=5)
        assert rt.store.get_content(key).state is State.PUBLISHED
