"""What a reply may never contain, whatever the model wrote."""

from __future__ import annotations

import time

import pytest

from app.agents.classify import Topic, topic_of
from app.agents.guard import SALES, check, is_own_price, problems
from app.agents.replier import Draft, system_prompt
from app.agents.research import Answer, researchable
from app.runtime import MAX_LOOKUPS_PER_DAY, Runtime
from app.spine.store import Store
from app.text.markup import from_message, to_html
from tests.test_runtime import BOT, FakeAPI, SETTINGS


@pytest.fixture
def rt(tmp_path):
    return Runtime(settings=SETTINGS, store=Store(tmp_path / "g.db"), api=FakeAPI(), bot_id=BOT)


def reply(text, keys=("studio.kurs",)):
    return Draft(action="reply", draft=text, grounded_on=list(keys), reasoning="")


# --- our own price ----------------------------------------------------------


@pytest.mark.parametrize("text", [
    "Narxi qancha?", "kurs qancha turadi", "Kurs narxi qancha? 1 oyda pul topsam boʻladimi",
    "Нархи қанча?", "Сколько стоит курс?", "Tizimni oʻrnatib berish necha pul?",
    "sizlarda Claude kursi qancha turadi",
])
def test_our_price_is_recognised(text):
    assert is_own_price(text)


@pytest.mark.parametrize("text", [
    "Kling 3.0 qancha turadi?", "ChatGPT obunasi necha pul", "Claude narxi qancha",
    "Reklama uchun qancha pul kerak?", "Efir qachon?", "zoʻr chiqibdi",
    "Tikuvchiman, koʻylak qancha turadi deb soʻrashdi",
])
def test_a_tools_price_is_not_ours(text):
    assert not is_own_price(text)


@pytest.mark.parametrize("draft", [
    reply("Kurs 2 000 000 soʻm"), reply(f"Kurs 200$, yozing: {SALES}"),
    reply("Narxini bilmayman"),
    Draft(action="escalate", draft="", grounded_on=[], reasoning="", needs_from_founders="narx?"),
])
def test_whoever_asks_our_price_is_sent_to_sales_and_told_no_figure(rt, draft):
    out = check(rt.practice_context("Kurs qancha turadi?"), draft)
    assert out.is_reply and SALES in out.draft
    assert not any(ch.isdigit() for ch in out.draft.replace(SALES, ""))


def test_a_good_answer_about_the_price_is_left_alone(rt):
    good = reply(f"Narxini jamoamiz aytadi: {SALES}. Bir oyda daromad vaʼda qilolmaymiz.")
    assert check(rt.practice_context("Kurs qancha, pul topamanmi?"), good) is good


def test_a_cyrillic_question_gets_a_cyrillic_answer(rt):
    out = check(rt.practice_context("Курс нархи қанча?"), reply("5 mln"))
    assert "жамоамиз" in out.draft and SALES in out.draft


def test_the_price_question_never_pays_for_a_search(rt, monkeypatch):
    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: Draft(
        action="escalate", draft="", grounded_on=[], reasoning=""))
    monkeypatch.setattr("app.runtime.lookup_price", lambda *a, **k: pytest.fail("searched"))
    draft, _ = rt.answer(rt.practice_context("Kurs narxi qancha?"))
    assert draft.is_reply


# --- strangers' links and handles -------------------------------------------


@pytest.mark.parametrize("text", [
    "Yozing: @tezkor_kurs", "Mana: https://arzon-gpt.uz/obuna", "t.me/aicreatorsuz_kurs ga kiring",
    "https://claude.ai.login-uz.com", "www.fake.example", "ESCALATE: sales",
])
def test_unknown_links_handles_and_internal_words_are_stopped(rt, text):
    assert problems(text)
    out = check(rt.practice_context("Qayerdan olaman?"), reply(text))
    assert not out.is_reply and "toʻxtatdim" in out.needs_from_founders


@pytest.mark.parametrize("text", [
    f"Yozing: {SALES}", "Kanal: t.me/aicreatorsuz", "https://diagnose.aicreator.academy dan oʻting.",
    "claude.ai saytida", "https://support.claude.com/en/articles/1", "Instagram: @shahlo.alikhanova.",
    "Chorshanba 21:00 da",
])
def test_ours_and_the_vendors_own_pages_pass(text):
    assert problems(text) == []


@pytest.mark.parametrize("written,sent", [
    ("Visa kerak (studio.tolov).", "Visa kerak."),
    ("Chorshanba 21:00 da [studio.efir, studio.kurs]", "Chorshanba 21:00 da"),
    ("Bitta kadr, 30 soniya studio.prompt-video", "Bitta kadr, 30 soniya"),
])
def test_a_label_in_the_text_costs_the_label_and_not_the_answer(rt, written, sent):
    out = check(rt.practice_context("Uzcard bilan toʻlasa boʻladimi?"), reply(written))
    assert out.is_reply and out.draft == sent


def test_the_page_an_answer_came_from_may_be_linked():
    url = "https://example.org/uz/karta"
    assert problems(f"Manba: {url}") and problems(f"Manba: {url}", source_url=url) == []


# --- what gets looked up ----------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("CapCut da avtomatik subtitr oʻzbek tilida ishlaydimi?", True),
    ("Gemini bilan video qilsa boʻladimi?", True),
    ("Sizlar qanday qilasiz buni?", False), ("Kurs qachon boshlanadi?", False),
    ("Efirga qanday kiraman?", False), ("Zoʻr chiqibdi rahmat sizga", False),
])
def test_only_questions_the_web_can_settle_are_searched(text, expected):
    assert researchable(text) is expected


def found(**kw):
    return Answer(**{**dict(found=True, subject="CapCut", answer="Oʻzbekcha avtomatik subtitr yoʻq.",
                            source_url="https://capcut.com/help", confidence="high", searched=True), **kw})


def test_a_missing_fact_is_looked_up_once_and_then_remembered(rt, monkeypatch):
    calls, prompts = [], []

    def draft(ctx, extra_facts=None, **k):
        prompts.append(extra_facts)
        return (reply("CapCut oʻzbekcha subtitr qilmaydi.", ["research.CapCut"]) if extra_facts else
                Draft(action="escalate", draft="", grounded_on=[], reasoning="", needs_from_founders="?"))

    monkeypatch.setattr("app.runtime.draft_reply", draft)
    monkeypatch.setattr("app.runtime.look_up", lambda q, **k: calls.append(q) or found())
    question = "CapCut da avtomatik subtitr oʻzbek tilida ishlaydimi?"
    for _ in range(2):
        out, finding = rt.answer(rt.practice_context(question))
        assert out.is_reply and finding.source_url
    assert len(calls) == 1
    assert "https://capcut.com/help" in prompts[1][0]
    assert "holatiga koʻra" in prompts[1][0], "an undated page still says when it was read"


def test_an_unproven_find_goes_to_the_founders(rt, monkeypatch):
    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: Draft(
        action="escalate", draft="", grounded_on=[], reasoning="", needs_from_founders="?"))
    monkeypatch.setattr("app.runtime.look_up",
                        lambda q, **k: found(blockers=["ishonchli emas"]))
    out, finding = rt.answer(rt.practice_context("CapCut da oʻzbekcha subtitr ishlaydimi?"))
    assert not out.is_reply and finding is not None


def test_lookups_have_a_daily_ceiling(rt, monkeypatch):
    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: Draft(
        action="escalate", draft="", grounded_on=[], reasoning="", needs_from_founders="?"))
    calls = []
    monkeypatch.setattr("app.runtime.look_up", lambda q, **k: calls.append(q) or found(blockers=["x"]))
    for i in range(MAX_LOOKUPS_PER_DAY + 5):
        rt.answer(rt.practice_context(f"CapCut {i} versiyasi oʻzbekcha ishlaydimi?"))
    assert len(calls) == MAX_LOOKUPS_PER_DAY


# --- what kind of question --------------------------------------------------


@pytest.mark.parametrize("text", [
    "Menda kafe bor, lekin nima post qilishni bilmayman", "Montaj koʻp vaqt oladi",
    "mijoz topolmayapman", "Kameraga gapirishga uyalaman", "claude ga uzcard bilan tolov qilsa boladimi",
    "Нима пост қилишни билмайман",
])
def test_someone_stuck_gets_the_helping_register(text):
    assert topic_of(text) is Topic.HELP


def test_a_price_still_wins_over_help():
    assert topic_of("Montaj kursi qancha turadi?") is Topic.MONEY
    assert topic_of("Uzcard bilan ChatGPT narxi qancha") is Topic.MONEY


def test_the_live_dates_are_not_given_away_before_they_are_announced():
    """Founder decision, 2026-12-26. Restore the dates in studio.md once announced."""
    import re

    from app.agents.replier import STUDIO_PATH
    from app.spine.planned import load

    section = STUDIO_PATH.read_text(encoding="utf-8").split("## efir")[1].split("## ")[0]
    for text in (section, load()["2026-12-26_21:00"].text, load()["2026-12-27_21:00"].text):
        assert "efir" in text
        assert not re.search(r"\d+-yanvar|chorshanba|\d\d:\d\d", text, re.I)


def test_the_model_is_given_the_studio_base():
    prompt = system_prompt()
    assert "1-fevral" in prompt and SALES in prompt and "jonli efir" in prompt


# --- copyable blocks --------------------------------------------------------


def test_a_block_becomes_copyable_and_everything_else_is_escaped():
    assert to_html("a < b\n\n```\nMen [kasb] & <x>\n```\n\nc") == (
        "a &lt; b\n\n<pre>Men [kasb] &amp; &lt;x&gt;</pre>\n\nc")


def test_text_without_blocks_is_untouched_by_a_round_trip():
    assert from_message("oddiy matn", None) == "oddiy matn"


def test_a_reply_with_a_prompt_is_sent_as_html(rt, monkeypatch):
    from tests.test_runtime import GROUP, auto_forward

    monkeypatch.setattr("app.runtime.draft_reply", lambda ctx, **k: reply(
        "Buni nusxalang:\n\n```\nMen <kafe>\n```", ["studio.prompt-goya"]))
    rt.handle_update(auto_forward())
    rt.handle_update({"update_id": 5, "message": {
        "message_id": 41, "chat": {"id": GROUP, "type": "supergroup"},
        "from": {"id": 555, "is_bot": False, "first_name": "D"}, "message_thread_id": 3,
        "text": "nima post qilishni bilmayman", "date": int(time.time())}})
    sent = [s for s in rt.api.sent if s["chat_id"] == GROUP][-1]
    assert sent["parse_mode"] == "HTML" and "<pre>Men &lt;kafe&gt;</pre>" in sent["text"]
