from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso_now() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    try:
        if text.endswith("Z"):
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def isoformat(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def clean_text(value: Any, *, limit: int = 500, one_line: bool = True) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = " ".join(text.split()) if one_line else text.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "..."


def email_address(value: str | None) -> str:
    _, address = parseaddr(value or "")
    address = address.strip().lower()
    return address if "@" in address else ""


@dataclass(frozen=True)
class AttachmentMetadata:
    attachment_id: str
    filename: str = ""
    mime_type: str = "application/octet-stream"
    size: int = 0

    @property
    def is_image(self) -> bool:
        return self.mime_type.lower().startswith("image/")

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "AttachmentMetadata":
        return cls(
            attachment_id=str(payload.get("attachmentId") or payload.get("attachment_id") or "").strip(),
            filename=clean_text(payload.get("filename"), limit=240),
            mime_type=clean_text(payload.get("mimeType") or payload.get("mime_type") or "application/octet-stream", limit=120),
            size=_int(payload.get("size"), 0),
        )


@dataclass(frozen=True)
class Message:
    account: str
    id: str
    thread_id: str
    subject: str = ""
    from_raw: str = ""
    to_raw: str = ""
    cc_raw: str = ""
    date: datetime | None = None
    labels: tuple[str, ...] = ()
    snippet: str = ""
    body_snippet: str = ""
    attachments: tuple[AttachmentMetadata, ...] = ()

    @property
    def thread_key(self) -> str:
        return f"{self.account}:{self.thread_id}"

    @property
    def from_email(self) -> str:
        return email_address(self.from_raw)

    @classmethod
    def from_gmail_payload(cls, account: str, payload: dict[str, Any], *, store_body_snippet: bool = True) -> "Message":
        attachments = tuple(
            AttachmentMetadata.from_payload(item)
            for item in payload.get("attachments", [])
            if isinstance(item, dict)
        )
        body = clean_text(payload.get("body"), limit=500) if store_body_snippet else ""
        return cls(
            account=account,
            id=str(payload.get("id") or payload.get("message_id") or "").strip(),
            thread_id=str(payload.get("threadId") or payload.get("thread_id") or "").strip(),
            subject=clean_text(payload.get("subject"), limit=300),
            from_raw=clean_text(payload.get("from"), limit=300),
            to_raw=clean_text(payload.get("to"), limit=500),
            cc_raw=clean_text(payload.get("cc"), limit=500),
            date=parse_date(str(payload.get("date") or "")) or utc_now(),
            labels=tuple(str(item) for item in payload.get("labels", []) if str(item)),
            snippet=clean_text(payload.get("snippet"), limit=500),
            body_snippet=body,
            attachments=attachments,
        )


@dataclass(frozen=True)
class ThreadJudgment:
    thread_key: str
    account: str
    gmail_thread_id: str
    subject: str
    state: str
    ball: str
    priority: str
    last_message_at: datetime | None
    last_message_direction: str
    counterpart: str
    evidence: str
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    confidence: float = 0.0


def _int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback
