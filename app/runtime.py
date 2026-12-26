"""The long-running process. Everything else is a library; this is the bot.

One loop, three jobs:

* **listen** — route Telegram updates: catch auto-forwards to learn thread roots,
  answer comments, apply approval button presses.
* **publish** — at 10:00 and 21:00 Tashkent, ship the approved post for that slot,
  or a backup post if none was approved.
* **prepare** — draft tomorrow's posts and send them for approval a day ahead.

The ordering inside a tick matters. Updates are drained before publishing, so a
slot's approval that arrived seconds ago is seen before the slot fires.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from app.agents.context import Decision, ReplyContext, ThreadMessage, build_context
from app.agents.guard import check as guard
from app.agents.guard import is_own_price
from app.agents.research import (
    Answer, Finding, is_price_question, look_up, lookup_price, researchable,
)
from app.agents.replier import (
    draft_reply,
    to_admin_card,
    with_disclosure,
)
from app.agents.writer import POST_KINDS, write_post
from app.config import Settings
from app.desk import Desk
from html import escape
from app.media import cards
from app.media.cards import fetch_bytes, fetch_image
from app.media.library import get as asset_by_id
from app.media.library import pick as pick_asset
from app.spine import approval
from app.spine.planned import campaign
from app.spine.planned import load as load_planned
from app.spine.scheduler import (
    Slot, due_slots, next_slot, now_tashkent, slot_from_key,
    slots_between, slots_needing_approval,
)
from app.spine.states import Content, State, publishable
from app.spine.store import Store
from app.telegram.api import BotAPI, TelegramError
from app.telegram.classifier import Kind, classify
from app.telegram.publisher import find_thread_root
from app.text.lint import CAPTION_CAP, POST_MAX, blockers, lint
from app.text.markup import from_message, has_block, to_html
from app.text.orthography import normalize_apostrophes
from app.text.script import reply_script

log = logging.getLogger("runtime")

REACTION = "🔥"

#: Recorded on content whose visual is a card drawn here rather than a library
#: asset. Not a path: the render is deterministic and is redrawn at send time.
CARD = "card"

#: Marks every message that needs a founder to decide something, so an
#: attention-needed message is never mistaken for routine bot chatter.
NEEDS_YOU = "🔴 <b>SIZDAN JAVOB KERAK</b>"

#: On a cold start Telegram hands over every queued update, some hours old.
#: The first deployment answered a whole stale thread in 30 seconds because of
#: this. Anything older than the window is read for context and never replied to.
MAX_REPLY_AGE_S = 15 * 60

#: However large the backlog, do not post more than this many replies into one
#: thread in a single pass. A cap turns a bad run into two odd replies rather
#: than eight.
MAX_REPLIES_PER_THREAD_PER_RUN = 2

#: States where the slot still owes a draft. Everything else is either waiting on
#: the approver or already settled. Stated positively on purpose: the old check
#: was "is not REJECTED", which quietly excluded DRAFTING and NEEDS_REVISION and
#: turned the revise button into a way to delete a slot.
NEEDS_DRAFTING = {State.DRAFTING, State.NEEDS_REVISION, State.REJECTED}

#: How many times a slot may be redrafted after rejection before it is left
#: to the backup pool. Bounded so a genuinely impossible brief cannot burn
#: tokens every fifteen minutes forever.
MAX_REDRAFTS = 3

#: The weekly grid, by weekday and slot hour. Monday is 0.
#:
#: One post a day at 21:00. The week is built as an arc rather than a rotation:
#: a technique on Monday, what it is worth commercially on Tuesday and
#: Wednesday, who we are on Thursday, then a thing to DO on Friday, the results
#: of doing it on Saturday, and a question on Sunday that chooses next week.
#:
#: Friday and Saturday are a pair. The challenge is the only post that moves the
#: north-star metric — artifacts posted in the discussion group — and the
#: recognition post is what makes posting one worth doing again.
WEEKLY_PLAN: dict[tuple[int, int], str] = {
    (0, 21): "technique",
    (1, 21): "commercial_craft",
    (2, 21): "why_content",
    (3, 21): "behind_scenes",
    (4, 21): "challenge",
    (5, 21): "recognition",
    (6, 21): "poll",
}


def _cache_key(question: str) -> str:
    """Stable key for a researched question, so the same one is not paid for twice."""
    return hashlib.sha256(question.strip().lower().encode()).hexdigest()[:16]


def anchor(sent) -> dict:
    """The one message that represents what was just sent.

    sendMediaGroup returns a LIST where every other send returns a dict, and the
    caller needs a single message id: the thread mapping is keyed on it, and
    without that mapping the seed comment is never placed and the comment thread
    is lost for good, because Telegram drops updates older than 24h.

    Indexing a list with "message_id" raises TypeError — *after* the album has
    already reached 3,326 people. The side effect succeeds and the state that
    gives it meaning never gets written. That is the same bug this project has
    now shipped six times, so it is normalised here rather than at each caller.

    The first item is the anchor: Telegram auto-forwards an album as a unit and
    the discussion-group copy corresponds to its first message.
    """
    return sent[0] if isinstance(sent, list) else sent


#: Runtime key holding the publishing pause. Deliberately in the store and not
#: in the environment: pausing is an operational decision and must not need a
#: deploy, and it has to survive a restart.
PAUSED_KEY = "publishing_paused"

#: Set when a founder presses ▶️ while configuration is forcing the pause.
RESUMED_KEY = "publishing_resumed"

#: Cards are pushed this far ahead. The rest of the plan is in the menu, where it
#: can be read at leisure instead of arriving as thirty photographs at once.
CARD_HORIZON = timedelta(hours=36)

#: An unapproved post is mentioned once more this long before it is due.
REMIND_BEFORE = timedelta(hours=3)

#: Web lookups are paid for. A busy evening must not turn into a bill.
MAX_LOOKUPS_PER_DAY = 40


def kind_for(slot: Slot) -> str:
    return WEEKLY_PLAN.get((slot.at.weekday(), slot.at.hour), "technique")


@dataclass
class Runtime:
    settings: Settings
    store: Store
    api: BotAPI
    bot_id: int
    dry_run: bool = False
    _replied_this_run: dict[int, int] = field(default_factory=dict)

    @property
    def desk(self) -> Desk:
        return Desk(self)

    # --- listening ----------------------------------------------------------

    def drain_updates(self) -> int:
        offset = self.store.get_runtime("update_offset")
        if offset is None:
            # Cold start. Take only the newest update to establish an offset and
            # discard the queued backlog: those messages are already answered, by
            # the founders or by each other, and replying now is necroposting.
            latest = self.api.get_updates(offset=-1, timeout=0)
            if latest:
                self.store.set_runtime("update_offset", str(latest[-1]["update_id"] + 1))
                log.warning("cold start: skipped %s queued update(s)", len(latest))
            else:
                self.store.set_runtime("update_offset", "0")
            return 0

        updates = self.api.get_updates(
            offset=int(offset), timeout=25,
            allowed_updates=["message", "channel_post", "callback_query"],
        )
        self._replied_this_run.clear()
        batch = [u["message"] for u in updates if "message" in u]
        for update in updates:
            update["_batch"] = batch
            try:
                self.handle_update(update)
            except Exception:
                # One malformed update must never stop the loop; the offset still
                # advances so it is not retried forever.
                log.exception("update %s failed", update.get("update_id"))
            self.store.set_runtime("update_offset", str(update["update_id"] + 1))
        return len(updates)

    def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            self.handle_callback(update["callback_query"])
            return

        message = update.get("message")
        if not message:
            return

        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat.get("type") == "private" and self.desk.handle_private(message):
            return
        if chat_id == self.settings.admin_chat_id or chat.get("type") == "private":
            self.handle_admin_command(message)
            return

        if chat_id != self.settings.discussion_group_id:
            return

        result = classify(message, bot_id=self.bot_id, channel_id=self.settings.channel_id)

        if result.kind is Kind.THREAD_ROOT:
            # The only moment this mapping exists. Persist before anything else.
            if result.origin_message_id:
                self.store.record_thread(
                    result.origin_message_id, message["message_id"],
                    post_text=message.get("text") or message.get("caption") or "")
                log.info("thread root %s -> post %s", message["message_id"], result.origin_message_id)
                self.seed_thread(result.origin_message_id, message["message_id"])
            return

        if result.kind is not Kind.HUMAN or self.store.seen_comment(message["message_id"]):
            return

        self.handle_comment(message, update.get("_batch") or [])

    #: What the founders can ask the bot in the admin chat. Deliberately tiny:
    #: the batch review belongs in the Mini App, and this is the safety valve for
    #: when a card did not arrive.
    COMMANDS = ("/pending", "/kutilmoqda", "/holat", "/status", "/pauza", "/davom")

    def handle_admin_command(self, message: dict) -> None:
        raw = (message.get("text") or "").strip()
        text = raw.lower().split("@")[0]
        user_id = (message.get("from") or {}).get("id")
        if self.settings.approver_ids and not self.desk.is_admin(user_id):
            return
        chat = message["chat"]["id"]

        # Replying to a card does something with that card. Checked before the
        # command table so an answer that happens to start with a slash is still
        # an answer.
        replied_to = (message.get("reply_to_message") or {}).get("message_id")
        if replied_to and raw:
            if self.relay_founder_answer(replied_to, raw, chat):
                return
            if self.apply_inline_edit(
                    replied_to, from_message(message["text"], message.get("entities")), chat):
                return

        if text == "/pauza":
            self.set_paused(True, by=str(user_id))
            self.api.send_message(
                chat,
                "⏸ <b>Chop etish toʻxtatildi.</b>\n\n"
                "Kanalga hech narsa chiqmaydi. Izohlarga javob berish va "
                "tasdiqlash kartalari ishlashda davom etadi.\n\n"
                "Davom ettirish: /davom",
                parse_mode="HTML")
            return

        if text == "/davom":
            self.set_paused(False, by=str(user_id))
            self.api.send_message(
                chat,
                "▶️ <b>Chop etish davom etadi.</b>\n\n"
                "Toʻxtab turgan vaqtdagi slotlar chiqmaydi — faqat keyingilari.",
                parse_mode="HTML")
            return

        if text in ("/pending", "/kutilmoqda"):
            log.info("admin asked for the approval queue")
            self.send_pending_digest(chat)
        elif text in ("/holat", "/status"):
            waiting = len(self.pending_approvals())
            self._alert(
                f"🗓 Keyingi slot: <b>{next_slot().key}</b>\n"
                f"⏳ Tasdiqlashni kutmoqda: <b>{waiting}</b>\n"
                f"❓ Javobsiz savollar: <b>{self.unanswered_questions()}</b>\n"
                f"🛟 Zaxira postlar: <b>{self.store.backup_count()}</b>", chat
            )

    def apply_inline_edit(self, card_message_id: int, replacement: str,
                          chat: int | None = None) -> bool:
        """Replace a pending post's text with what the approver just typed.

        ✏️ Qayta yozish costs an LLM round-trip and returns something Shahlo did
        not write. When one line is wrong, typing the line is faster and exact.
        The text still goes through the same lint the Writer's output does — a
        hand-typed post can break the caption cap or the banned constructions
        just as easily, and it publishes to 3,326 people either way.
        """
        slot_key = self.store.get_runtime(f"card:{card_message_id}")
        if not slot_key:
            return False
        return self.edit_post(slot_key, replacement, chat)

    def edit_post(self, slot_key: str, replacement: str, chat: int | None = None) -> bool:
        content = self.store.get_content(slot_key)
        if not content or content.state is not State.PENDING_APPROVAL:
            self._alert(f"⚠️ <b>{escape(slot_key)}</b> tahrirlab boʻlmaydi "
                        f"({content.state.value if content else 'topilmadi'}).", chat)
            return True

        text = normalize_apostrophes(replacement.strip())
        problems = blockers(lint(text))
        if problems:
            why = "\n".join(
                f"• Matn {len(text)} belgi. {POST_MAX} dan oshmasin, aks holda rasm tagiga sigʻmaydi."
                if p.fix.startswith("cut to") else f"• «{p.found}» → {p.fix}" for p in problems)
            self._alert(f"⚠️ <b>Tahrir qabul qilinmadi.</b> Shularni tuzatib, qaytadan "
                        f"✏️ tugmasini bosing:\n\n{escape(why)}", chat)
            return True

        content.set_text(text)
        self.store.save_content(content)
        log.info("%s edited by hand in the admin chat", slot_key)
        self._alert("✏️ Matn yangilandi. Endi tasdiqlang:", chat)
        self._send_for_approval(content, self.desk.slot_of(content), chat=chat)
        return True

    def seed_thread(self, channel_message_id: int, group_root_id: int) -> bool:
        """Post the bot's own first comment into a freshly opened thread.

        The auto-forward is the only moment the post-to-thread mapping exists, so
        this is also the only moment the seed can be placed. It must be a reply to
        the forwarded message — `message_thread_id` on send is silently ignored
        and the comment lands in the group's main feed in front of everyone.

        This is the north-star mechanism. The discussion group has three members
        against the channel's 3,326 because the comment section has effectively
        never been used, and an empty section is the hardest one to be first in.
        """
        slot_key = self.store.slot_for_post(channel_message_id)
        content = self.store.get_content(slot_key) if slot_key else None
        if not content or not content.seed_comment.strip():
            return False
        if self.dry_run:
            log.info("[dry-run] would seed thread %s", group_root_id)
            return True

        try:
            seeded = self.api.send_message(
                self.settings.discussion_group_id,
                with_disclosure(content.seed_comment, first_in_thread=True),
                reply_to_message_id=group_root_id,
            )
        except TelegramError as exc:
            log.warning("could not seed thread %s: %s", group_root_id, exc)
            return False

        self.store.record_thread(channel_message_id, group_root_id,
                                 slot_key=slot_key, seeded_message_id=seeded["message_id"])
        log.info("seeded thread %s for %s", group_root_id, slot_key)
        return True

    def relay_founder_answer(self, card_message_id: int, answer: str,
                             chat: int | None = None) -> bool:
        """Deliver a founder's typed answer into the member's comment thread.

        The escalation used to be one-way: the bot asked, the founders answered
        in the admin chat, and the answer stopped there because nothing was
        listening. The member — who asked in public and waited — got nothing.

        Sent verbatim. It is the founders' own sentence, so it is not rewritten,
        not shortened, and not given the AI-disclosure line: that line exists to
        stop a reader mistaking machine text for human text, and this is human
        text. It is recorded with its own decision so the disclosure gate still
        counts the bot's own replies correctly.
        """
        stored = self.store.get_runtime(f"esc:{card_message_id}")
        if not stored:
            return False

        link = json.loads(stored)
        member_message_id = link["member_message_id"]
        if self.dry_run:
            log.info("[dry-run] would relay founder answer to %s", member_message_id)
            return True

        try:
            sent = self.api.send_message(
                self.settings.discussion_group_id,
                normalize_apostrophes(answer),
                reply_to_message_id=member_message_id,
            )
        except TelegramError as exc:
            log.warning("could not relay the founder answer: %s", exc)
            self._alert(f"⚠️ Javobingizni yetkaza olmadim: <code>{escape(str(exc))}</code>", chat)
            return True

        self.store.record_comment(
            member_message_id, link["thread_id"],
            author_id=None, author_name=link.get("author", "?"),
            text="", script="", decision="founder_reply",
            reply_message_id=sent["message_id"], reply_text=answer,
        )
        self.store.set_runtime(f"esc:{card_message_id}", "")
        log.info("relayed a founder answer to member message %s", member_message_id)
        self._alert(f"✅ Javobingiz <b>{escape(link.get('author', '?'))}</b> ga yuborildi.", chat)
        return True

    def handle_comment(self, message: dict, batch: list[dict] | None = None) -> None:
        roots = self.store.known_roots()
        thread_id = message.get("message_thread_id")
        if thread_id not in roots:
            replied = message.get("reply_to_message") or {}
            thread_id = replied.get("message_id") if replied.get("message_id") in roots else None
        if thread_id is None:
            return  # group chatter outside any comment thread

        # Old messages are recorded for context but never answered.
        age = time.time() - (message.get("date") or time.time())
        if age > MAX_REPLY_AGE_S:
            log.info("message %s is %.0fs old; recording without replying",
                     message["message_id"], age)
            self._record_only(message, thread_id, "skip_too_old")
            return

        if self._replied_this_run.get(thread_id, 0) >= MAX_REPLIES_PER_THREAD_PER_RUN:
            log.info("thread %s hit the per-run reply cap; skipping %s",
                     thread_id, message["message_id"])
            self._record_only(message, thread_id, "skip_rate_limited")
            return

        # Siblings come from this batch as well as from storage. On a fresh
        # database storage is empty, which is how the already-answered rule was
        # bypassed on the first live run.
        siblings = self._thread_messages(thread_id, message, batch or [])
        ctx = build_context(
            message["message_id"], siblings,
            bot_id=self.bot_id, channel_id=self.settings.channel_id,
            thread_root_id=thread_id,
            post_id=self.store.post_for_root(thread_id),
        )

        record = dict(
            group_root_id=thread_id,
            author_id=(message.get("from") or {}).get("id"),
            author_name=(message.get("from") or {}).get("first_name", "?"),
            text=ctx.target.text,
            script=ctx.script.value,
        )

        if ctx.decision is Decision.REACT:
            if not self.dry_run:
                try:
                    self.api.set_message_reaction(
                        self.settings.discussion_group_id, message["message_id"], REACTION
                    )
                except TelegramError as exc:
                    log.warning("reaction failed: %s", exc)
            self.store.record_comment(message["message_id"], decision="react", **record)
            return

        if not ctx.should_reply:
            self.store.record_comment(message["message_id"], decision=ctx.decision.value, **record)
            return

        prior = self.store.replies_in_thread(thread_id)
        draft, finding = self.answer(ctx, prior)

        if not draft.is_reply:
            self._escalate(ctx, draft, finding)
            self.store.record_comment(message["message_id"], decision="escalate", **record)
            return

        text = with_disclosure(draft.draft, first_in_thread=not prior)
        sent_id = None
        if not self.dry_run:
            body, mode = self._formatted(text)
            sent = self.api.send_message(
                self.settings.discussion_group_id, body,
                reply_to_message_id=message["message_id"],
                **({"parse_mode": mode} if mode else {}),
            )
            sent_id = sent["message_id"]
        self.store.record_comment(
            message["message_id"], decision="reply", reply_message_id=sent_id,
            reply_text=text, **record
        )
        self._replied_this_run[thread_id] = self._replied_this_run.get(thread_id, 0) + 1
        log.info("replied to %s in thread %s", message["message_id"], thread_id)

    def answer(self, ctx, prior: list[str] | None = None):
        """What the bot would say to this message, and what it looked up to say it.

        Knowledge base first, then the open web, then the founders. Everything the
        model writes passes the guard last, whichever of those it came from.
        Sends nothing, so the founders can try a question before a member asks it.
        """
        prior = prior or []
        draft = draft_reply(
            ctx, api_key=self.settings.anthropic_api_key or "",
            openai_key=self.settings.openai_api_key or "",
            model=self.settings.model, previous_drafts=prior,
        )
        finding = None
        if not draft.is_reply and not is_own_price(ctx.target.text):
            # The grounding gate refused. If the missing fact is a price, go and
            # look it up rather than making the member wait on a founder for
            # something the vendor publishes openly.
            draft, finding = self._research_then_redraft(ctx, draft, prior)
        return guard(ctx, draft, source_url=getattr(finding, "source_url", "")), finding

    def practice_context(self, question: str) -> ReplyContext:
        """A question typed by a founder, shaped like a member's comment."""
        text = normalize_apostrophes(question)
        return ReplyContext(
            target=ThreadMessage(message_id=0, author="Aʼzo", author_id=None,
                                 text=text, kind=Kind.HUMAN),
            thread_root_id=0, post_text="(no post — a founder is testing a question)",
            script=reply_script(text, []),
        )

    @staticmethod
    def _formatted(text: str) -> tuple[str, str | None]:
        """Plain text as it is; a post or reply with a copyable block as HTML."""
        return (to_html(text), "HTML") if has_block(text) else (text, None)

    def _research_then_redraft(self, ctx, draft, prior: list[str]):
        """Try to answer an escalated price question from the open web.

        Returns (draft, finding). The draft is upgraded to a reply only when the
        finding clears every gate in `research`: a specific price, from the
        vendor's own page, with no conflicting sources and high confidence.
        Anything less goes to the founders WITH the evidence, so raising it is
        useful rather than a shrug.
        """
        question = draft.needs_from_founders or ctx.target.text
        if not is_price_question(ctx.target.text):
            return self._look_up_then_redraft(ctx, draft, prior)

        cached = self.store.get_runtime(f"price:{_cache_key(question)}")
        if cached:
            log.info("price question already researched; not searching again")
            return draft, Finding(**json.loads(cached))

        log.info("price question escalated; researching: %.80s", question)
        finding = lookup_price(question, api_key=self.settings.anthropic_api_key or "")
        if finding.searched:
            self.store.set_runtime(f"price:{_cache_key(question)}",
                                   json.dumps(asdict(finding), ensure_ascii=False))

        if not finding.quotable:
            log.info("finding is not quotable (%s); leaving it to the founders",
                     ", ".join(finding.blockers))
            return draft, finding

        upgraded = draft_reply(
            ctx, api_key=self.settings.anthropic_api_key or "",
            openai_key=self.settings.openai_api_key or "",
            model=self.settings.model,
            previous_drafts=prior, extra_facts=[finding.as_fact()],
        )
        log.info("redrafted with researched price -> %s", upgraded.action)
        return upgraded, finding

    def _look_up_then_redraft(self, ctx, draft, prior: list[str]):
        """Answer a general AI or content question the knowledge base lacks.

        Only questions the open web can settle. Anything about us, our course or
        our lives stays with the founders, because no website knows it.
        """
        question = ctx.target.text
        if not researchable(question):
            return draft, None

        cache = f"fact:{_cache_key(question)}"
        stored = self.store.get_runtime(cache)
        if stored:
            finding = Answer(**json.loads(stored))
        else:
            today = f"lookups:{now_tashkent():%Y-%m-%d}"
            used = int(self.store.get_runtime(today) or 0)
            if used >= MAX_LOOKUPS_PER_DAY:
                log.warning("lookup budget for today is spent; leaving it to the founders")
                return draft, None
            self.store.set_runtime(today, str(used + 1))
            finding = look_up(question, model=self.settings.model,
                              anthropic_key=self.settings.anthropic_api_key or "",
                              openai_key=self.settings.openai_api_key or "")
            if finding.searched:
                self.store.set_runtime(cache, json.dumps(asdict(finding), ensure_ascii=False))
        if not finding.quotable:
            return draft, finding

        upgraded = draft_reply(
            ctx, api_key=self.settings.anthropic_api_key or "",
            openai_key=self.settings.openai_api_key or "",
            model=self.settings.model,
            previous_drafts=prior, extra_facts=[finding.as_fact()],
        )
        log.info("redrafted with a looked-up fact -> %s", upgraded.action)
        return upgraded, finding

    def _record_only(self, message: dict, thread_id: int, decision: str) -> None:
        frm = message.get("from") or {}
        self.store.record_comment(
            message["message_id"], thread_id, author_id=frm.get("id"),
            author_name=frm.get("first_name", "?"),
            text=(message.get("text") or message.get("caption") or ""),
            script="", decision=decision,
        )

    def _thread_messages(self, thread_id: int, message: dict,
                         batch: list[dict] | None = None) -> list[dict]:
        """Reconstruct enough thread context for a reply decision.

        Only the current message is guaranteed present; the rest comes from what
        we recorded. Good enough for the already-answered check, which is the
        rule that actually depends on siblings.
        """
        rows = self.store._conn.execute(
            "SELECT message_id, author_id, author_name, text FROM comments "
            "WHERE group_root_id=? ORDER BY message_id",
            (thread_id,),
        ).fetchall()
        rebuilt = [
            {
                "message_id": r["message_id"],
                "chat": {"id": self.settings.discussion_group_id, "type": "supergroup"},
                "from": {"id": r["author_id"], "is_bot": False, "first_name": r["author_name"]},
                "text": r["text"] or "",
                "message_thread_id": thread_id,
            }
            for r in rows if r["message_id"] != message["message_id"]
        ]
        root = {
            "message_id": thread_id,
            "chat": {"id": self.settings.discussion_group_id, "type": "supergroup"},
            "from": {"id": 777000, "is_bot": False, "first_name": "Telegram"},
            "is_automatic_forward": True,
            "forward_origin": {"type": "channel", "chat": {"id": self.settings.channel_id}},
            "text": self.store.post_text(thread_id),
        }
        from_batch = [
            m for m in (batch or [])
            if (m.get("chat") or {}).get("id") == self.settings.discussion_group_id
            and m.get("message_id") not in {r["message_id"] for r in rows}
            and m.get("message_id") != message["message_id"]
        ]
        return [root, *rebuilt, *from_batch, message]

    def _escalate(self, ctx, draft, finding=None) -> None:
        if self.dry_run or not self.settings.admin_chat_id:
            log.info("escalation (not sent): %s", draft.needs_from_founders)
            return

        card = (f"{NEEDS_YOU}\n\n{to_admin_card(ctx, draft)}"
                f"\n\n<i>↩️ Shu xabarga javob yozing — men uni aʼzoga yetkazaman.</i>")
        if finding is not None and finding.searched:
            # Raising a question with the legwork already done is the difference
            # between "someone asked about pricing" and "here is what the web
            # says, here is why I would not publish it, here is the decision".
            why = ", ".join(finding.blockers) or "—"
            card += (
                f"\n\n🔎 <b>Men qidirib koʻrdim</b>\n"
                f"<i>Nega eʼlon qilmadim: {escape(why)}</i>\n\n"
                f"{escape(finding.summary_for_founders)}"
            )
            if finding.source_url:
                card += f"\n\n{escape(finding.source_url)}"
        sent = self.api.send_message(self.settings.admin_chat_id, card, parse_mode="HTML")

        # Remember which member this card is about, so replying to it in the
        # admin chat delivers the answer into the right comment thread. Without
        # this the founders' answers went nowhere — they were typed into a DM the
        # bot was not listening to.
        self.store.set_runtime(f"esc:{sent['message_id']}", json.dumps({
            "member_message_id": ctx.target.message_id,
            "thread_id": getattr(ctx, "thread_root_id", None) or 0,
            "author": ctx.target.author,
            "text": ctx.target.text,
        }, ensure_ascii=False))

    def handle_callback(self, query: dict) -> None:
        action, slot_key = approval.parse_callback(query.get("data", ""))
        if action in Desk.ACTIONS:
            self.desk.handle_button(action, slot_key, query)
            return
        content = self.store.get_content(slot_key)
        outcome = approval.handle_callback(
            action, content,
            user_id=(query.get("from") or {}).get("id", 0),
            approver_ids=self.desk.approvers(),
            at=now_tashkent(),
        )
        self.api.answer_callback_query(query["id"], outcome.toast)

        # A button press decides what reaches 3,326 people and used to leave no
        # trace anywhere. Content state appears only in the boot dump, so the
        # only way to answer "did that get approved" was to restart a live bot.
        who = (query.get("from") or {}).get("id", 0)
        if outcome.handled and content:
            log.info("approval: %s pressed %r on %s -> %s",
                     who, action, slot_key, content.state.value)
        else:
            log.info("approval refused: %s pressed %r on %s -> %s",
                     who, action, slot_key, outcome.toast)

        if outcome.handled and content:
            self.store.save_content(content)
            msg = query.get("message") or {}
            if msg:
                # A card carrying a visual is a photo with a caption, and
                # editMessageText refuses one — "there is no text in the message
                # to edit" — so approving it left the card looking undecided.
                body = approval.card(content, self.desk.slot_of(content),
                                     self.desk.header(content, self.desk.slot_of(content)))
                edit = (self.api.edit_message_caption
                        if msg.get("photo") or msg.get("video")
                        else self.api.edit_message_text)
                try:
                    edit(msg["chat"]["id"], msg["message_id"], body, parse_mode="HTML",
                         reply_markup=self.desk.buttons(content))
                except TelegramError as exc:
                    log.warning("card edit failed: %s", exc)

    # --- publishing ---------------------------------------------------------

    def report_state(self) -> None:
        """Log everything needed to explain a missed slot, at every startup.

        A slot went unpublished and the container had been replaced, so the only
        record of why was gone. Scheduler state is cheap to print and impossible
        to reconstruct afterwards.
        """
        last = self.store.last_seen
        log.info("state: last_seen=%s", last.isoformat() if last else "NONE (first boot — publishes nothing)")
        log.info("state: now=%s next_slot=%s", now_tashkent().isoformat(timespec="seconds"),
                 next_slot().key)
        # times_used is the forensic record. A slot that fell back to the pool
        # leaves a used row behind; a slot that never reached publish_slot at all
        # leaves the pool pristine. Nothing else distinguishes those two.
        for row in self.store._conn.execute(
            "SELECT id, times_used, last_used_at, substr(text,1,40) AS head "
            "FROM backup_pool ORDER BY id"
        ):
            log.info("state: backup #%s used=%s at=%s | %s",
                     row["id"], row["times_used"], row["last_used_at"] or "never", row["head"])

        for row in self.store._conn.execute(
            "SELECT slot_key, kind, state FROM content ORDER BY slot_key DESC LIMIT 8"
        ):
            log.info("state: content %s (%s) -> %s", row["slot_key"], row["kind"], row["state"])

    @property
    def paused(self) -> bool:
        # Configuration can only force it ON. Removing the variable does not
        # resume publishing — that takes a deliberate press — because a config
        # default quietly restarting a channel is exactly the surprise this
        # switch exists to prevent.
        #
        # That press does outrank the variable. The founders cannot reach the
        # server's environment from a phone, and a ▶️ button that says "yoqildi"
        # while the channel stays silent is worse than no button.
        if self.store.get_runtime(PAUSED_KEY):
            return True
        return self.settings.publishing_paused and not self.store.get_runtime(RESUMED_KEY)

    def set_paused(self, paused: bool, *, by: str = "") -> None:
        self.store.set_runtime(PAUSED_KEY, f"{now_tashkent().isoformat()} {by}".strip()
                               if paused else "")
        self.store.set_runtime(RESUMED_KEY, "" if paused else
                               f"{now_tashkent().isoformat()} {by}".strip())
        if not paused:
            # Whatever fell due during the pause stays unpublished.
            self.store.last_seen = now_tashkent()
        log.warning("publishing %s%s", "PAUSED" if paused else "RESUMED",
                    f" by {by}" if by else "")

    @staticmethod
    def in_campaign(at: datetime) -> bool:
        span = campaign()
        return bool(span and span[0] <= at.date() <= span[1])

    def calendar(self, start: datetime | None, end: datetime) -> list[Slot]:
        """Every moment in ``(start, end]`` when something is meant to go out.

        Posts carry their own time, so the lives can be announced at noon and
        opened at 20:50. The fixed daily grid still applies outside the plan's
        own dates; inside them, a day without a post is a day off.
        """
        if start is None:
            return []
        written = {c.slot_key: c for c in self.store.all_content()}
        slots = {s.key: s for s in slots_between(start, end)
                 if s.key in written or not self.in_campaign(s.at)}
        for key, content in written.items():
            slot = self.desk.slot_of(content)
            slots.pop(key, None)
            if start < slot.at <= end and not (
                    content.is_terminal and self.in_campaign(slot_from_key(key).at)):
                slots[key] = slot
        return sorted(slots.values())

    def publish_due(self) -> None:
        last = self.store.last_seen
        calendar = self.calendar(last, now_tashkent())
        if self.paused:
            # Deliberately advances last_seen anyway. Without that, resuming
            # would find every slot skipped during the pause "due" and dump a
            # backlog into the channel at once — which is exactly the failure
            # the missed-run recovery was built to prevent.
            due, _ = due_slots(last, slots=calendar)
            if due:
                log.warning("publishing is paused; skipping %s",
                            ", ".join(s.key for s in due))
                self.store.last_seen = now_tashkent()
            return

        publish, too_late = due_slots(last, slots=calendar)
        if publish or too_late:
            log.info("due: last_seen=%s publish=%s too_late=%s",
                     last.isoformat(timespec="seconds") if last else None,
                     [s.key for s in publish], [s.key for s in too_late])
        for slot in too_late:
            log.warning("slot %s missed its window; skipped", slot.key)
            content = self.store.get_content(slot.key)
            if content and not content.is_terminal:
                content.expire("missed its publishing window")
                self.store.save_content(content)

        for slot in publish:
            try:
                self.publish_slot(slot)
            except Exception as exc:
                # One slot's failure must not take the next one down with it, and
                # must not stall last_seen — a stalled last_seen re-attempts the
                # same broken slot every tick until the lateness cap, silently.
                log.exception("slot %s failed to publish", slot.key)
                self._alert(f"❌ <b>{slot.key}</b> chiqmadi\n\n<code>{exc}</code>")
        self.store.last_seen = now_tashkent()

    def publish_slot(self, slot: Slot) -> None:
        content = self.store.get_content(slot.key)

        if content and publishable(content):
            text = content.text
        else:
            pending = bool(content and not content.is_terminal)
            if pending:
                content.expire()
                self.store.save_content(content)
            if self.in_campaign(slot_from_key(slot.key).at):
                # A dated post — a live tonight, a course that starts on Monday.
                # An old evergreen post in its place would confuse more people
                # than an empty evening does.
                log.warning("planned slot %s was not approved; nothing published", slot.key)
                if pending:
                    self._alert(
                        f"⌛️ <b>{slot.at:%d.%m, %H:%M} posti chiqmadi</b>, chunki "
                        f"tasdiqlanmagan edi.\n{escape(content.text.splitlines()[0])}",
                        reply_markup={"inline_keyboard": [[
                            {"text": "↩️ Rejaga qaytarish",
                             "callback_data": approval.callback_data("re", slot.key)}]]})
                return
            log.warning("slot %s has no approved content (%s); falling back to backup",
                        slot.key, content.state.value if content else "nothing drafted")
            picked = self.store.take_backup()
            if not picked:
                log.error("slot %s unapproved and backup pool is EMPTY — channel silent", slot.key)
                self._alert(f"🔇 <b>{slot.key}</b> — kanal jim qoldi.\n"
                            f"Zaxira postlar tugagan.")
                return
            log.warning("slot %s unapproved; publishing backup %s", slot.key, picked[0])
            text = picked[1]

        # Founder direction: every post ships with a visual. Text alone does not
        # earn a read — people want to see what the thing can do first. If no
        # asset genuinely matches, the post still goes out as text; a mismatched
        # video is worse than none.
        #
        # Approved content publishes the visual it was approved WITH. Picking one
        # here would mean the post that shipped is not the post anyone said yes
        # to. Only a backup, which nobody previewed, chooses at publish time.
        if content and publishable(content):
            visual = self.visual(content, content.kind, text)
        else:
            # A backup nobody previewed still obeys the rule that every post
            # carries a visual: a library asset if one fits, otherwise a card.
            asset = pick_asset(kind_for(slot), used=self._assets_used())
            visual = ("asset", asset) if asset else ("card", None)
            if visual[0] == "card":
                try:
                    visual = ("card", cards.render_post(kind_for(slot), text))
                except Exception:
                    log.exception("card render failed; publishing text only")
                    visual = (None, None)

        if self.dry_run:
            log.info("[dry-run] would publish slot %s with %s", slot.key,
                     asset.id if asset else "no media")
            return

        body, mode = self._formatted(text)
        styled = {"parse_mode": mode} if mode else {}
        try:
            posted = anchor(self._deliver(self.settings.channel_id, visual, body, **styled))
            if visual[0] == "asset":
                self.store.set_runtime(f"asset_used:{visual[1].id}", visual[1].id)
            elif visual[0] == "album":
                # Both halves are spent. Recording only the first would let LRU
                # hand the other one back as if it had never been published.
                for used in visual[1]:
                    self.store.set_runtime(f"asset_used:{used.id}", used.id)
            log.info("published %s with %s", slot.key, visual[0] or "no media")
        except TelegramError as exc:
            # An expired CDN URL must not cost the slot. Fall back to text.
            log.warning("media send failed (%s); publishing text only", exc)
            posted = self.api.send_message(self.settings.channel_id, body, **styled)
        if content and publishable(content):
            content.publish(posted["message_id"])
            self.store.save_content(content)
        self.store.record_thread(posted["message_id"], 0, slot_key=slot.key)
        log.info("published %s as message %s", slot.key, posted["message_id"])

    # --- preparing ----------------------------------------------------------

    def prepare_upcoming(self) -> None:
        """Load the plan, then draft whatever it does not cover.

        The Writer fills the daily grid only outside the plan's own dates.
        """
        self.apply_plan()
        self.push_cards()
        planned = load_planned()
        upcoming = [s for s in slots_needing_approval()
                    if s.key not in planned and not self.in_campaign(s.at)]
        log.debug("preparing: %s slot(s)", len(upcoming))
        for slot in upcoming:
            existing = self.store.get_content(slot.key)

            if existing and existing.state not in NEEDS_DRAFTING:
                log.debug("%s already %s", slot.key, existing.state.value)
                if (existing.state is State.PENDING_APPROVAL
                        and not self.store.get_runtime(f"card_sent:{slot.key}")):
                    log.warning("%s is pending approval but its card was never "
                                "delivered; resending", slot.key)
                    self._send_for_approval(existing, slot)
                continue
            if existing:
                # A draft that still owes work used to block its slot forever:
                # the check was "does content exist" rather than "is it still
                # viable". Pressing ✏️ Qayta yozish was the worst case — it moves
                # content to DRAFTING, which is not REJECTED, so asking for a
                # rewrite silently killed the slot instead of producing one.
                attempts = int(self.store.get_runtime(f"redraft:{slot.key}") or 0)
                if attempts >= MAX_REDRAFTS:
                    log.warning("%s still %s after %s attempts; leaving it to the "
                                "backup pool", slot.key, existing.state.value, attempts)
                    continue
                self.store.set_runtime(f"redraft:{slot.key}", str(attempts + 1))
                log.info("%s is %s; redrafting (attempt %s)",
                         slot.key, existing.state.value, attempts + 1)

            kind = kind_for(slot)

            log.info("drafting %s for %s", kind, slot.key)
            post = write_post(
                kind,
                api_key=self.settings.anthropic_api_key or "",
                openai_key=self.settings.openai_api_key or "",
                model=self.settings.model,
                brief=POST_KINDS.get(kind),
                recent=[c.text for c in self.store.content_in_state(State.PUBLISHED)][-5:],
            )
            content = Content(slot_key=slot.key, kind=kind, text=post.text,
                              seed_comment=post.seed_comment)

            if not post.ok:
                # Never silently ship what the critic would not pass.
                log.warning("%s not publishable: %s", slot.key, post.problem)
                self._send_problem(slot, post)
                content.reject(post.problem)
                self.store.save_content(content)
                continue

            # Bind the visual now, not at publish time. Founder direction is that
            # every post ships with a visual, and an approver who only ever sees
            # the caption is approving half the post. Choosing the asset after
            # approval would also mean what shipped was not what was said yes to.
            asset = pick_asset(kind, used=self._assets_used())
            content.attach_media(asset.id if asset else CARD)
            if not asset:
                log.info("%s (%s) has no matching photograph; it gets a card",
                         slot.key, kind)

            content.submit_for_approval()
            self.store.save_content(content)
            if self._send_for_approval(content, slot):
                log.info("approval card sent for %s (%s) with %s", slot.key, kind,
                         asset.id if asset else "no media")
            else:
                log.warning("card for %s did not send; will retry", slot.key)

    def apply_plan(self) -> int:
        """Put every written post into the schedule. Returns how many are new.

        A planned post wins over whatever the Writer drafted for its slot, and is
        rebuilt only when the FILE changes. It used to be rebuilt whenever the
        stored text differed from the file, which is exactly what a founder's own
        correction looks like: the edit was undone within fifteen minutes, and a
        removed post came back. Approved content is never touched.
        """
        now, new, planned = now_tashkent(), 0, load_planned()
        # A post taken out of the file goes out of the schedule too, unless someone
        # already approved it.
        for content, _ in self.desk.upcoming(only_waiting=True):
            key = content.slot_key
            if key not in planned and self.store.get_runtime(f"plan:{key}"):
                content.reject()
                self.store.save_content(content)
                self.store.set_runtime(f"plan:{key}", "")
                log.info("%s withdrawn: no longer in the plan", key)
        for key, plan in planned.items():
            existing = self.store.get_content(key)
            slot = self.desk.slot_of(existing) if existing else slot_from_key(key)
            if slot.at <= now:
                continue
            if existing and self.store.get_runtime(f"plan:{key}") == plan.digest:
                continue
            if existing and existing.frozen:
                self._offer_newer(key, slot, plan)
                continue
            content = Content(slot_key=key, kind=plan.kind, text=plan.text,
                              seed_comment=plan.seed_comment,
                              publish_at=existing.publish_at if existing else None)
            for ref in (plan.assets or (plan.asset or CARD,)):
                content.attach_media(ref)
            content.submit_for_approval()
            self.store.save_content(content)
            self.store.set_runtime(f"plan:{key}", plan.digest)
            self.store.set_runtime(f"card_sent:{key}", "")
            log.info("%s loaded from the plan (%s)", key, plan.kind)
            new += 1
        if new and not self.dry_run and self.settings.admin_chat_id:
            try:
                self.desk.show_menu(
                    self.settings.admin_chat_id,
                    f"📅 <b>Rejaga {new} ta yangi post qoʻshildi.</b>\n\n"
                    "Hammasini pastdagi tugmalar bilan koʻrasiz. Faqat siz tasdiqlagan "
                    "postlar kanalga chiqadi.")
                self.desk.show_list(self.settings.admin_chat_id)
            except TelegramError:
                log.exception("could not announce the new plan")
        return new

    def _offer_newer(self, key: str, slot: Slot, plan) -> None:
        """Say once that an approved post has been rewritten since. Never swap it."""
        if self.store.get_runtime(f"offered:{key}") == plan.digest:
            return
        self.store.set_runtime(f"offered:{key}", plan.digest)
        self._alert(
            f"📝 <b>{slot.at:%d.%m, %H:%M} postining yangi matni tayyor.</b>\n"
            "Hozir eskisi tasdiqlangan va oʻshanisi chiqadi. Yangisini olsangiz, uni "
            "qaytadan tasdiqlaysiz.",
            reply_markup={"inline_keyboard": [[
                {"text": "📝 Yangi matnni olish",
                 "callback_data": approval.callback_data("nw", key)}]]})

    def push_cards(self) -> None:
        """Send the next posts for a decision, and mention them once more if ignored."""
        now = now_tashkent()
        for content, slot in self.desk.upcoming(only_waiting=True):
            if slot.at - now > CARD_HORIZON:
                break
            key = content.slot_key
            if not self.store.get_runtime(f"card_sent:{key}"):
                self._send_for_approval(content, slot)
            reminder = f"reminded:{key}:{slot.at:%d%H%M}"
            if slot.at - now <= REMIND_BEFORE and not self.store.get_runtime(reminder):
                self.store.set_runtime(reminder, now.isoformat())
                self._alert(
                    f"⚠️ <b>{slot.at:%H:%M} posti hali tasdiqlanmagan.</b> Tasdiqlanmasa, "
                    f"kanalga chiqmaydi.\n{escape(content.text.splitlines()[0])}",
                    reply_markup={"inline_keyboard": [[
                        {"text": "👀 Postni ochish",
                         "callback_data": approval.callback_data("vw", key)}]]})

    def _send_for_approval(self, content: Content, slot: Slot, *,
                           chat: int | None = None) -> bool:
        """Deliver the card, and record delivery only once it has happened.

        The state used to be committed before the send. If the send then failed,
        the slot sat in PENDING_APPROVAL forever — the guard in prepare_upcoming
        skips anything not REJECTED, so the card was never retried and the
        founders simply never saw that slot again.
        """
        chat = chat or self.settings.admin_chat_id
        if self.dry_run or not chat:
            log.info("[dry-run] approval card for %s", slot.key)
            return False
        body = approval.card(content, slot, self.desk.header(content, slot))
        buttons = self.desk.buttons(content)
        visual = self.visual(content, content.kind, content.text)
        try:
            if visual[0] == "album" or (visual[0] and len(body) > CAPTION_CAP):
                # Two reasons to split. A body too long to ride as a caption, and
                # an album — Telegram refuses an inline keyboard on a media
                # group, so the buttons must follow as their own message or the
                # card arrives with nothing to press.
                self._deliver(chat, visual, "")
                sent = self.api.send_message(chat, body,
                                             parse_mode="HTML", reply_markup=buttons)
                sent = anchor(sent)
            else:
                # The card IS the post: the visual with the caption under it,
                # exactly as the channel will see it. A preview that differs from
                # production is worse than no preview.
                sent = self._deliver(chat, visual, body,
                                     parse_mode="HTML", reply_markup=buttons)
        except TelegramError:
            # Left unrecorded on purpose: the next pass retries it.
            log.exception("approval card for %s did not send; will retry", slot.key)
            return False
        self.store.set_runtime(f"card_sent:{slot.key}", now_tashkent().isoformat())
        log.info("post %s (%s) shown in chat %s", slot.key, content.state.value, chat)
        if isinstance(sent, dict) and sent.get("message_id"):
            self.store.set_runtime(f"card:{sent['message_id']}", slot.key)
        return True

    def unanswered_questions(self) -> int:
        """Escalations nobody has replied to yet.

        An answered card has its link cleared, so a surviving link is a member
        still waiting. The count matters more than it sounds: the whole promise
        is one hour a week, and that only works if the hour is spent on things
        that are actually waiting rather than on checking whether anything is.
        """
        return sum(1 for row in self.store._conn.execute(
            "SELECT value FROM runtime WHERE key LIKE 'esc:%' AND value != ''"))

    def ping_if_questions_are_waiting(self, *, quiet_hours: int = 6) -> bool:
        """Nudge the founders when the community is owed an answer.

        Rate-limited hard. A reminder that arrives every fifteen minutes is
        noise, and noise is how a real alert gets ignored.
        """
        waiting = self.unanswered_questions()
        if not waiting:
            return False

        last = self.store.get_runtime("last_waiting_ping")
        now = now_tashkent()
        if last:
            since = (now - datetime.fromisoformat(last)).total_seconds()
            if since < quiet_hours * 3600:
                return False

        self.store.set_runtime("last_waiting_ping", now.isoformat())
        self._alert(
            f"⏳ <b>{waiting} ta savol</b> sizning javobingizni kutmoqda.\n"
            f"<i>Har biriga shu chatda javob yozsangiz, aʼzoga yetkazaman.</i>"
        )
        log.info("pinged the founders about %s unanswered question(s)", waiting)
        return True

    def _assets_used(self) -> set[str]:
        return {row[0] for row in self.store._conn.execute(
            "SELECT value FROM runtime WHERE key LIKE 'asset_used:%'")}

    def bound_asset(self, content: Content | None):
        """The library asset this content was drafted and approved with, if any."""
        bound = self.bound_assets(content)
        return bound[0] if bound else None

    def bound_assets(self, content: Content | None) -> list:
        """Every library asset bound to this content, in order.

        Usually one. A comparison post binds two, because the whole point is
        seeing them together — the same prompt through two models is not two
        posts, it is one post with two pictures.
        """
        if not content or not content.media_paths:
            return []
        found = [asset_by_id(ref) for ref in content.media_paths if ref != CARD]
        return [a for a in found if a]

    def visual(self, content: Content | None, kind: str, text: str):
        """What accompanies this post: ("asset", Asset), ("card", png), or (None, None).

        A card is not stored, only recorded as a sentinel — the render is
        deterministic, so drawing it at send time is cheaper than managing files
        on a volume and cannot go stale against the text it illustrates.
        """
        bound = self.bound_assets(content)
        if len(bound) > 1:
            # An album, of stills or of clips. This used to filter to photos
            # only, which meant a two-VIDEO comparison silently fell through to
            # the single-asset branch and published half of itself with no
            # error — the project's recurring failure, once more.
            return "album", bound[:10]
        if bound:
            return "asset", bound[0]
        if content and CARD in content.media_paths:
            # A planned post may say what its card should carry. Read from the
            # plan at send time rather than persisting it: the plan file is the
            # source, and this avoids a schema change for one string.
            plan = load_planned().get(content.slot_key)
            on_card = plan.card_text if plan and plan.card_text else text
            try:
                return "card", cards.render_post(kind, on_card)
            except Exception:
                # A card is a nice-to-have; the post is not. Never lose a slot
                # to the renderer.
                log.exception("card render failed for %s; falling back to text", kind)
        return None, None

    @staticmethod
    def _album_item(asset):
        """One entry for a media group: (filename, bytes, kind?).

        A local asset is read from disk. A remote one is fetched — and images go
        through fetch_image, which re-encodes oversized PNGs, while video goes
        through fetch_bytes, because re-encoding an mp4 as JPEG hands Telegram a
        corrupt file.
        """
        if asset.local:
            # Declared local: the file IS the asset and there is no URL to fall
            # back to. Say so plainly rather than handing "" to httpx, which
            # surfaces twenty frames down as UnsupportedProtocol and names
            # nothing. This exact fall-through hid a missing-file bug through a
            # local green test run and a red CI.
            if not (asset.path and asset.path.is_file()):
                raise FileNotFoundError(
                    f"{asset.id} declares local={asset.local!r} but the file is "
                    f"not there. It has no URL, so there is nothing to send."
                )
            blob = asset.path.read_bytes()
            return ((f"{asset.id}.mp4", blob, "video") if asset.is_video
                    else (f"{asset.id}.jpg", blob))
        if asset.is_video:
            return (f"{asset.id}.mp4", fetch_bytes(asset.url), "video")
        return (f"{asset.id}.jpg", fetch_image(asset.url))

    def _deliver(self, chat_id: int, visual, body: str, *,
                 parse_mode: str | None = None, reply_markup: dict | None = None) -> dict:
        """Send a post — or its preview — as the visual with the words under it."""
        shape, ref = visual
        if shape == "album":
            # Fetched and uploaded rather than sent by URL: Telegram caps a
            # URL-fetched photo at 5MB and a 2K render goes past it. Video goes
            # through fetch_bytes, because fetch_image re-encodes as JPEG and
            # would hand Telegram a corrupted file.
            items = [self._album_item(a) for a in ref]
            return self.api.send_media_group(
                chat_id, items, caption=body or None, parse_mode=parse_mode,
            )
        if shape == "asset":
            if ref.local:
                if not (ref.path and ref.path.is_file()):
                    raise FileNotFoundError(
                        f"{ref.id} declares local={ref.local!r} but the file is not there."
                    )
                # No URL to hand Telegram. Upload the bytes we already have.
                return self.api.upload_photo(
                    chat_id, ref.path.read_bytes(), filename=f"{ref.id}.jpg",
                    caption=body, parse_mode=parse_mode, reply_markup=reply_markup)
            sender = self.api.send_video if ref.is_video else self.api.send_photo
            try:
                return sender(chat_id, ref.url, caption=body, parse_mode=parse_mode,
                              reply_markup=reply_markup)
            except TelegramError as exc:
                # Telegram fetches a URL itself, and caps photos sent that way at
                # 5MB — a 2K card crosses that easily, and the only symptom is
                # "failed to get HTTP URL content". Fetching it here and uploading
                # the bytes raises the ceiling to 10MB and also survives a CDN
                # that refuses Telegram's fetcher.
                if ref.is_video:
                    raise
                log.warning("URL send failed (%s); fetching and uploading instead", exc)
                return self.api.upload_photo(
                    chat_id, fetch_image(ref.url), filename=f"{ref.id}.jpg",
                    caption=body, parse_mode=parse_mode, reply_markup=reply_markup)
        if shape == "card":
            return self.api.upload_photo(chat_id, ref, caption=body,
                                         parse_mode=parse_mode, reply_markup=reply_markup)
        return self.api.send_message(chat_id, body, parse_mode=parse_mode,
                                     reply_markup=reply_markup)

    def pending_approvals(self) -> list[tuple[Content, Slot]]:
        return [
            (c, self.desk.slot_of(c))
            for c in self.store.content_in_state(State.PENDING_APPROVAL)
        ]

    def send_pending_digest(self, chat: int | None = None) -> int:
        """Re-send every card still awaiting a decision.

        Cards arrive as slots cross the drafting horizon, which in Tashkent time
        can be the middle of the night in Sweden. One missed notification used to
        mean that post was gone. This makes the queue pullable on demand.
        """
        waiting = sorted(self.pending_approvals(), key=lambda pair: pair[1].at)
        if not waiting:
            self._alert("✅ Hammasi koʻrildi — kutayotgan post yoʻq.", chat)
            return 0
        self._alert(f"🗂 <b>{len(waiting)} ta post</b> tasdiqlashni kutmoqda:", chat)
        for content, slot in waiting:
            self.ensure_media(content, slot)
            self._send_for_approval(content, slot, chat=chat)
        return len(waiting)

    def ensure_media(self, content: Content, slot: Slot) -> None:
        """Bind a visual to content drafted before visuals were bound.

        Anything already in the queue was written when the asset was chosen at
        publish time, so it carries none. Resending those as bare text would
        reproduce the very thing being fixed.
        """
        if content.media_paths or content.frozen:
            return
        asset = pick_asset(content.kind, used=self._assets_used())
        content.attach_media(asset.id if asset else CARD)
        self.store.save_content(content)
        log.info("bound %s to %s on resend", asset.id if asset else "a card", slot.key)

    def _alert(self, html: str, chat: int | None = None, **kw) -> None:
        """Tell the founders something went wrong, and never raise doing it.

        A missed slot used to be entirely invisible: the channel simply stayed
        quiet and nobody knew until someone thought to look. Silence is the one
        failure mode this bot must never keep to itself.
        """
        if self.dry_run or not self.settings.admin_chat_id:
            return
        try:
            self.api.send_message(chat or self.settings.admin_chat_id, html,
                                  parse_mode="HTML", **kw)
        except Exception:
            log.exception("could not deliver alert to the admin chat")

    def _send_problem(self, slot: Slot, post) -> None:
        if self.dry_run or not self.settings.admin_chat_id:
            return
        self.api.send_message(
            self.settings.admin_chat_id,
            f"⚠️ <b>{slot.key}</b> ({post.kind}) tayyor emas\n\n<code>{post.problem}</code>",
            parse_mode="HTML",
        )

    # --- the loop -----------------------------------------------------------

    def tick(self) -> None:
        self.drain_updates()   # approvals arriving now must be seen before publishing
        self.publish_due()

    def greet(self) -> None:
        """Once per start: leave one entry in the "/" menu, and check the answers.

        The typed commands keep working for whoever knows them. Listing them is
        what made the bot look like something you operate by typing.
        """
        try:
            self.api.set_my_commands([{"command": "start", "description": "Menyuni ochish"}])
        except TelegramError as exc:
            log.warning("could not set the command menu: %s", exc)
        from app.selftest import start as start_selftest

        start_selftest(self)

    def run(self, *, prepare_every: int = 900) -> None:
        last_prepare = float("-inf")
        self.report_state()
        self.greet()
        log.info("runtime started; next slot handling on tick")
        while True:
            try:
                self.tick()
                if time.monotonic() - last_prepare > prepare_every:
                    self.prepare_upcoming()
                    last_prepare = time.monotonic()
            except TelegramError as exc:
                wait = exc.retry_after or 5
                log.warning("telegram error: %s (waiting %ss)", exc, wait)
                time.sleep(wait)
            except Exception:
                log.exception("tick failed")
                time.sleep(10)


def build(settings: Settings | None = None, *, db_path: str = "data/bot.db",
          dry_run: bool = False) -> Runtime:
    settings = settings or Settings.load()
    api = BotAPI(settings.bot_token)
    me = api.get_me()
    return Runtime(
        settings=settings, store=Store(db_path), api=api,
        bot_id=me["id"], dry_run=dry_run,
    )
