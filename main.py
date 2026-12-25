"""
main.py — почтовый цикл Email Tunnel.
Не зависит от Telegram: о новых отправителях сообщает через storage.py.
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

import gemini
import mail
import settings
import storage

POLL_INTERVAL_SECONDS = int(getattr(settings, "POLL_INTERVAL_SECONDS", 10))
MAX_ATTEMPTS = 3
OWNER = settings.MAIL_USER.lower()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("main")

_attempts: dict[int, int] = {}

NOTICE_ERROR = "Не удалось получить ответ нейросети. Попробуйте отправить запрос позже."
NOTICE_BLOCKED = "Запрос отклонён фильтрами безопасности модели."


def _deliver(letter: dict[str, Any], body: str) -> None:
    if letter["sender"] == OWNER:
        mail.append_reply_to_inbox("Ответ от нейросети", body)
    else:
        mail.send_reply(letter["sender"], letter["subject"], body, in_reply_to=letter["message_id"])


def _try_notice(letter: dict[str, Any], body: str) -> None:
    try:
        _deliver(letter, body)
    except Exception as e:  # noqa: BLE001
        logger.warning("Не удалось отправить уведомление %s: %s", letter["sender"], e)


def _can_retry(uid: int) -> bool:
    _attempts[uid] = _attempts.get(uid, 0) + 1
    return _attempts[uid] < MAX_ATTEMPTS


def process_letter(letter: dict[str, Any]) -> bool:
    uid: int = letter["uid"]
    sender: str = letter["sender"]
    subject: str = letter["subject"]
    text: str = letter["text"]
    images: list[dict[str, Any]] = letter["images"]
    summary = f"{text} [+ {len(images)} фото]" if images else text

    if not text.strip() and not images:
        _attempts.pop(uid, None)
        return True

    started = time.monotonic()
    try:
        answer = gemini.ask_gemini(text, images)
    except gemini.GeminiBlocked:
        _try_notice(letter, NOTICE_BLOCKED)
        storage.log_request(sender, subject, summary, "[Отклонено фильтрами модели]", status="blocked")
        storage.record_stat(sender, "blocked", images=len(images))
        _attempts.pop(uid, None)
        return True
    except gemini.GeminiError as e:
        logger.error("Ошибка Gemini для %s: %s", sender, e)
        if _can_retry(uid):
            return False
        _try_notice(letter, NOTICE_ERROR)
        storage.log_request(sender, subject, summary, f"[Ошибка ИИ] {e}", status="error")
        storage.record_stat(sender, "error", images=len(images))
        _attempts.pop(uid, None)
        return True

    latency_ms = int((time.monotonic() - started) * 1000)

    try:
        _deliver(letter, answer)
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось доставить ответ %s: %s", sender, e)
        if _can_retry(uid):
            return False
        storage.log_request(sender, subject, summary, f"[Ответ не доставлен] {e}", status="error")
        storage.record_stat(sender, "error", images=len(images))
        _attempts.pop(uid, None)
        return True

    storage.log_request(sender, subject, summary, answer, latency_ms=latency_ms)
    storage.record_stat(sender, "ok", images=len(images), latency_ms=latency_ms)
    logger.info("Ответ отправлен: %s (%d мс)", sender, latency_ms)
    _attempts.pop(uid, None)
    return True


def run_once() -> None:
    result = mail.fetch_incoming(
        allowed=set(storage.get_allowed_senders_list()),
        banned=set(),
    )

    to_delete: list[int] = []
    for _, sender, subject in result.get("unknown", []):
        if not storage.was_notified_unknown(sender):
            storage.mark_notified_unknown(sender)
            token = secrets.token_hex(6)
            storage.enqueue_pending_add(token, sender, subject)

    for letter in result["letters"]:
        try:
            if process_letter(letter):
                to_delete.append(letter["uid"])
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка при обработке письма uid=%s", letter.get("uid"))

    mail.delete_messages(to_delete)


def run_forever() -> None:
    logger.info("Email-tunnel запущен. Опрос каждые %d сек.", POLL_INTERVAL_SECONDS)
    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка в цикле обработки")
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        run_forever()
    except KeyboardInterrupt:
        logger.info("Остановлено.")