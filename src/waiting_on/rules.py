from __future__ import annotations

import os
import re
from collections.abc import Iterable
from email.utils import getaddresses

from .models import Message, ThreadJudgment, clean_text, email_address


def _personal_action_re(owner_name: str) -> re.Pattern[str]:
    """Build the personal-ask heuristic. A direct greeting to the mailbox owner
    ("hi <name>") overrides the marketing/newsletter skip. The owner name is
    configurable so the heuristic is not tied to any one deployment; when it is
    empty (the generic default) the name-based greetings are simply omitted and
    only the addressee-neutral phrases remain."""
    parts = ["following up", "recent discussion", "previous email",
             "can you", "could you", "would you"]
    if owner_name:
        name = re.escape(owner_name)
        parts = [rf"hi {name}", rf"hey {name}", rf"{name},", *parts]
    return re.compile("(" + "|".join(parts) + ")", re.IGNORECASE)


# Owner name comes from config (WAITING_ON_OWNER_NAME); default is generic.
_PERSONAL_ACTION_RE = _personal_action_re(os.environ.get("WAITING_ON_OWNER_NAME", "").strip())


NO_REPLY_RE = re.compile(
    r"(^|[._+\-])(noreply|no[._-]?reply|do[._-]?not[._-]?reply|donotreply|mailer-daemon|postmaster)([._+\-@]|$)",
    re.IGNORECASE,
)
AUTO_REPLY_SUBJECT_RE = re.compile(
    r"(automatic reply|auto.?reply|out of office|away from the office|vacation responder|\booo\b)",
    re.IGNORECASE,
)
BULK_LABELS = {
    "CATEGORY_PROMOTIONS",
    "CATEGORY_SOCIAL",
    "SPAM",
    "TRASH",
}
MARKETING_LOCAL_RE = re.compile(
    r"^(newsletter|news|updates?|digest|marketing|events?|webinars?|support|notifications?)$",
    re.IGNORECASE,
)
TRANSACTIONAL_SUBJECT_RE = re.compile(
    r"(transaction notification|receipt|invoice|payment|authorized|authorization|order confirmation|"
    r"security alert|login code|verification code)",
    re.IGNORECASE,
)
MARKETING_TEXT_RE = re.compile(
    r"(unsubscribe|view in browser|manage preferences|privacy policy|did you know|research shows)",
    re.IGNORECASE,
)
ASK_RE = re.compile(
    r"(\?|please|could you|can you|would you|do you|are you|will you|let me know|"
    r"lmk|thoughts|confirm|review|approve|available|send me|share|need|following up|"
    r"checking in|circle back|next step)",
    re.IGNORECASE,
)
CLOSER_RE = re.compile(
    r"\b(all set|resolved|handled|done|completed|no action needed|nothing needed|sounds good|"
    r"thank you|thanks for the confirmation|glad to hear)\b",
    re.IGNORECASE,
)
RE_PREFIX_RE = re.compile(r"^\s*(re|fw|fwd):\s*", re.IGNORECASE)


def judge_thread(messages: Iterable[Message], identities: set[str]) -> ThreadJudgment:
    ordered = sorted(messages, key=lambda item: (item.date, item.id))
    if not ordered:
        raise ValueError("judge_thread requires at least one message")

    account = ordered[0].account
    gmail_thread_id = ordered[0].thread_id
    thread_key = ordered[0].thread_key
    subject = _subject(ordered)
    meaningful = [message for message in ordered if not is_ignored_message(message)]

    if not meaningful:
        latest = ordered[-1]
        return ThreadJudgment(
            thread_key=thread_key,
            account=account,
            gmail_thread_id=gmail_thread_id,
            subject=subject,
            state="ignored",
            ball="none",
            priority="P3",
            last_message_at=latest.date,
            last_message_direction=direction(latest, identities),
            counterpart=counterpart(latest, identities),
            evidence=evidence_for(latest),
            reason_codes=("ignored_all_messages",),
            confidence=0.95,
        )

    latest = meaningful[-1]
    latest_direction = direction(latest, identities)
    latest_text = evidence_for(latest, limit=700)
    reason_codes: list[str] = []

    if CLOSER_RE.search(latest_text):
        return _judgment(
            latest,
            subject,
            state="resolved",
            ball="none",
            priority="P3",
            direction_value=latest_direction,
            reason_codes=("latest_message_closes_loop",),
            confidence=0.82,
            identities=identities,
        )

    asks = bool(ASK_RE.search(latest_text))
    if latest_direction == "inbound" and asks:
        reason_codes.append("latest_inbound_asks_for_response")
        return _judgment(
            latest,
            subject,
            state="waiting_on_me",
            ball="me",
            priority="P2",
            direction_value=latest_direction,
            reason_codes=tuple(reason_codes),
            confidence=0.78,
            identities=identities,
        )

    if latest_direction == "outbound" and asks:
        reason_codes.append("latest_outbound_asks_for_response")
        return _judgment(
            latest,
            subject,
            state="waiting_on_them",
            ball="them",
            priority="P2",
            direction_value=latest_direction,
            reason_codes=tuple(reason_codes),
            confidence=0.75,
            identities=identities,
        )

    return _judgment(
        latest,
        subject,
        state="no_action",
        ball="none",
        priority="P3",
        direction_value=latest_direction,
        reason_codes=("no_obligation_detected",),
        confidence=0.65,
        identities=identities,
    )


def is_ignored_message(message: Message) -> bool:
    labels = {label.upper() for label in message.labels}
    if labels & BULK_LABELS:
        return True
    sender = message.from_email
    if sender and NO_REPLY_RE.search(sender):
        return True
    if sender:
        local = sender.split("@", 1)[0]
        if MARKETING_LOCAL_RE.search(local) and not _looks_personal_action(message):
            return True
    if TRANSACTIONAL_SUBJECT_RE.search(message.subject):
        return True
    if AUTO_REPLY_SUBJECT_RE.search(message.subject):
        return True
    text = evidence_for(message, limit=900)
    if MARKETING_TEXT_RE.search(text) and not _looks_personal_action(message):
        return True
    return False


def direction(message: Message, identities: set[str]) -> str:
    sender = message.from_email
    if sender and sender in {item.lower() for item in identities}:
        return "outbound"
    return "inbound"


def counterpart(message: Message, identities: set[str]) -> str:
    if direction(message, identities) == "inbound":
        return message.from_email or clean_text(message.from_raw, limit=200)
    addresses = [address.lower() for _, address in getaddresses([message.to_raw, message.cc_raw]) if address]
    for address in addresses:
        if address not in identities:
            return address
    return addresses[0] if addresses else ""


def evidence_for(message: Message, *, limit: int = 500) -> str:
    source = message.snippet or message.body_snippet or message.subject
    return clean_text(source, limit=limit)


def _looks_personal_action(message: Message) -> bool:
    text = " ".join([message.subject, message.snippet, message.body_snippet])
    return bool(_PERSONAL_ACTION_RE.search(text))


def _judgment(
    latest: Message,
    subject: str,
    *,
    state: str,
    ball: str,
    priority: str,
    direction_value: str,
    reason_codes: tuple[str, ...],
    confidence: float,
    identities: set[str],
) -> ThreadJudgment:
    return ThreadJudgment(
        thread_key=latest.thread_key,
        account=latest.account,
        gmail_thread_id=latest.thread_id,
        subject=subject,
        state=state,
        ball=ball,
        priority=priority,
        last_message_at=latest.date,
        last_message_direction=direction_value,
        counterpart=counterpart(latest, identities),
        evidence=evidence_for(latest),
        reason_codes=reason_codes,
        confidence=confidence,
    )


def _subject(messages: list[Message]) -> str:
    for message in reversed(messages):
        if message.subject:
            return RE_PREFIX_RE.sub("", message.subject).strip() or message.subject
    return "(no subject)"
