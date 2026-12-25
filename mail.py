"""
mail.py — работа с почтой (IMAP/SMTP).

  • fetch_incoming()        — забирает письма владельца и доверенных адресов, отбрасывает забаненных;
  • delete_messages()       — удаляет письма по UID (после успешной отправки ответа);
  • send_reply()            — ответ внешнему пользователю по SMTP;
  • append_reply_to_inbox() — ответ владельцу кладётся прямо в его INBOX.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import smtplib
from contextlib import contextmanager
from datetime import datetime
from email.header import decode_header
from email.message import Message
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid, parseaddr
from typing import Any, Iterator

from settings import IMAP_PORT, IMAP_SERVER, MAIL_PASS, MAIL_USER, SMTP_PORT, SMTP_SERVER

logger = logging.getLogger("mail")

OWNER = MAIL_USER.lower()
TUNNEL_HEADER = "X-Email-Tunnel-Type"

_ignored_uids: set[int] = set()


def _decode(value: Any) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(str(value)):
        parts.append(chunk.decode(charset or "utf-8", errors="ignore") if isinstance(chunk, bytes) else chunk)
    return "".join(parts)


def _strip_html(html_text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html_text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _parse_body(msg: Message) -> tuple[str, list[dict[str, Any]]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    images: list[dict[str, Any]] = []

    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        disposition = str(part.get("Content-Disposition", ""))
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue

        if ctype in ("text/plain", "text/html") and "attachment" not in disposition:
            decoded = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
            (plain_parts if ctype == "text/plain" else html_parts).append(decoded)
        elif ctype.startswith("image/"):
            images.append({
                "filename": _decode(part.get_filename() or "image.jpg"),
                "mime_type": ctype,
                "data": payload,
            })

    body = "\n".join(plain_parts).strip() or _strip_html("\n".join(html_parts))
    return body, images


def _is_auto(msg: Message) -> bool:
    if msg.get(TUNNEL_HEADER) or msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    auto = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    if (msg.get("Precedence") or "").strip().lower() in {"bulk", "junk", "list", "auto_reply"}:
        return True
    if msg.get_content_type() == "multipart/report":
        return True
    local = parseaddr(_decode(msg.get("From")))[1].lower().split("@")[0]
    return local in {"mailer-daemon", "postmaster"}


@contextmanager
def _imap(mailbox: str = "INBOX") -> Iterator[imaplib.IMAP4_SSL]:
    conn = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT, timeout=30)
    try:
        conn.login(MAIL_USER, MAIL_PASS)
        conn.select(mailbox)
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def _fetch_msg(conn: imaplib.IMAP4_SSL, uid: int, headers_only: bool) -> Message | None:
    section = "BODY.PEEK[HEADER]" if headers_only else "BODY.PEEK[]"
    status, data = conn.uid("FETCH", str(uid), f"({section})")
    if status != "OK" or not data or not isinstance(data[0], tuple):
        return None
    raw = data[0][1]
    return email.message_from_bytes(raw) if isinstance(raw, bytes) else None


def fetch_incoming(allowed: set[str], banned: set[str]) -> dict[str, Any]:
    """Возвращает {'letters': [...], 'dropped': [(uid, sender)], 'unknown': [(uid, sender, subject)]}."""
    allowed_set = {a.lower() for a in allowed}
    banned_set = {b.lower() for b in banned}
    letters: list[dict[str, Any]] = []
    dropped: list[tuple[int, str]] = []
    unknown: list[tuple[int, str, str]] = []

    with _imap() as conn:
        status, data = conn.uid("SEARCH", None, "ALL")
        if status != "OK" or not data or not data[0]:
            return {"letters": letters, "dropped": dropped, "unknown": unknown}

        for raw_uid in data[0].split():
            uid = int(raw_uid)
            if uid in _ignored_uids:
                continue

            header = _fetch_msg(conn, uid, headers_only=True)
            if header is None:
                continue
            if _is_auto(header):
                _ignored_uids.add(uid)
                continue

            sender = parseaddr(_decode(header.get("From")))[1].lower()
            if not sender:
                continue

            subject = _decode(header.get("Subject"))
            if sender != OWNER and sender in banned_set:
                dropped.append((uid, sender))
                continue
            if sender != OWNER and sender not in allowed_set:
                unknown.append((uid, sender, subject[:100]))
                continue

            msg = _fetch_msg(conn, uid, headers_only=False)
            if msg is None:
                continue
            text, images = _parse_body(msg)
            letters.append({
                "uid": uid,
                "sender": sender,
                "subject": _decode(msg.get("Subject")),
                "message_id": msg.get("Message-ID"),
                "text": text,
                "images": images,
            })

    return {"letters": letters, "dropped": dropped, "unknown": unknown}


def delete_messages(uids: list[int]) -> None:
    if not uids:
        return
    with _imap() as conn:
        conn.uid("STORE", ",".join(str(u) for u in uids), "+FLAGS", r"(\Deleted)")
        conn.expunge()


def send_reply(to_addr: str, subject: str, body_text: str, in_reply_to: str | None = None) -> None:
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}" if subject else "Ответ от нейросети"

    msg = MIMEText(body_text, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = MAIL_USER
    msg["To"] = to_addr
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=MAIL_USER.split("@")[-1])
    msg["Auto-Submitted"] = "auto-replied"
    msg[TUNNEL_HEADER] = "reply"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
        server.login(MAIL_USER, MAIL_PASS)
        server.send_message(msg)


def append_reply_to_inbox(subject: str, body_text: str, mailbox: str = "INBOX") -> None:
    msg = MIMEText(body_text, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = MAIL_USER
    msg["To"] = MAIL_USER
    msg["Date"] = formatdate(localtime=True)
    msg[TUNNEL_HEADER] = "reply"

    with _imap(mailbox) as conn:
        conn.append(mailbox, None, imaplib.Time2Internaldate(datetime.now().timetuple()), msg.as_bytes())
