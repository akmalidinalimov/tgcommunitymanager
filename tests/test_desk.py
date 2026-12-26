"""The button menu: what each press does, and who may press."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import pytest

from app import desk as desk_module
from app.agents.replier import Draft
from app.config import Settings
from app.desk import MENU, PLAN, QUESTIONS, STATUS, TRY, WAITING
from app.runtime import Runtime
from app.spine.planned import PlannedPost
from app.spine.states import Content, State
from app.spine.store import Store
from tests.test_runtime import (
    ADMIN, BOT, CHANNEL, FakeAPI, GROUP, SETTINGS, TASHKENT, auto_forward,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=TASHKENT)
FIRST, LIVE, LATER = "2026-12-26_21:00", "2027-01-06_12:00", "2027-01-08_21:00"


@pytest.fixture
def clock(monkeypatch):
    state = {"now": NOW}
    for module in ("app.runtime", "app.desk"):
        monkeypatch.setattr(f"{module}.now_tashkent", lambda *a: state["now"])
    monkeypatch.setattr("app.spine.scheduler.datetime", type(
        "Frozen", (datetime,), {"now": classmethod(lambda cls, tz=None: state["now"])}))
    return state


@pytest.fixture
def plan(monkeypatch):
    posts = {k: PlannedPost(slot_key=k, kind="technique", text=f"{t}\n\nMatn.", asset="card",
                            admin_note=n)
             for k, t, n in ((FIRST, "Birinchi post", ""), (LIVE, "Bugun efir", "Havola tayyormi?"),
                             (LATER, "Uchinchi post", ""))}
    monkeypatch.setattr("app.runtime.load_planned", lambda: posts)
    monkeypatch.setattr("app.desk.load_planned", lambda: posts)
    monkeypatch.setattr("app.runtime.campaign", lambda: (NOW.date(), datetime(2027, 2, 1).date()))
    return posts


@pytest.fixture
def rt(tmp_path, clock, plan):
    r = Runtime(settings=SETTINGS, store=Store(tmp_path / "d.db"), api=FakeAPI(), bot_id=BOT)
    r.handle_update(auto_forward())
    r.prepare_upcoming()
    r.api.sent.clear()
    return r


def says(text, user_id=ADMIN, **extra):
    return {"update_id": 1, "message": {
        "message_id": 9, "chat": {"id": user_id, "type": "private"},
        "from": {"id": user_id, "is_bot": False, "first_name": "Akmal"}, "text": text, **extra}}


def press(data, user_id=ADMIN, message_id=77):
    return {"update_id": 2, "callback_query": {
        "id": "q", "data": data, "from": {"id": user_id},
        "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}}}}


def labels(sent):
    return [b["text"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]


def labels_data(sent):
    return [b["callback_data"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]


# --- the plan ---------------------------------------------------------------


def test_a_new_plan_is_announced_once_with_the_menu(tmp_path, clock, plan):
    r = Runtime(settings=SETTINGS, store=Store(tmp_path / "n.db"), api=FakeAPI(), bot_id=BOT)
    r.prepare_upcoming()
    assert any(s.get("reply_markup") == MENU for s in r.api.sent)
    assert sum("3 ta yangi post" in s["text"] for s in r.api.sent) == 1
    cards = [s for s in r.api.sent if s.get("media_kind")]
    assert len(cards) == 1, "only the post inside the horizon arrives as a card"

    r.api.sent.clear()
    r.prepare_upcoming()
    assert r.api.sent == [], "the same plan must not be announced or resent every pass"


def test_the_plan_button_lists_every_post_in_order(rt):
    rt.handle_update(says(PLAN))
    sent = rt.api.sent[-1]
    rows = labels(sent)
    assert "3 ta post" in sent["text"]
    assert [r.split("· ")[-1] for r in rows[:3]] == ["Birinchi post", "Bugun efir", "Uchinchi post"]
    assert "Sha 26.12" in rows[0] and "Cho 06.01 · 12:00" in rows[1]


def test_opening_a_post_shows_it_as_it_will_look(rt):
    rt.handle_update(press(f"vw:{LIVE}"))
    sent = rt.api.sent[-1]
    assert sent["media_kind"] == "card" and "Bugun efir\n\nMatn." in sent["text"]
    assert "Havola tayyormi?" in sent["text"], "what must be true first is shown"
    assert "✅ Tasdiqlash" in labels(sent)


def test_every_callback_fits_telegrams_cap(rt):
    for data in (f"vw:{LIVE}", f"mv:{LIVE}"):
        rt.handle_update(press(data))
        for row in rt.api.sent[-1]["reply_markup"]["inline_keyboard"]:
            for b in row:
                assert len(b.get("callback_data", "").encode()) <= 64


def test_approve_then_publish_exactly_that(rt, clock):
    rt.store.last_seen = NOW
    rt.handle_update(press(f"ok:{FIRST}"))
    assert rt.store.get_content(FIRST).state is State.SCHEDULED
    assert "↩️ Tasdiqni qaytarib olish" in labels(rt.api.last_edit)

    clock["now"] = NOW.replace(hour=21, minute=0, second=5)
    rt.publish_due()
    out = [s for s in rt.api.sent if s["chat_id"] == CHANNEL]
    assert [s["text"] for s in out] == ["Birinchi post\n\nMatn."]
    assert rt.store.get_content(FIRST).state is State.PUBLISHED

    clock["now"] = NOW.replace(hour=21, minute=1)
    rt.publish_due()
    assert len([s for s in rt.api.sent if s["chat_id"] == CHANNEL]) == 1, "published twice"


def test_an_unapproved_planned_post_leaves_the_evening_quiet(rt, clock):
    """No old backup post in place of a dated one, and the founders are told."""
    rt.store.add_backup("ESKI ZAXIRA POST")
    rt.store.last_seen = NOW
    clock["now"] = NOW.replace(hour=21, minute=0, second=5)
    rt.publish_due()
    assert not [s for s in rt.api.sent if s["chat_id"] == CHANNEL]
    assert any("chiqmadi" in s["text"] and s["chat_id"] == ADMIN for s in rt.api.sent)


def test_a_day_without_a_post_is_a_day_off(rt, clock, monkeypatch):
    rt.store.add_backup("ESKI ZAXIRA POST")
    monkeypatch.setattr("app.runtime.write_post",
                        lambda *a, **k: pytest.fail("the Writer must not fill the plan's own dates"))
    clock["now"] = datetime(2027, 1, 2, 12, 0, tzinfo=TASHKENT)
    rt.store.last_seen = clock["now"]
    rt.prepare_upcoming()
    clock["now"] = datetime(2027, 1, 2, 21, 0, 5, tzinfo=TASHKENT)
    rt.publish_due()
    assert not [s for s in rt.api.sent if s["chat_id"] == CHANNEL]


def test_a_post_at_its_own_hour_goes_out_then(rt, clock):
    """12:00 is not on the daily grid. The live announcement still leaves at 12:00."""
    rt.handle_update(press(f"ok:{LIVE}"))
    rt.store.last_seen = datetime(2027, 1, 6, 11, 59, tzinfo=TASHKENT)
    clock["now"] = datetime(2027, 1, 6, 12, 0, 3, tzinfo=TASHKENT)
    rt.publish_due()
    assert [s["text"] for s in rt.api.sent if s["chat_id"] == CHANNEL] == ["Bugun efir\n\nMatn."]


def test_an_ignored_post_is_mentioned_once_more(rt, clock):
    clock["now"] = NOW.replace(hour=18, minute=30)
    rt.push_cards()
    rt.push_cards()
    reminders = [s for s in rt.api.sent if "hali tasdiqlanmagan" in s["text"]]
    assert len(reminders) == 1


# --- changing a post --------------------------------------------------------


def test_editing_from_the_button_survives_the_next_pass(rt):
    """The plan file used to win back the slot within fifteen minutes."""
    rt.handle_update(press(f"ed:{FIRST}"))
    rt.handle_update(says("Men oʻzgartirgan matn"))
    rt.prepare_upcoming()
    content = rt.store.get_content(FIRST)
    assert content.text == "Men oʻzgartirgan matn"
    assert content.state is State.PENDING_APPROVAL


def test_a_changed_plan_file_still_replaces_an_unapproved_post(rt, plan):
    plan[FIRST] = PlannedPost(slot_key=FIRST, kind="technique", text="Yangi reja matni", asset="card")
    rt.prepare_upcoming()
    assert rt.store.get_content(FIRST).text == "Yangi reja matni"


def test_a_post_taken_out_of_the_plan_leaves_the_schedule_unless_approved(rt, plan):
    keys = sorted(plan)
    rt.handle_update(press(f"ok:{keys[1]}"))
    gone = {k: plan.pop(k) for k in keys[1:3]}
    rt.prepare_upcoming()
    ahead = [c.slot_key for c, _ in rt.desk.upcoming()]
    assert keys[0] in ahead and keys[1] in ahead and keys[2] not in ahead

    plan.update(gone)
    rt.prepare_upcoming()
    assert rt.store.get_content(keys[2]).state is State.PENDING_APPROVAL, "and it can come back"


def test_an_approved_post_is_offered_its_new_text_and_never_swapped(rt, plan):
    rt.handle_update(press(f"ok:{FIRST}"))
    plan[FIRST] = PlannedPost(slot_key=FIRST, kind="technique", text="Jonliroq matn", asset="card")
    rt.api.sent.clear()
    rt.prepare_upcoming()
    rt.prepare_upcoming()
    offers = [s for s in rt.api.sent if "yangi matni tayyor" in s["text"]]
    assert len(offers) == 1, "said once, not every pass"
    kept = rt.store.get_content(FIRST)
    assert kept.text.startswith("Birinchi post") and kept.state is State.SCHEDULED

    rt.handle_update(press(labels_data(offers[0])[0]))
    taken = rt.store.get_content(FIRST)
    assert taken.text == "Jonliroq matn"
    assert taken.state is State.PENDING_APPROVAL and taken.approved_by is None


def test_an_edit_keeps_a_copyable_prompt(rt):
    rt.handle_update(press(f"ed:{FIRST}"))
    text = "Sarlavha 🙂\n\nMen <kafe> ochdim"
    start = len("Sarlavha 🙂\n\n".encode("utf-16-le")) // 2
    rt.handle_update(says(text, entities=[{"type": "pre", "offset": start, "length": len("Men <kafe> ochdim")}]))
    assert rt.store.get_content(FIRST).text == "Sarlavha 🙂\n\n```\nMen <kafe> ochdim\n```"
    assert "<pre>Men &lt;kafe&gt; ochdim</pre>" in rt.api.sent[-1]["text"]


def test_a_removed_post_stays_removed_and_can_come_back(rt):
    rt.handle_update(press(f"no:{FIRST}"))
    rt.prepare_upcoming()
    assert rt.store.get_content(FIRST).state is State.REJECTED
    rt.handle_update(press(f"re:{FIRST}"))
    assert rt.store.get_content(FIRST).state is State.PENDING_APPROVAL


def test_an_approved_post_cannot_be_changed_until_it_is_taken_back(rt):
    rt.handle_update(press(f"ok:{FIRST}"))
    rt.handle_update(press(f"ed:{FIRST}"))
    assert "qaytarib" in rt.api.answered[-1][1]
    rt.handle_update(press(f"re:{FIRST}"))
    content = rt.store.get_content(FIRST)
    assert content.state is State.PENDING_APPROVAL and content.approved_by is None


def test_moving_changes_the_time_and_not_the_post(rt, clock):
    rt.handle_update(press(f"mv:{FIRST}"))
    options = [b["callback_data"] for row in rt.api.sent[-1]["reply_markup"]["inline_keyboard"]
               for b in row]
    assert f"mt:{FIRST}|12271000" in options
    assert not any("|12261000" in o for o in options), "an hour already gone was offered"

    rt.handle_update(press(f"mt:{FIRST}|12271000"))
    rt.handle_update(press(f"ok:{FIRST}"))
    rt.store.last_seen = NOW
    clock["now"] = NOW.replace(hour=21, minute=0, second=5)
    rt.publish_due()
    assert not [s for s in rt.api.sent if s["chat_id"] == CHANNEL], "went out at the old time"
    clock["now"] = datetime(2026, 12, 27, 10, 0, 5, tzinfo=TASHKENT)
    rt.publish_due()
    assert len([s for s in rt.api.sent if s["chat_id"] == CHANNEL]) == 1


def test_moving_across_the_new_year(rt):
    rt.handle_update(press(f"mt:{FIRST}|01022100"))
    assert rt.store.get_content(FIRST).publish_at == datetime(2027, 1, 2, 21, 0, tzinfo=TASHKENT)


def test_two_posts_cannot_share_a_moment(rt):
    rt.handle_update(press(f"mt:{FIRST}|01061200"))
    assert "boshqa post bor" in rt.api.answered[-1][1]
    assert rt.store.get_content(FIRST).publish_at is None


# --- who may ----------------------------------------------------------------


@pytest.mark.parametrize("data", [f"ok:{FIRST}", f"no:{FIRST}", f"ed:{FIRST}", f"re:{FIRST}",
                                  f"mt:{FIRST}|12271000", "rs", "ps", "iv", "qx:all", f"vw:{FIRST}",
                                  f"nw:{FIRST}"])
def test_a_stranger_can_press_nothing(rt, data):
    before = rt.store.get_content(FIRST)
    rt.handle_update(press(data, user_id=4242))
    after = rt.store.get_content(FIRST)
    assert (after.state, after.publish_at) == (before.state, before.publish_at)
    assert rt.api.sent == [] and "ruxsat" in rt.api.answered[-1][1]


def test_a_stranger_who_opens_the_bot_sees_only_the_way_to_the_channel(rt):
    rt.handle_update(says("/start", user_id=4242))
    assert [s["chat_id"] for s in rt.api.sent] == [4242]
    assert "Bepul diagnostika" in labels(rt.api.sent[0])
    rt.api.sent.clear()
    for text in (PLAN, STATUS, "/davom", "/holat"):
        rt.handle_update(says(text, user_id=4242))
    assert rt.api.sent == []


def test_an_invited_partner_gets_the_same_desk_and_the_link_dies(rt):
    rt.handle_update(press("iv"))
    link = rt.api.sent[-1]["text"].split("start=")[1].split()[0]
    rt.handle_update(says(f"/start {link}", user_id=4242))
    assert rt.desk.is_admin(4242)
    assert any("Akmal" in s["text"] and s["chat_id"] == ADMIN for s in rt.api.sent)
    rt.handle_update(press(f"ok:{FIRST}", user_id=4242))
    assert rt.store.get_content(FIRST).approved_by == 4242

    rt.handle_update(says(f"/start {link}", user_id=777))
    assert not rt.desk.is_admin(777), "the link worked twice"

    rt.handle_update(press("rm:4242"))
    assert not rt.desk.is_admin(4242)


def test_an_old_or_invented_invitation_is_refused(rt):
    rt.store.set_runtime("invite:old", str(time.time() - 25 * 3600))
    for token in ("inv-old", "inv-nope", "inv-"):
        rt.handle_update(says(f"/start {token}", user_id=4242))
    assert not rt.desk.is_admin(4242)


# --- pause ------------------------------------------------------------------


def test_the_button_turns_publishing_on_even_when_configuration_paused_it(tmp_path, clock, plan):
    settings = Settings(**{**SETTINGS.__dict__, "publishing_paused": True})
    r = Runtime(settings=settings, store=Store(tmp_path / "p.db"), api=FakeAPI(), bot_id=BOT)
    assert r.paused
    r.handle_update(says(STATUS))
    assert "▶️ Chop etishni yoqish" in labels(r.api.sent[-1])
    r.handle_update(press("rs"))
    assert not r.paused
    r.handle_update(press("ps"))
    assert r.paused


def test_nothing_from_the_pause_is_published_when_it_ends(rt, clock):
    rt.handle_update(press(f"ok:{FIRST}"))
    rt.store.last_seen = NOW
    rt.set_paused(True)
    clock["now"] = NOW.replace(hour=22)
    rt.set_paused(False)
    clock["now"] = NOW.replace(hour=22, minute=1)
    rt.publish_due()
    assert not [s for s in rt.api.sent if s["chat_id"] == CHANNEL]


# --- questions and practice -------------------------------------------------


def ask_in_group(rt, monkeypatch, text="Bu qanday qilingan?", mid=90):
    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: Draft(
        action="escalate", draft="", grounded_on=[], reasoning="?", needs_from_founders="savol"))
    rt.handle_update({"update_id": mid, "message": {
        "message_id": mid, "chat": {"id": GROUP, "type": "supergroup"},
        "from": {"id": 555, "is_bot": False, "first_name": "Dilnoza"},
        "message_thread_id": 3, "text": text, "date": int(time.time())}})


def test_a_question_is_answered_from_the_button(rt, monkeypatch):
    ask_in_group(rt, monkeypatch)
    rt.api.sent.clear()
    rt.handle_update(says(QUESTIONS))
    row = rt.api.sent[-1]
    assert "Dilnoza" in row["text"] and "Bu qanday qilingan?" in row["text"]
    answer = row["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    rt.handle_update(press(answer))
    rt.handle_update(says("Telefonda, bitta kadrda."))
    out = [s for s in rt.api.sent if s["chat_id"] == GROUP]
    assert out[-1]["text"] == "Telefonda, bitta kadrda." and out[-1]["reply_to_message_id"] == 90
    assert rt.unanswered_questions() == 0


def test_practice_shows_the_answer_and_sends_nothing_public(rt, monkeypatch):
    seen = []
    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: seen.append(ctx.target.text) or Draft(
        action="reply", draft="Chorshanba 21:00 da", grounded_on=["studio.efir"], reasoning=""))
    rt.handle_update(says(TRY))
    rt.handle_update(says("Efir qachon?"))
    assert seen == ["Efir qachon?"]
    assert "Chorshanba 21:00 da" in rt.api.sent[-1]["text"] and "studio.efir" in rt.api.sent[-1]["text"]
    assert all(s["chat_id"] == ADMIN for s in rt.api.sent)


def test_a_menu_press_cancels_a_half_finished_edit(rt):
    rt.handle_update(press(f"ed:{FIRST}"))
    rt.handle_update(says(WAITING))
    rt.handle_update(says("tasodifiy gap"))
    assert rt.store.get_content(FIRST).text.startswith("Birinchi post")


def test_the_bot_knows_what_a_hand_published_post_says(rt, monkeypatch):
    """The founders post by hand too. Comments there were answered blind."""
    forward = auto_forward(group_msg_id=40, channel_msg_id=1020)
    del forward["message"]["text"]
    forward["message"]["caption"] = "Bepul diagnostika ochildi"
    rt.handle_update(forward)
    seen = []
    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: seen.append(ctx.post_text) or Draft(
        action="reply", draft="Ha", grounded_on=[], reasoning=""))
    rt.handle_update({"update_id": 5, "message": {
        "message_id": 41, "chat": {"id": GROUP, "type": "supergroup"},
        "from": {"id": 555, "is_bot": False, "first_name": "D"}, "message_thread_id": 40,
        "text": "bu pulsizmi yoki pullimi?", "date": int(time.time())}})
    assert seen == ["Bepul diagnostika ochildi"]


def test_an_existing_database_gains_the_new_columns(tmp_path):
    """The live volume was created by the previous version."""
    import sqlite3

    path = tmp_path / "live.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE content (slot_key TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',
          seed_comment TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, revision_rounds INTEGER NOT NULL DEFAULT 0,
          media_paths TEXT NOT NULL DEFAULT '[]', history TEXT NOT NULL DEFAULT '[]', approved_by INTEGER,
          approved_at TEXT, published_message_id INTEGER, updated_at TEXT NOT NULL);
        CREATE TABLE threads (channel_message_id INTEGER PRIMARY KEY, group_root_id INTEGER NOT NULL UNIQUE,
          slot_key TEXT, seeded_message_id INTEGER, created_at TEXT NOT NULL);
        INSERT INTO content (slot_key, kind, state, updated_at) VALUES ('2026-08-24_21:00','technique','rejected','x');
        INSERT INTO threads VALUES (606, 3, NULL, NULL, 'x');""")
    old.commit()
    old.close()
    with Store(path) as s:
        assert s.get_content("2026-08-24_21:00").publish_at is None
        assert s.post_text(3) == ""
        c = Content(slot_key=FIRST, kind="k", text="t", publish_at=NOW + timedelta(days=1))
        s.save_content(c)
        assert s.get_content(FIRST).publish_at == NOW + timedelta(days=1)


def test_the_desk_module_has_a_handler_for_every_action():
    source = open(desk_module.__file__, encoding="utf-8").read()
    for action in desk_module.Desk.ACTIONS:
        assert source.count(f'"{action}"') >= 2, f"{action} is routed but never handled"
    json.dumps(MENU)
