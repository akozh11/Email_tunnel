"""
security.py — уведомления владельцу в Telegram о новых отправителях.
"""

from __future__ import annotations

import html
import logging
import secrets
import time

import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import storage
from settings import OWNER_ID, TG_BOT_TOKEN

logger = logging.getLogger("security")

_bot: telebot.TeleBot | None = None


def _get_bot() -> telebot.TeleBot:
    global _bot
    if _bot is None:
        _bot = telebot.TeleBot(TG_BOT_TOKEN, parse_mode="HTML", threaded=False)
    return _bot


def notify_owner(text: str, kb: InlineKeyboardMarkup | None = None) -> bool:
    for attempt in (1, 2, 3):
        try:
            _get_bot().send_message(OWNER_ID, text, reply_markup=kb)
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("Не удалось отправить уведомление владельцу (попытка %d): %s", attempt, e)
            time.sleep(2)
    return False


def propose_add_sender(sender: str, subject: str = "") -> None:
    """Предлагает владельцу добавить нового отправителя."""
    token = secrets.token_hex(6)
    storage.set_pending_add(token, sender)
    subj = html.escape(subject[:80]) if subject else "—"
    text = (
        f"✉️ <b>Новый отправитель</b>\n"
        f"👤 {html.escape(sender)}\n"
        f"📝 Тема: {subj}\n\n"
        f"Добавить в доверенные?"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="✅ Добавить", callback_data=f"quickadd:{token}"),
         InlineKeyboardButton(text="🚫 Игнорировать", callback_data="noop")]
    ])
    notify_owner(text, kb)