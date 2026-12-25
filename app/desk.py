"""The founders' desk: the whole channel, run from buttons in the bot's own chat.

Until now the bot was driven by typed commands and by cards that arrived when a
slot crossed the drafting horizon. Nothing showed the plan. This is the screen for
that: every scheduled post, the exact post behind each line, and what may be done
to it. The typed commands still work underneath; nobody has to know them.

Three rules shape it:

* **A press decides nothing on its own.** Every action re-checks who pressed and
  what state the post is in, because callback_data can be sent by anyone.
* **Approved content stays immutable.** Changing it means taking the approval back
  first, and the changed post needs its own yes.
* **What is shown is what ships.** The post view is the real visual with the real
  text under it, through the same delivery code the channel uses.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime, timedelta
from html import escape

from app.spine.approval import callback_data
from app.spine.planned import load as load_planned
from app.spine.scheduler import TASHKENT, Slot, now_tashkent, slot_from_key
from app.spine.states import Content, State
from app.telegram.api import TelegramError
from app.text.markup import from_message, to_html

log = logging.getLogger("desk")

PLAN, WAITING, QUESTIONS, TRY, STATUS = (
    "📅 Rejadagi postlar", "⏳ Tasdiqlash", "❓ Savollar", "🧪 Javobni sinash", "📊 Holat",
)
MENU = {
    "keyboard": [[{"text": PLAN}, {"text": WAITING}],
                 [{"text": QUESTIONS}, {"text": TRY}],
                 [{"text": STATUS}]],
    "resize_keyboard": True, "is_persistent": True,
}

PER_PAGE = 8
DAYS = ("Du", "Se", "Cho", "Pa", "Ju", "Sha", "Yak")
FULL_DAYS = ("Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba")
MOVE_HOURS = ((10, 0), (13, 0), (18, 0), (20, 0), (21, 0))

ICON = {
    State.PENDING_APPROVAL: "⏳", State.SCHEDULED: "✅", State.APPROVED: "✅",
    State.PUBLISHED: "📢", State.REJECTED: "🗑", State.EXPIRED: "⌛️",
    State.DRAFTING: "✏️", State.NEEDS_REVISION: "✏️",
}
WORDS = {
    State.PENDING_APPROVAL: "tasdiqlashni kutyapti", State.SCHEDULED: "tasdiqlangan",
    State.APPROVED: "tasdiqlangan", State.PUBLISHED: "kanalga chiqdi",
    State.REJECTED: "olib tashlangan", State.EXPIRED: "vaqti oʻtdi, chiqmadi",
    State.DRAFTING: "yozilyapti", State.NEEDS_REVISION: "yozilyapti",
}

#: How long a typed answer is waited for, and how long an invitation lives.
EXPECT_S = 30 * 60
INVITE_S = 24 * 3600

WELCOME = (
    "Assalomu alaykum! Men AI CREATORS kanalining AI yordamchisiman 🤖\n\n"
    "Savolingiz boʻlsa, kanaldagi post tagiga izoh qilib yozing. Oʻsha yerda javob beraman.\n\n"
    "Kontentingizda nima xalaqit berayotganini bilmoqchi boʻlsangiz, bepul diagnostikadan oʻting."
)


def when(at: datetime) -> str:
    return f"{DAYS[at.weekday()]} {at:%d.%m} · {at:%H:%M}"


def title(text: str, limit: int = 30) -> str:
    first = text.strip().split("\n")[0]
    return first if len(first) <= limit else first[:limit].rstrip(" ,.") + "…"


def button(text: str, action: str, arg: str = "") -> dict:
    return {"text": text, "callback_data": callback_data(action, arg)}


class Desk:
    """Admin screens over a Runtime. Holds no state of its own."""

    def __init__(self, rt):
        self.rt = rt

    @property
    def store(self):
        return self.rt.store

    @property
    def api(self):
        return self.rt.api

    # --- who ----------------------------------------------------------------

    def approvers(self) -> tuple[int, ...]:
        added = tuple(int(uid) for uid, _ in self.store.runtime_items("approver:"))
        return tuple(self.rt.settings.approver_ids) + added

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.approvers()

    # --- schedule -----------------------------------------------------------

    def slot_of(self, content: Content) -> Slot:
        if content.publish_at:
            return Slot(content.publish_at.astimezone(TASHKENT), content.slot_key)
        return slot_from_key(content.slot_key)

    def upcoming(self, *, only_waiting: bool = False) -> list[tuple[Content, Slot]]:
        """Every post still ahead of us, in the order it goes out."""
        now = now_tashkent()
        wanted = ({State.PENDING_APPROVAL} if only_waiting
                  else {State.PENDING_APPROVAL, State.APPROVED, State.SCHEDULED})
        rows = [(c, self.slot_of(c)) for c in self.store.all_content() if c.state in wanted]
        return sorted((r for r in rows if r[1].at > now), key=lambda r: r[1].at)

    # --- private messages ---------------------------------------------------

    def handle_private(self, message: dict) -> bool:
        """A private message. Returns False when the older handlers should see it."""
        user = message.get("from") or {}
        uid, chat = user.get("id"), message["chat"]["id"]
        raw = (message.get("text") or "").strip()

        if raw.startswith("/start inv-"):
            self.accept_invite(raw.removeprefix("/start inv-").strip(), user, chat)
            return True
        if not self.is_admin(uid):
            if raw.startswith("/start"):
                self.welcome(chat)
            return True

        screens = {PLAN: lambda: self.show_list(chat), QUESTIONS: lambda: self.show_questions(chat),
                   WAITING: lambda: self.show_list(chat, only_waiting=True),
                   TRY: lambda: self.ask_for(uid, chat, "try", "Kanalda soʻraladigandek savol yozing. "
                        "Javobni faqat siz koʻrasiz, kanalga chiqmaydi."),
                   STATUS: lambda: self.show_status(chat)}
        if raw in screens:
            self.store.set_runtime(f"expect:{uid}", "")
            screens[raw]()
            return True
        if raw.lower() in ("/start", "/menu", "menu", "menyu"):
            self.show_menu(chat)
            return True

        if not message.get("reply_to_message") and not raw.startswith("/"):
            expected = self.expected(uid)
            if expected and raw:
                self.store.set_runtime(f"expect:{uid}", "")
                what, arg = expected
                if what == "try":
                    self.try_answer(chat, raw)
                elif what == "edit":
                    self.rt.edit_post(arg, from_message(message["text"], message.get("entities")), chat)
                elif what == "answer":
                    if not self.rt.relay_founder_answer(int(arg), raw, chat):
                        self.say(chat, "Bu savolga javob allaqachon yuborilgan.")
                return True
            if raw:
                self.show_menu(chat, "Pastdagi tugmalardan birini tanlang 👇")
                return True
        return False

    def ask_for(self, uid: int, chat: int, what: str, prompt: str, arg: str = "") -> None:
        self.store.set_runtime(f"expect:{uid}", json.dumps([what, arg, time.time()]))
        self.say(chat, prompt, reply_markup={"inline_keyboard": [[button("✖️ Bekor qilish", "xx")]]})

    def expected(self, uid: int) -> tuple[str, str] | None:
        stored = self.store.get_runtime(f"expect:{uid}")
        if not stored:
            return None
        what, arg, since = json.loads(stored)
        return (what, arg) if time.time() - since < EXPECT_S else None

    def say(self, chat: int, html: str, **kw) -> dict:
        return self.api.send_message(chat, html, parse_mode="HTML", **kw)

    def welcome(self, chat: int) -> None:
        name = self.rt.settings.channel_username or "aicreatorsuz"
        self.say(chat, escape(WELCOME, quote=False), reply_markup={"inline_keyboard": [
            [{"text": "Kanalga oʻtish", "url": f"https://t.me/{name}"}],
            [{"text": "Bepul diagnostika", "url": "https://diagnose.aicreator.academy"}],
        ]})

    def show_menu(self, chat: int, text: str = "") -> None:
        ahead = self.upcoming()
        waiting = sum(1 for c, _ in ahead if c.state is State.PENDING_APPROVAL)
        self.say(chat, text or (
            "<b>AI CREATORS kanali</b>\n\n"
            f"📅 Rejada: <b>{len(ahead)}</b> ta post\n"
            f"⏳ Tasdiqlashni kutyapti: <b>{waiting}</b>\n"
            f"❓ Javobsiz savollar: <b>{self.rt.unanswered_questions()}</b>"
            + ("\n\n⏸ <b>Chop etish toʻxtatilgan.</b> Yoqish: 📊 Holat" if self.rt.paused else "")
        ), reply_markup=MENU)

    # --- the plan -----------------------------------------------------------

    def list_screen(self, page: int, only_waiting: bool) -> tuple[str, dict]:
        rows = self.upcoming(only_waiting=only_waiting)
        pages = max(1, -(-len(rows) // PER_PAGE))
        page = min(max(page, 0), pages - 1)
        approved = sum(1 for c, _ in rows if c.state is not State.PENDING_APPROVAL)
        if only_waiting:
            head = f"⏳ <b>Tasdiqlashni kutyapti: {len(rows)} ta</b>"
        else:
            head = (f"📅 <b>Rejada {len(rows)} ta post</b>\n"
                    f"✅ {approved} ta tasdiqlangan · ⏳ {len(rows) - approved} ta kutyapti")
        if not rows:
            head = ("✅ Hammasi koʻrilgan, kutayotgan post yoʻq." if only_waiting
                    else "📅 Rejada post yoʻq.")
        else:
            head += "\n\nPostni koʻrish uchun ustiga bosing."
        kind = "w" if only_waiting else "a"
        keys = [[button(f"{ICON[c.state]} {when(s.at)} · {title(c.text)}", "vw", c.slot_key)]
                for c, s in rows[page * PER_PAGE:(page + 1) * PER_PAGE]]
        if pages > 1:
            keys.append([button("◀️", "pl", f"{kind}{(page - 1) % pages}"),
                         button(f"{page + 1} / {pages}", "pl", f"{kind}{page}"),
                         button("▶️", "pl", f"{kind}{(page + 1) % pages}")])
        return head, {"inline_keyboard": keys}

    def show_list(self, chat: int, page: int = 0, only_waiting: bool = False,
                  edit: int | None = None) -> None:
        text, markup = self.list_screen(page, only_waiting)
        if edit is None:
            self.say(chat, text, reply_markup=markup)
            return
        try:
            self.api.edit_message_text(chat, edit, text, parse_mode="HTML", reply_markup=markup)
        except TelegramError as exc:
            if "not modified" not in exc.description:
                self.say(chat, text, reply_markup=markup)

    def buttons(self, content: Content) -> dict:
        """What may be done to this post right now. The state decides, not the screen."""
        key, rows = content.slot_key, []
        if content.state is State.PENDING_APPROVAL:
            rows.append([button("✅ Tasdiqlash", "ok", key)])
            rows.append([button("✏️ Matnni oʻzgartirish", "ed", key), button("🕘 Vaqti", "mv", key)])
            rows.append([button("🗑 Olib tashlash", "no", key)])
        elif content.state in (State.SCHEDULED, State.APPROVED):
            rows.append([button("↩️ Tasdiqni qaytarib olish", "re", key)])
        elif content.state in (State.REJECTED, State.EXPIRED):
            rows.append([button("↩️ Rejaga qaytarish", "re", key)])
        rows.append([button("◀️ Oldingi", "pv", key), button("Keyingi ▶️", "nx", key)])
        rows.append([button("📅 Hamma postlar", "pl", "a0")])
        return {"inline_keyboard": rows}

    def header(self, content: Content, slot: Slot) -> str:
        plan = load_planned().get(content.slot_key)
        note = f"\n❗️ <i>{escape(plan.admin_note, quote=False)}</i>" if plan and plan.admin_note else ""
        return (f"{ICON[content.state]} <b>{FULL_DAYS[slot.at.weekday()]}, {slot.at:%d.%m}, "
                f"{slot.at:%H:%M}</b> · {WORDS[content.state]}{note}")

    def show_post(self, chat: int, content: Content) -> bool:
        return self.rt._send_for_approval(content, self.slot_of(content), chat=chat)

    def neighbour(self, slot_key: str, step: int) -> Content | None:
        rows = self.upcoming()
        keys = [c.slot_key for c, _ in rows]
        if not keys:
            return None
        if slot_key in keys:
            return rows[(keys.index(slot_key) + step) % len(rows)][0]
        return rows[0 if step > 0 else -1][0]

    def move_screen(self, content: Content) -> tuple[str, dict]:
        slot, now, key = self.slot_of(content), now_tashkent(), content.slot_key
        rows = []
        for offset in range(-1, 4):
            day = slot.at + timedelta(days=offset)
            row = [button(f"{when(t) if i == 0 else f'{t:%H:%M}'}", "mt", f"{key}|{t:%m%d%H%M}")
                   for i, t in enumerate(day.replace(hour=h, minute=m) for h, m in MOVE_HOURS)
                   if t > now]
            if row:
                rows.append(row[:1])
                if row[1:]:
                    rows.append(row[1:])
        rows.append([button("✖️ Bekor qilish", "xx")])
        return (f"🕘 <b>{escape(title(content.text, 60), quote=False)}</b>\n"
                f"Hozir: {when(slot.at)} (Toshkent vaqti)\n\nQachon chiqsin?",
                {"inline_keyboard": rows})

    def move(self, content: Content, stamp: str) -> str:
        """Change when a pending post goes out. Returns what to tell the founder."""
        now = now_tashkent()
        at = datetime.strptime(f"{now.year}{stamp}", "%Y%m%d%H%M").replace(tzinfo=TASHKENT)
        if at < now - timedelta(days=60):   # a December post moved into January
            at = at.replace(year=now.year + 1)
        if at <= now:
            return "Bu vaqt oʻtib ketgan"
        clash = [c for c, s in self.upcoming() if s.at == at and c.slot_key != content.slot_key]
        if clash:
            return f"Bu vaqtda boshqa post bor: {title(clash[0].text, 40)}"
        content.publish_at = at
        self.store.save_content(content)
        log.info("%s moved to %s", content.slot_key, at.isoformat())
        return ""

    # --- questions ----------------------------------------------------------

    def show_questions(self, chat: int) -> None:
        open_cards = sorted(((int(k), json.loads(v)) for k, v in self.store.runtime_items("esc:")),
                            reverse=True)
        if not open_cards:
            self.say(chat, "✅ Javobsiz savol yoʻq.")
            return
        self.say(chat, f"❓ <b>Javobsiz savollar: {len(open_cards)} ta</b>"
                 + ("\nEng yangi 5 tasi:" if len(open_cards) > 5 else ""),
                 reply_markup={"inline_keyboard": [[button("Hammasini yopish", "qx", "all")]]}
                 if len(open_cards) > 5 else None)
        group = str(abs(self.rt.settings.discussion_group_id)).removeprefix("100")
        for card_id, link in open_cards[:5]:
            text = escape(link.get("text") or "(matni saqlanmagan, havolani oching)", quote=False)
            self.say(chat, f"<b>{escape(link.get('author', '?'), quote=False)}</b>: {text}",
                     reply_markup={"inline_keyboard": [
                         [button("✍️ Javob yozish", "qa", str(card_id)),
                          button("Yopish", "qx", str(card_id))],
                         [{"text": "Izohni ochish",
                           "url": f"https://t.me/c/{group}/{link['member_message_id']}"}]]})

    def try_answer(self, chat: int, question: str) -> None:
        self.say(chat, "Javob tayyorlayapman…")
        try:
            draft, finding = self.rt.answer(self.rt.practice_context(question))
        except Exception as exc:
            log.exception("practice answer failed")
            self.say(chat, f"⚠️ Javob chiqmadi: <code>{escape(type(exc).__name__)}</code>")
            return
        if draft.is_reply:
            sources = ", ".join(draft.grounded_on) or "umumiy suhbat"
            self.say(chat, f"💬 <b>Kanalda shunday javob berardim:</b>\n\n{to_html(draft.draft)}\n\n"
                     f"<i>Manba: {escape(sources, quote=False)}</i>",
                     reply_markup={"inline_keyboard": [[button("Yana sinash", "tr")]]})
        else:
            self.say(chat, "🔴 <b>Bunga oʻzim javob bermasdim, sizdan soʻrardim:</b>\n\n"
                     f"{escape(draft.needs_from_founders or draft.reasoning, quote=False)}",
                     reply_markup={"inline_keyboard": [[button("Yana sinash", "tr")]]})

    # --- status and access --------------------------------------------------

    def status_screen(self) -> tuple[str, dict]:
        ahead = self.upcoming()
        following = ahead[0] if ahead else None
        paused = self.rt.paused
        lines = [
            "⏸ <b>Chop etish toʻxtatilgan</b>\nTasdiqlangan postlar ham kanalga chiqmaydi. "
            "Izohlarga javob berish ishlayapti." if paused
            else "▶️ <b>Chop etish yoqilgan</b>\nFaqat tasdiqlangan postlar chiqadi.", "",
            f"🗓 Keyingi post: <b>{when(following[1].at)}</b> · {WORDS[following[0].state]}\n"
            f"{escape(title(following[0].text, 60), quote=False)}" if following
            else "🗓 Rejada post yoʻq",
            f"⏳ Tasdiqlashni kutyapti: <b>{sum(1 for c, _ in ahead if c.state is State.PENDING_APPROVAL)}</b>",
            f"❓ Javobsiz savollar: <b>{self.rt.unanswered_questions()}</b>",
        ]
        rows = [[button("▶️ Chop etishni yoqish", "rs") if paused
                 else button("⏸ Chop etishni toʻxtatish", "ps")],
                [button("👤 Yana bir kishini qoʻshish", "iv")]]
        rows += [[button(f"❌ {name} ni olib tashlash", "rm", uid)]
                 for uid, name in self.store.runtime_items("approver:")]
        return "\n".join(lines), {"inline_keyboard": rows}

    def show_status(self, chat: int, edit: int | None = None) -> None:
        text, markup = self.status_screen()
        if edit is None:
            self.say(chat, text, reply_markup=markup)
        else:
            self.api.edit_message_text(chat, edit, text, parse_mode="HTML", reply_markup=markup)

    def invite(self, chat: int) -> None:
        """A one-time link that gives one person this same desk.

        The allowlist lives in the server's environment, which the founders cannot
        reach from a phone. The token is unguessable, dies on first use or after a
        day, and whoever uses it is named to everyone already on the list.
        """
        token = secrets.token_urlsafe(18)
        self.store.set_runtime(f"invite:{token}", str(time.time()))
        self.say(chat, "Bu havolani faqat sherigingizga yuboring. U bir marta ishlaydi va "
                 "24 soatdan keyin yopiladi:\n\n"
                 f"https://t.me/{self.rt.settings.bot_username}?start=inv-{token}\n\n"
                 "Havolani ochgan odam postlarni koʻradi, tasdiqlaydi va oʻzgartira oladi.")

    def accept_invite(self, token: str, user: dict, chat: int) -> None:
        issued = self.store.get_runtime(f"invite:{token}") if token else None
        if not issued or time.time() - float(issued) > INVITE_S:
            self.say(chat, "Bu havola eskirgan. Yangisini soʻrang.")
            return
        self.store.set_runtime(f"invite:{token}", "")
        name = user.get("first_name") or str(user["id"])
        if not self.is_admin(user["id"]):
            for other in {self.rt.settings.admin_chat_id, *self.approvers()} - {None}:
                try:
                    self.say(other, f"👤 <b>{escape(name, quote=False)}</b> endi postlarni "
                             "tasdiqlay oladi. Olib tashlash: 📊 Holat")
                except TelegramError as exc:
                    log.warning("could not announce the new approver: %s", exc)
            self.store.set_runtime(f"approver:{user['id']}", name)
            log.warning("user %s joined as an approver by invitation", user["id"])
        self.show_menu(chat)

    # --- buttons ------------------------------------------------------------

    #: Actions this desk owns. Approve and reject stay in spine/approval.py, where
    #: the rules about who may decide and from which state already live.
    ACTIONS = {"pl", "vw", "nw", "ed", "mv", "mt", "re", "pv", "nx", "qa", "qx", "tr",
               "ps", "rs", "iv", "rm", "xx"}

    def handle_button(self, action: str, arg: str, query: dict) -> None:
        uid = (query.get("from") or {}).get("id")
        msg = query.get("message") or {}
        chat, mid = (msg.get("chat") or {}).get("id"), msg.get("message_id")
        if not self.is_admin(uid) or chat is None:
            self.api.answer_callback_query(query["id"], "Sizda ruxsat yoʻq")
            return
        toast = "Xatolik chiqdi, yana bir marta bosing"
        try:
            toast = self._press(action, arg, uid, chat, mid) or None
        except TelegramError as exc:
            if "not modified" in exc.description:
                toast = None
            else:
                log.exception("button %s failed", action)
        finally:
            # An unanswered press spins on the founder's phone for a minute.
            self.api.answer_callback_query(query["id"], toast)

    def _press(self, action: str, arg: str, uid: int, chat: int, mid: int) -> str:
        if action == "pl":
            only_waiting, page = arg[:1] == "w", int(arg[1:] or 0)
            self.show_list(chat, page, only_waiting, edit=mid)
        elif action == "xx":
            self.store.set_runtime(f"expect:{uid}", "")
            self.drop(chat, mid)
            return "Bekor qilindi"
        elif action == "tr":
            self.ask_for(uid, chat, "try", "Savolni yozing. Javobni faqat siz koʻrasiz.")
        elif action == "ps":
            self.rt.set_paused(True, by=str(uid))
            self.show_status(chat, edit=mid)
            return "Toʻxtatildi"
        elif action == "rs":
            self.rt.set_paused(False, by=str(uid))
            self.show_status(chat, edit=mid)
            return "Yoqildi"
        elif action == "iv":
            self.invite(chat)
        elif action == "rm":
            self.store.set_runtime(f"approver:{arg}", "")
            log.warning("approver %s removed by %s", arg, uid)
            self.show_status(chat, edit=mid)
            return "Olib tashlandi"
        elif action == "qa":
            self.ask_for(uid, chat, "answer", "Javobingizni yozing. Uni izohga oʻzgartirmasdan "
                         "yuboraman.", arg)
        elif action == "qx":
            for card_id, _ in self.store.runtime_items("esc:"):
                if arg in ("all", card_id):
                    self.store.set_runtime(f"esc:{card_id}", "")
            self.drop(chat, mid)
            return "Yopildi"
        else:
            return self._press_post(action, arg, uid, chat, mid)
        return ""

    def _press_post(self, action: str, arg: str, uid: int, chat: int, mid: int) -> str:
        key, _, stamp = arg.partition("|")
        content = self.store.get_content(key)
        if content is None:
            return "Topilmadi — eskirgan tugma"
        if action == "vw":
            return "" if self.show_post(chat, content) else "Postni yubora olmadim"
        if action in ("pv", "nx"):
            other = self.neighbour(key, 1 if action == "nx" else -1)
            if other is None:
                return "Rejada boshqa post yoʻq"
            if self.show_post(chat, other):
                self.drop(chat, mid)
            return ""
        if action == "re":
            if content.state not in (State.SCHEDULED, State.APPROVED, State.REJECTED, State.EXPIRED):
                return "Bu post allaqachon ochiq"
            slot = self.slot_of(content)
            fresh = content.reopened()
            if slot.at <= now_tashkent():
                # Its hour has passed. Put it a day ahead rather than let it look
                # scheduled for a moment that can no longer come.
                ahead = now_tashkent() + timedelta(days=1)
                fresh.publish_at = ahead.replace(hour=slot.at.hour, minute=slot.at.minute,
                                                 second=0, microsecond=0)
            self.store.save_content(fresh)
            log.info("%s reopened by %s", key, uid)
            if self.show_post(chat, fresh):
                self.drop(chat, mid)
            return "Endi oʻzgartirsa boʻladi"

        if action == "nw":
            plan = load_planned().get(key)
            if content.state is State.PUBLISHED or self.slot_of(content).at <= now_tashkent():
                return "Bu post allaqachon chiqqan"
            if plan is None or self.store.get_runtime(f"plan:{key}") == plan.digest:
                return "Yangi matn allaqachon olingan"
            fresh = content.reopened()
            fresh.set_text(plan.text)
            fresh.seed_comment = plan.seed_comment
            self.store.save_content(fresh)
            self.store.set_runtime(f"plan:{key}", plan.digest)
            log.info("%s took the newer text, asked by %s", key, uid)
            if self.show_post(chat, fresh):
                self.drop(chat, mid)
            return "Yangi matn. Endi tasdiqlang"

        if content.state is not State.PENDING_APPROVAL:
            return f"Avval tasdiqni qaytarib oling ({WORDS[content.state]})"
        if action == "ed":
            self.ask_for(uid, chat, "edit", "✏️ Postning yangi matnini <b>toʻliq</b> yozing. "
                         "Rasm va vaqt oʻzgarmaydi. Eskisidan nusxa olishingiz mumkin.", key)
        elif action == "mv":
            text, markup = self.move_screen(content)
            self.say(chat, text, reply_markup=markup)
        elif action == "mt":
            problem = self.move(content, stamp)
            if problem:
                return problem
            self.drop(chat, mid)
            self.show_post(chat, content)
            return f"Yangi vaqt: {when(self.slot_of(content).at)}"
        return ""

    def drop(self, chat: int, mid: int) -> None:
        """Remove a screen that has been answered, so the chat stays readable."""
        try:
            self.api.delete_message(chat, mid)
        except TelegramError as exc:
            log.debug("could not delete %s: %s", mid, exc)
