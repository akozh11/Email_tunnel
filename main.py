"""
main.py — почтовый цикл Email Tunnel.
Совместим с mail.fetch_incoming(), mail.delete_messages(), mail.send_reply(), mail.append_reply_to_inbox().
Логирует всё в data/app.log (без вывода в терминал).
"""

from __future__ import annotations

import logging
import secrets
import time
from logging.handlers import RotatingFileHandler
from typing import Any

import gemini
import mail
import settings
import storage

POLL_INTERVAL_SECONDS = int(getattr(settings, "POLL_INTERVAL_SEC", getattr(settings, "POLL_INTERVAL_SECONDS", 10)))
REJECT_TEXT = "Ваш запрос отклонён и вы заблокированы."


def _setup_logging() -> logging.Logger:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = RotatingFileHandler(
        storage.LOG_FILE,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(funcName)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root.addHandler(handler)
    return logging.getLogger("main")


logger = _setup_logging()


def _process_pending_rejects() -> None:
    for item in storage.pop_pending_rejects():
        addr = item.get("email", "")
        subj = item.get("subject", "")
        if not addr:
            continue
        try:
            mail.send_reply(addr, subj, REJECT_TEXT)
            logger.info("reject_sent email=%s subject=%r", addr, subj)
        except Exception:  # noqa: BLE001
            logger.exception("reject_send_failed email=%s", addr)


def _process_letter(letter: dict[str, Any]) -> None:
    sender = str(letter["sender"]).lower().strip()
    subject = str(letter.get("subject", ""))
    text = str(letter.get("text", ""))
    images = letter.get("images", [])
    msg_id = letter.get("message_id")

    started = time.monotonic()
    try:
        answer = gemini.ask(text or subject, images)
        latency_ms = int((time.monotonic() - started) * 1000)

        if sender == getattr(mail, "OWNER", ""):
            mail.append_reply_to_inbox("Ответ от нейросети", answer)
        else:
            mail.send_reply(sender, subject, answer, in_reply_to=msg_id)

        storage.log_request(sender, subject, text, answer, status="ok", latency_ms=latency_ms)
        storage.record_stat(sender, "ok", images=len(images), latency_ms=latency_ms)
        logger.info(
            "letter_ok sender=%s latency_ms=%d images=%d text_len=%d ans_len=%d",
            sender, latency_ms, len(images), len(text), len(answer),
        )
    except Exception as e:  # noqa: BLE001
        latency_ms = int((time.monotonic() - started) * 1000)
        storage.log_request(sender, subject, text, str(e), status="error", latency_ms=latency_ms)
        storage.record_stat(sender, "error", images=len(images), latency_ms=latency_ms)
        logger.exception("letter_error sender=%s latency_ms=%d subject=%r", sender, latency_ms, subject)


def run_once() -> None:
    _process_pending_rejects()

    result = mail.fetch_incoming(
        allowed=storage.get_allowed_senders_set(),
        banned=storage.get_banned_set(),
    )

    to_delete: list[int] = []

    for uid, sender in result.get("dropped", []):
        logger.info("letter_dropped_banned sender=%s uid=%s", sender, uid)
        to_delete.append(uid)

    for uid, sender, subject in result.get("unknown", []):
        if not storage.was_notified_unknown(sender):
            token = secrets.token_hex(6)
            storage.enqueue_pending_add(token, sender, subject)
            storage.mark_notified_unknown(sender)
            logger.info("unknown_sender_queued sender=%s token=%s subject=%r", sender, token, subject)
        to_delete.append(uid)

    letters = result.get("letters", [])
    if letters:
        logger.info("fetch_incoming count=%d", len(letters))

    for letter in letters:
        _process_letter(letter)
        to_delete.append(letter["uid"])

    if to_delete:
        try:
            mail.delete_messages(to_delete)
        except Exception:  # noqa: BLE001
            logger.exception("letter_delete_failed uids=%r", to_delete)


def main() -> None:
    logger.info("main_started poll_interval_sec=%d", POLL_INTERVAL_SECONDS)
    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            logger.info("main_stopped_by_keyboard")
            raise
        except Exception:  # noqa: BLE001
            logger.exception("main_loop_error")
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass