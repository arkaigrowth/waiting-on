from __future__ import annotations

from email.utils import parseaddr


def subject_for_reply(subject: str) -> str:
    text = subject.strip() or "(no subject)"
    return text if text.lower().startswith("re:") else f"Re: {text}"


def draft_body(*, counterpart: str, evidence: str, tone: str = "concise") -> str:
    name, address = parseaddr(counterpart)
    greeting_name = name.strip() or address.split("@")[0] if address else ""
    greeting = f"Hi {greeting_name}," if greeting_name else "Hi,"
    if tone == "warm":
        return (
            f"{greeting}\n\n"
            "Thanks for the note. I saw this and wanted to acknowledge it. "
            "I will take a closer look and get back to you shortly.\n\n"
            "Best,\n"
        )
    return (
        f"{greeting}\n\n"
        "Thanks, I saw this. I will take a look and get back to you.\n\n"
        "Best,\n"
    )


def preview(text: str, *, limit: int = 500) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)].rstrip() + "..."
