"""The last check on a reply before it is public, made without a model.

The prompt asks for all of this already. A prompt is a request; replies go out
unread to several thousand people, so the few things that must never happen are
also checked here, in code:

* our own course price is never named, only who to ask;
* no link or @handle that is not ours or the page the answer came from. A member
  can type "@someone_sotuv" and hope the bot repeats it, and people pay money to
  whoever a channel's own bot points at;
* no internal words from the prompt leak into the answer.
"""

from __future__ import annotations

import re
from dataclasses import replace

from app.agents.replier import Draft
from app.text.script import Script

SALES = "@Alikhanova_sotuv2"

#: Lower-case, without the @. Everyone else's handle is a stranger's.
OUR_HANDLES = {"alikhanova_sotuv2", "aicreatorsuz", "kontentdiagnozi_bot", "shahlo.alikhanova"}

#: Hosts a reply may link to. Vendors' own sites, and ours.
KNOWN_HOSTS = (
    "t.me/aicreatorsuz", "t.me/kontentdiagnozi_bot", "diagnose.aicreator.academy",
    "claude.ai", "claude.com", "anthropic.com", "chatgpt.com", "openai.com",
    "gemini.google.com", "one.google.com", "google.com", "capcut.com", "canva.com",
    "higgsfield.ai", "klingai.com", "kling.ai", "instagram.com", "telegram.org",
)

#: A price question that names one of these is about the tool, not about us.
TOOLS = re.compile(
    r"claude|chat\s*gpt|gpt|gemini|google|kling|seedance|higgs|midjourney|canva|capcut|"
    r"nano|banana|veo|sora|heygen|runway|flux|grok|perplexity|eleven|obuna|"
    r"клод|чат\s*гпт|кап\s*кут|канва|обуна|reklama|target|таргет|smm xizmat|mijoz", re.I)

#: Words that make it ours whatever else is in the message.
US = re.compile(r"\bkurs|\bкурс|o['ʻ’‘]?qish|oʻqish|ўқиш|qatnash|қатнаш|sizlarda|сизларда|"
                r"sizlarning|content studio|oʻrnatib|o['’‘]rnatib|ўрнатиб", re.I)

PRICE = re.compile(r"narx|нарх|qancha|қанча|necha pul|неча пул|toʻlov|tolov|to['’‘]lov|тўлов|"
                   r"boʻlib to|bepulmi|сколько|цена|стоит|price", re.I)

#: Someone telling us what THEIR customers ask. Our own posts invite exactly that,
#: and answering it with our sales contact would be absurd.
QUOTING = re.compile(r"\bdeb\b|soʻrash|so.rash|soʻray|so.ray|[«“\"]|деб|сўраш|mijozlarim|мижозларим", re.I)

AMOUNT = re.compile(r"\d[\d\s.,]*\s*(?:\$|usd|dollar|so['ʻʼ’‘]?m|сўм|сум|mln|million|ming|минг|euro|€)"
                    r"|[$€]\s*\d", re.I)

URL = re.compile(r"(?:https?://|www\.)\S+|\bt\.me/\S+", re.I)
HANDLE = re.compile(r"(?<![\w.])@([A-Za-z][\w.]{3,})")
INTERNAL = re.compile(r"\b(?:ESCALATE|SKIP|studio\.\w+|models\.\w+|craft\.\w+|member_message)\b")

#: A knowledge key the model wrote into the sentence instead of into grounded_on.
#: The answer around it is fine, so the label is removed rather than the answer.
KEY = re.compile(r"\s*[(\[]?\s*\b(?:studio|models|craft|our_posts|research)\.[\w.-]*\w"
                 r"(?:\s*,\s*(?:studio|models|craft|our_posts|research)\.[\w.-]*\w)*\s*[)\]]?")

ASK_SALES = {
    Script.LATIN: f"Narxi va toʻlov shartlarini jamoamiz aytadi: {SALES}",
    Script.CYRILLIC: f"Нархи ва тўлов шартларини жамоамиз айтади: {SALES}",
}


def is_own_price(text: str | None) -> bool:
    """Is this asking what WE charge?

    A bare "narxi qancha?" under our own post means us. Naming a tool makes it a
    question about the tool, unless the course is mentioned too. So does passing on
    what one's own customers ask.
    """
    low = text or ""
    if not PRICE.search(low):
        return False
    return bool(US.search(low)) or not (TOOLS.search(low) or QUOTING.search(low))


def _bare(url: str) -> str:
    return re.sub(r"^(?:https?://)?(?:www\.)?", "", url, flags=re.I).rstrip(".,;:!?)»”\"'").lower()


def _known(url: str, source_url: str) -> bool:
    bare = _bare(url)
    if source_url and bare == _bare(source_url):
        return True
    for allowed in KNOWN_HOSTS:
        if "/" in allowed:
            if bare == allowed or bare.startswith((allowed + "/", allowed + "?")):
                return True
        else:
            host = bare.split("/")[0]
            if host == allowed or host.endswith("." + allowed):
                return True
    return False


def problems(text: str, *, source_url: str = "") -> list[str]:
    found = [f"notanish havola: {u}" for u in URL.findall(text) if not _known(u, source_url)]
    without_urls = URL.sub(" ", text)
    found += [f"notanish akkaunt: @{h}" for h in HANDLE.findall(without_urls)
              if h.rstrip(".").lower() not in OUR_HANDLES]
    if INTERNAL.search(text):
        found.append("ichki soʻz javobga tushib qolgan")
    return found


def check(ctx, draft: Draft, *, source_url: str = "") -> Draft:
    """The draft, or what must be said or asked instead of it."""
    if draft.is_reply and KEY.search(draft.draft):
        draft = replace(draft, draft=KEY.sub("", draft.draft).strip())
    if is_own_price(ctx.target.text):
        ok = (draft.is_reply and SALES.lower() in draft.draft.lower()
              and not AMOUNT.search(draft.draft) and not problems(draft.draft))
        if ok:
            return draft
        script = Script.CYRILLIC if ctx.script is Script.CYRILLIC else Script.LATIN
        return replace(draft, action="reply", draft=ASK_SALES[script],
                       grounded_on=["studio.narx"], needs_from_founders="",
                       reasoning="own price: always sales")

    if not draft.is_reply:
        return draft
    bad = problems(draft.draft, source_url=source_url)
    if not bad:
        return draft
    return replace(draft, action="escalate", draft="",
                   needs_from_founders=f"{ctx.target.text}\n\n(Javobni toʻxtatdim: {'; '.join(bad)})",
                   reasoning="guard: " + "; ".join(bad))
