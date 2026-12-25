"""
bot.py — Telegram-панель владельца Email Tunnel (Simple Unified Edition).

Что внутри:
  • Доступ только по OWNER_ID — никакого PIN-кода и лишних блокировок.
  • Единая дизайн-система _ui(): Шапка → Разделитель → Контент → Постоянный Dock.
  • Постоянный нижний Dock: [ 📊 Обзор ] [ 👥 Адреса ] [ ⚙️ Система ].
  • Поиск внутри вкладки «👥 Адреса».
  • Выровненные моноширинные графики (█ / ░ + правое выравнивание чисел {:>3}).
  • Папка data/ открыта в «📁 Файлы».
  • bot.py скрыт и защищён от изменений/удаления через бота.
  • Оптимизация RAM: deque(maxlen=300) для ID сообщений, deque(maxlen=200) для логов.
"""

from __future__ import annotations

import ast
import csv
import html
import io
import json
import logging
import shutil
import threading
import time
import zipfile
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)

import storage
from settings import OWNER_ID, TG_BOT_TOKEN

try:
    import gemini as gemini_mod
except Exception:  # noqa: BLE001
    gemini_mod = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("bot")

STARTED_AT = time.time()
BASE_DIR = Path(__file__).resolve().parent
BACKUP_DIR = BASE_DIR / ".backups"
BACKUP_DIR.mkdir(exist_ok=True)
NOTES_FILE = storage.DATA_DIR / "notes.json"

ALLOWED_EXTS = {".py", ".txt", ".md", ".json", ".yml", ".yaml", ".env", ".example"}
BLOCKED_PARTS = {".venv", ".git", "__pycache__", ".backups"}
PROTECTED_FILES = {"bot.py"}

PENDING_POLL_SEC = 3
CLEAR_CHAT_LOOKBACK = 100
MAX_TRACKED_MSGS = 300
MAX_LOGS = 200

SENDERS_PAGE_SIZE = 8
HISTORY_PAGE_SIZE = 5
TOP_PAGE_SIZE = 8
FILES_PAGE_SIZE = 8
BAN_PAGE_SIZE = 8
NOTES_PAGE_SIZE = 6
LOGS_PAGE_SIZE = 12
PREVIEW_LEN = 120
DETAIL_LEN = 1800
CODE_PREVIEW_LIMIT = 3400

LINE = "────────────────────────"

PERIODS = [("today", "Сегодня"), ("7", "7 дн"), ("30", "30 дн"), ("all", "Всё")]
PERIOD_DAYS: dict[str, int | None] = {"today": 1, "7": 7, "30": 30, "all": None}
STATUS_ICON = {"ok": "✅", "error": "⚠️", "blocked": "🚫"}

ST_EMAIL = "waiting_email"
ST_NOTE = "waiting_note"
ST_EDIT_NOTE = "waiting_edit_note"
ST_BULK_IMPORT = "waiting_bulk_import"
ST_WAIT_CODE = "waiting_code"
ST_WAIT_NEW_FILE = "waiting_new_file"
ST_WAIT_RESET = "waiting_reset"
ST_WAIT_SEARCH = "waiting_search"
ST_WAIT_AI_TEST = "waiting_ai_test"
ST_WAIT_OWNER_NOTE = "waiting_owner_note"

user_states: dict[int, dict[str, Any]] = {}
_last_bot_msg: dict[int, int] = {}
_chat_messages: dict[int, deque[int]] = {}
_event_logs: deque[str] = deque(maxlen=MAX_LOGS)

bot = telebot.TeleBot(TG_BOT_TOKEN, parse_mode="HTML", threaded=False)


# ──────────────────────────── Единая дизайн-система ────────────────────────────

def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _dock() -> list[InlineKeyboardButton]:
    """Постоянная нижняя панель — одинаковая на всех экранах."""
    return [
        _btn("📊 Обзор", "st:today"),
        _btn("👥 Адреса", "list:0"),
        _btn("⚙️ Система", "sys"),
    ]


def _ui(
    icon: str,
    title: str,
    subtitle: str = "",
    body: str = "",
    rows: list[list[InlineKeyboardButton]] | None = None,
    with_dock: bool = True,
    banner: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Единственный конструктор экранов — гарантирует одинаковый стиль везде."""
    head = f"{icon} <b>{title}</b>" + (f"  ·  <i>{subtitle}</i>" if subtitle else "")
    parts = [head, LINE]
    if banner:
        parts.append(banner)
    if body:
        parts.append(body)
    kb_rows = list(rows or [])
    if with_dock:
        kb_rows.append(_dock())
    return "\n".join(parts), InlineKeyboardMarkup(kb_rows)


def _bar_chart(series: list[tuple[str, int]], width: int = 10) -> str:
    """Строго выровненная моноширинная шкала (█ / ░ + правое выравнивание числа)."""
    peak = max((n for _, n in series), default=0)
    lines: list[str] = []
    for day_str, n in series:
        label = date.fromisoformat(day_str).strftime("%d.%m")
        filled = round(n / peak * width) if peak else 0
        if n and filled == 0:
            filled = 1
        bar = "█" * filled + "░" * (width - filled)
        lines.append(f"{label} │ {bar} │ {n:>3}")
    return "<pre>" + "\n".join(lines) + "</pre>"


def _hours_chart(hours: list[int], width: int = 10) -> str:
    """Строго выровненный график активности по 2-часовым интервалам."""
    buckets = [
        (h, (hours[h] if h < len(hours) else 0) + (hours[h + 1] if h + 1 < len(hours) else 0))
        for h in range(0, 24, 2)
    ]
    peak = max((v for _, v in buckets), default=0)
    lines: list[str] = []
    for h, val in buckets:
        filled = round(val / peak * width) if peak else 0
        if val and filled == 0:
            filled = 1
        bar = "█" * filled + "░" * (width - filled)
        lines.append(f"{h:02d}–{h + 2:02d} │ {bar} │ {val:>3}")
    return "<pre>" + "\n".join(lines) + "</pre>"


# ──────────────────────────── Лог событий и заметки ────────────────────────────

def _log_event(icon: str, text: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    _event_logs.appendleft(f"{ts} {icon} {text}")


def _load_notes() -> list[dict[str, str]]:
    if not NOTES_FILE.is_file():
        return []
    try:
        data = json.loads(NOTES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_notes(notes: list[dict[str, str]]) -> None:
    tmp = NOTES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(NOTES_FILE)


# ──────────────────────────── Сообщения и очистка чата ────────────────────────────

def _track_msg(chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    dq = _chat_messages.get(chat_id)
    if dq is None:
        dq = deque(maxlen=MAX_TRACKED_MSGS)
        _chat_messages[chat_id] = dq
    if message_id not in dq:
        dq.append(message_id)


def _delete_msg(chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except ApiTelegramException:
        pass
    dq = _chat_messages.get(chat_id)
    if dq and message_id in dq:
        try:
            dq.remove(message_id)
        except ValueError:
            pass


def _clear_chat(chat_id: int, upto_message_id: int) -> None:
    dq = _chat_messages.pop(chat_id, None)
    ids = set(dq) if dq else set()
    start_id = max(1, upto_message_id - CLEAR_CHAT_LOOKBACK)
    ids.update(range(start_id, upto_message_id + 1))

    for msg_id in sorted(ids, reverse=True):
        try:
            bot.delete_message(chat_id, msg_id)
        except ApiTelegramException:
            pass
    _last_bot_msg.pop(chat_id, None)


def _send_clean(chat_id: int, text: str, kb: InlineKeyboardMarkup | None = None) -> Message:
    prev_id = _last_bot_msg.pop(chat_id, None)
    _delete_msg(chat_id, prev_id)
    msg = bot.send_message(chat_id, text, reply_markup=kb)
    _last_bot_msg[chat_id] = msg.message_id
    _track_msg(chat_id, msg.message_id)
    return msg


def _edit(
    call: CallbackQuery,
    text: str,
    kb: InlineKeyboardMarkup,
    answer_text: str | None = None,
    show_alert: bool = False,
) -> None:
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    prev_id = _last_bot_msg.get(chat_id)
    if prev_id and prev_id != msg_id:
        _delete_msg(chat_id, prev_id)
    _last_bot_msg[chat_id] = msg_id
    _track_msg(chat_id, msg_id)
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=kb)
    except ApiTelegramException as e:
        if "message is not modified" not in str(e):
            _delete_msg(chat_id, msg_id)
            sent = bot.send_message(chat_id, text, reply_markup=kb)
            _last_bot_msg[chat_id] = sent.message_id
            _track_msg(chat_id, sent.message_id)
    bot.answer_callback_query(call.id, text=answer_text, show_alert=show_alert)


# ──────────────────────────── Проверка владельца ────────────────────────────

def is_owner(obj: Message | CallbackQuery) -> bool:
    return obj.from_user is not None and obj.from_user.id == OWNER_ID


def _owner_in_state(state: str):
    return lambda m: is_owner(m) and get_state(m.from_user.id).get("state") == state


def _cb(prefix_or_exact: str, exact: bool = False):
    def check(c: CallbackQuery) -> bool:
        if not is_owner(c):
            return False
        return c.data == prefix_or_exact if exact else (c.data or "").startswith(prefix_or_exact)
    return check


# ──────────────────────────── Вспомогательное ────────────────────────────

def _fmt_ts(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).strftime("%d.%m %H:%M")
    except (ValueError, TypeError):
        return ts or "—"


def _fmt_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _fmt_uptime(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h or d:
        parts.append(f"{h}h")
    parts.append(f"{m}m {s}s")
    return " ".join(parts)


def _dir_size(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _shorten(text: str, limit: int = PREVIEW_LEN) -> str:
    text = " ".join((text or "").split())
    return text[:limit].rstrip() + "…" if len(text) > limit else text


def _pct(part: int, whole: int) -> str:
    return f"{part * 100 // whole}%" if whole else "—"


def _latency(totals: dict[str, Any]) -> str:
    n = totals.get("latency_n", 0)
    return f"{totals['latency_ms'] / n / 1000:.1f}s" if n else "—"


def _name(email: str) -> str:
    return storage.get_note(email) or email


def _kb_cancel(back_cb: str = "cancel") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("✖️ Отмена", back_cb)], _dock()])


def _kb_skip_note() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("⏭ Без подписи", "skipnote"), _btn("✖️ Отмена", "cancel")], _dock()])


def _email_ok(email: str) -> bool:
    local, _, domain = email.partition("@")
    return bool(local) and "." in domain and " " not in email and email.count("@") == 1 and not domain.endswith(".")


def parse_email_and_note(text: str) -> tuple[str, str] | None:
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return None
    email = parts[0].strip().lower()
    if not _email_ok(email):
        return None
    return email, (parts[1].strip() if len(parts) > 1 else "")


def set_state(user_id: int, state: str, **data: Any) -> None:
    user_states[user_id] = {"state": state, **data}


def get_state(user_id: int) -> dict[str, Any]:
    return user_states.get(user_id, {})


def clear_state(user_id: int) -> None:
    user_states.pop(user_id, None)


# ──────────────────────────── Файлы и экспорты ────────────────────────────

def _is_protected(rel_path: str | Path) -> bool:
    p = Path(str(rel_path).replace("\\", "/"))
    return p.as_posix().lstrip("./") in PROTECTED_FILES or (p.name in PROTECTED_FILES and len(p.parts) == 1)


def _resolve_target(rel_path: str) -> Path | None:
    clean = rel_path.strip().lstrip("/\\").replace("\\", "/")
    if not clean:
        return None
    target = (BASE_DIR / clean).resolve()
    try:
        rel = target.relative_to(BASE_DIR)
    except ValueError:
        return None
    if any(part in BLOCKED_PARTS for part in rel.parts):
        return None
    if _is_protected(rel):
        return None
    if target.suffix and target.suffix.lower() not in ALLOWED_EXTS:
        return None
    return target


def _list_project_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(BASE_DIR.rglob("*")):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(BASE_DIR)
        except ValueError:
            continue
        if any(part in BLOCKED_PARTS or part.startswith(".") for part in rel.parts):
            continue
        if _is_protected(rel):
            continue
        if path.suffix.lower() not in ALLOWED_EXTS:
            continue
        files.append(path)
    return files


def _backup_path_for(target: Path) -> Path:
    rel_name = "__".join(target.relative_to(BASE_DIR).parts)
    return BACKUP_DIR / f"{rel_name}.bak"


def _backup_file(target: Path) -> Path | None:
    if not target.is_file():
        return None
    backup_path = _backup_path_for(target)
    shutil.copy2(target, backup_path)
    return backup_path


def _apply_code(chat_id: int, rel_path: str, content: str) -> None:
    target = _resolve_target(rel_path)
    if target is None:
        _log_event("🛡️", f"Попытка записи в защищённый файл: {rel_path}")
        text, kb = _ui(
            "🛡️", "ДОСТУП ЗАКРЫТ", rel_path,
            f"<code>{html.escape(rel_path)}</code> защищён или недоступен.",
            [[_btn("📁 К файлам", "files:0")]],
        )
        _send_clean(chat_id, text, kb)
        return
    if target.suffix.lower() == ".py":
        try:
            ast.parse(content, filename=target.name)
        except SyntaxError as e:
            text, kb = _ui(
                "❌", "ОШИБКА СИНТАКСИСА", target.name,
                f"Строка {e.lineno}: <code>{html.escape(e.msg)}</code>\nФайл не изменён.",
                [[_btn("📁 К файлам", "files:0")]],
            )
            _send_clean(chat_id, text, kb)
            return

    backup = _backup_file(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    rel_display = str(target.relative_to(BASE_DIR)).replace("\\", "/")
    _log_event("💾", f"{'Обновлён' if backup else 'Создан'} файл {rel_display}")

    rows: list[list[InlineKeyboardButton]] = []
    if backup:
        rows.append([_btn("↩️ Откатить из бэкапа", f"rollback:{rel_display}")])
    rows.append([_btn("📄 Открыть", f"fview:{rel_display}"), _btn("📁 К файлам", "files:0")])
    text, kb = _ui(
        "✅", "СОХРАНЕНО", "обновлён" if backup else "создан",
        f"<code>{html.escape(rel_display)}</code>  ·  {_fmt_size(len(content.encode('utf-8')))}",
        rows,
    )
    _send_clean(chat_id, text, kb)


def _build_data_backup_zip() -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(storage.DATA_DIR.glob("*.json")):
            zf.write(p, arcname=p.name)
    buf.seek(0)
    return buf


def _build_history_csv() -> io.BytesIO:
    text_buf = io.StringIO()
    writer = csv.writer(text_buf)
    writer.writerow(["timestamp", "sender", "note", "status", "latency_ms", "subject", "request", "response"])
    history = storage.load_history()
    for email, entries in sorted(history.items()):
        note = storage.get_note(email)
        for e in entries:
            writer.writerow([
                e.get("timestamp", ""),
                email,
                note,
                e.get("status", "ok"),
                e.get("latency_ms", 0),
                e.get("subject", ""),
                e.get("request", ""),
                e.get("response", ""),
            ])
    return io.BytesIO(text_buf.getvalue().encode("utf-8-sig"))


def _build_sender_md(email: str, note: str, entries: list[dict[str, Any]]) -> io.BytesIO:
    lines = [
        f"# История: {note or email}",
        f"- **E-mail:** `{email}`",
        f"- **Всего записей:** {len(entries)}",
        f"- **Экспортировано:** {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
    ]
    for idx, e in enumerate(reversed(entries), 1):
        lines += [
            f"## #{idx} · {_fmt_ts(e.get('timestamp', ''))} · {e.get('status', 'ok')}",
            f"**Тема:** {e.get('subject') or '(без темы)'}",
            "",
            "### Запрос",
            e.get("request") or "—",
            "",
            "### Ответ",
            e.get("response") or "—",
            "",
            "---",
            "",
        ]
    return io.BytesIO("\n".join(lines).encode("utf-8"))


def _prune_old_history(days: int = 30) -> int:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    removed = 0

    def fn(data: dict[str, list[dict[str, Any]]]) -> None:
        nonlocal removed
        for email in list(data.keys()):
            old_len = len(data[email])
            data[email] = [e for e in data[email] if e.get("timestamp", "") >= cutoff]
            removed += old_len - len(data[email])
            if not data[email]:
                del data[email]

    storage._mutate(storage.HISTORY_FILE, {}, fn)
    return removed


# ──────────────────────────── Экраны (единый стиль _ui) ────────────────────────────

def render_stats(period: str, banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    days = PERIOD_DAYS[period]
    label = dict(PERIODS)[period]
    stats = storage.get_stats(days, chart_days=7 if days in (1, 7) else 14)
    t = stats["totals"]
    req = t["requests"]

    if req == 0:
        kpi_block = "<pre>За этот период запросов не было.</pre>"
    else:
        kpi_block = (
            "<pre>"
            f"Запросов  {req:<5}  Успех    {_pct(t['ok'], req)}\n"
            f"Ошибок    {t['errors']:<5}  Блок     {t['blocked']}\n"
            f"Фото      {t['images']:<5}  Задержка {_latency(t)}"
            "</pre>"
        )

    body = f"{kpi_block}\n<b>📈 Динамика</b>\n{_bar_chart(stats['series'])}"
    period_row = [_btn((f"• {title}" if p == period else title), f"st:{p}") for p, title in PERIODS]
    rows = [
        period_row,
        [_btn("🏆 Топ", f"top:{period}:0"), _btn("🕐 Часы", f"hrs:{period}"), _btn("🔄 Обновить", f"st:{period}")],
    ]
    return _ui("📊", "ОБЗОР", label, body, rows, banner=banner)


def render_hours(period: str) -> tuple[str, InlineKeyboardMarkup]:
    days = PERIOD_DAYS[period]
    label = dict(PERIODS)[period]
    stats = storage.get_stats(days)
    body = _hours_chart(stats["hours"])
    rows = [[_btn("◀️ К обзору", f"st:{period}")]]
    return _ui("🕐", "ПО ЧАСАМ", label, body, rows)


def render_top(period: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    days = PERIOD_DAYS[period]
    label = dict(PERIODS)[period]
    stats = storage.get_stats(days)
    by_sender = stats["by_sender"]
    senders = storage.load_senders()

    items = sorted(senders.items(), key=lambda kv: (-by_sender.get(kv[1]["email"], 0), kv[1]["email"]))
    if not items:
        return _ui("🏆", "ТОП АДРЕСОВ", label, "<i>Список пуст.</i>", [[_btn("◀️ К обзору", f"st:{period}")]])

    total_pages = max(1, (len(items) + TOP_PAGE_SIZE - 1) // TOP_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * TOP_PAGE_SIZE

    rows = [
        [_btn(f"{rank}. {item['note'] or item['email']}  ·  {by_sender.get(item['email'], 0)}", f"card:{sid}:0")]
        for rank, (sid, item) in enumerate(items[start:start + TOP_PAGE_SIZE], start + 1)
    ]
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"top:{period}:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"top:{period}:{page + 1}"))
        rows.append(nav)
    rows.append([_btn("◀️ К обзору", f"st:{period}")])
    return _ui("🏆", "ТОП АДРЕСОВ", label, f"<i>Страница {page + 1} из {total_pages}</i>", rows)


def render_senders_list(page: int, banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    senders = storage.load_senders()
    actions = [_btn("➕ Добавить", "add"), _btn("🔎 Поиск", "search"), _btn("📥 Импорт", "bulk_import")]

    if not senders:
        return _ui(
            "👥", "АДРЕСА", "0",
            "<i>Список пуст.</i>\nПришлите <code>user@mail.ru Имя</code> или используйте кнопки.",
            [actions], banner=banner,
        )

    items = sorted(senders.items(), key=lambda kv: (kv[1]["note"] or kv[1]["email"]).lower())
    total_pages = max(1, (len(items) + SENDERS_PAGE_SIZE - 1) // SENDERS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * SENDERS_PAGE_SIZE:(page + 1) * SENDERS_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = [actions]
    for sid, item in chunk:
        s = storage.get_sender_stats(item["email"])
        rows.append([_btn(f"👤 {item['note'] or item['email']}  ·  {s['requests']}", f"card:{sid}:0")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"list:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"list:{page + 1}"))
        rows.append(nav)
    return _ui("👥", "АДРЕСА", str(len(items)), f"<i>Страница {page + 1} из {total_pages}</i>", rows, banner=banner)


def render_sender_card(sid: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    item = storage.load_senders().get(sid)
    if item is None:
        return _ui("👤", "КОНТАКТ", "удалён", "<i>Адрес больше не в списке.</i>", [[_btn("◀️ К списку", "list:0")]])

    email = item["email"]
    s = storage.get_sender_stats(email)
    history = list(reversed(storage.load_history().get(email, [])))
    total = len(history)

    kpi = (
        "<pre>"
        f"Запросов  {s['requests']:<5}  Успех    {_pct(s['ok'], s['requests'])}\n"
        f"Ошибок    {s['errors']:<5}  Блок     {s['blocked']}\n"
        f"Задержка  {_latency(s):<5}  Добавлен {_fmt_ts(item['added_at'])}"
        "</pre>"
    )
    body_lines = [f"<code>{html.escape(email)}</code>", kpi]

    total_pages = max(1, (total + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * HISTORY_PAGE_SIZE

    rows: list[list[InlineKeyboardButton]] = []
    if total:
        body_lines.append(f"<b>🕘 История</b>  ·  <i>{page + 1}/{total_pages}</i>")
        for offset, entry in enumerate(history[start:start + HISTORY_PAGE_SIZE]):
            idx = start + offset
            icon = STATUS_ICON.get(entry.get("status", "ok"), "✅")
            body_lines.append(f"{icon} <b>#{total - idx}</b> · {_fmt_ts(entry.get('timestamp', ''))} — <i>{html.escape(_shorten(entry.get('request', ''), 65))}</i>")
            rows.append([_btn(f"🔍 #{total - idx}  ·  {_shorten(entry.get('subject') or 'без темы', 26)}", f"ent:{sid}:{idx}")])

    if total > HISTORY_PAGE_SIZE:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"card:{sid}:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"card:{sid}:{page + 1}"))
        rows.append(nav)

    rows.append([_btn("✏️ Подпись", f"edit:{sid}"), _btn("📄 MD", f"expmd:{sid}"), _btn("🗑 Удалить", f"del:{sid}")])
    rows.append([_btn("◀️ К списку", "list:0")])
    return _ui("👤", html.escape(item["note"] or email), "контакт", "\n".join(body_lines), rows)


def render_entry(sid: str, idx: int) -> tuple[str, InlineKeyboardMarkup]:
    item = storage.load_senders().get(sid)
    if item is None:
        return _ui("📄", "ЗАПИСЬ", "ошибка", "<i>Адрес не найден.</i>", [[_btn("◀️ К списку", "list:0")]])
    history = list(reversed(storage.load_history().get(item["email"], [])))
    if not 0 <= idx < len(history):
        return _ui("📄", "ЗАПИСЬ", "ошибка", "<i>Запись не найдена.</i>", [[_btn("◀️ К карточке", f"card:{sid}:0")]])
    entry = history[idx]
    icon = STATUS_ICON.get(entry.get("status", "ok"), "✅")
    body = (
        f"<b>От:</b> {html.escape(_name(item['email']))}\n"
        f"<b>Тема:</b> {html.escape(entry.get('subject') or 'без темы')}\n\n"
        f"<b>📤 Запрос</b>\n{html.escape((entry.get('request') or '')[:DETAIL_LEN]) or '—'}\n\n"
        f"<b>🤖 Ответ</b>\n{html.escape((entry.get('response') or '')[:DETAIL_LEN]) or '—'}"
    )
    rows: list[list[InlineKeyboardButton]] = []
    nav = []
    if idx + 1 < len(history):
        nav.append(_btn("⬅️ Старее", f"ent:{sid}:{idx + 1}"))
    if idx > 0:
        nav.append(_btn("Новее ➡️", f"ent:{sid}:{idx - 1}"))
    if nav:
        rows.append(nav)
    rows.append([_btn("◀️ К карточке", f"card:{sid}:{idx // HISTORY_PAGE_SIZE}")])
    return _ui(icon, "ЗАПИСЬ", _fmt_ts(entry.get("timestamp", "")), body, rows)


def render_files(page: int, banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    files = _list_project_files()
    total_pages = max(1, (len(files) + FILES_PAGE_SIZE - 1) // FILES_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = files[page * FILES_PAGE_SIZE:(page + 1) * FILES_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    for p in chunk:
        rel = str(p.relative_to(BASE_DIR)).replace("\\", "/")
        size = _fmt_size(p.stat().st_size)
        if rel == "settings.py":
            icon = "🎛"
        elif rel.startswith("data/"):
            icon = "🗃"
        elif p.suffix.lower() == ".py":
            icon = "🐍"
        else:
            icon = "📄"
        rows.append([_btn(f"{icon} {rel}   {size}", f"fview:{rel}")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"files:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"files:{page + 1}"))
        rows.append(nav)

    rows.append([_btn("➕ Новый файл", "fnew"), _btn("◀️ Система", "sys")])
    return _ui("📁", "ФАЙЛЫ", str(len(files)), "<i><code>bot.py</code> скрыт и защищён.</i>", rows, banner=banner)


def render_file_card(rel_path: str, banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    target = _resolve_target(rel_path)
    if target is None or not target.is_file():
        return _ui("📄", "ФАЙЛ", "ошибка", "<i>Файл защищён или недоступен.</i>", [[_btn("◀️ К файлам", "files:0")]])

    rel = str(target.relative_to(BASE_DIR)).replace("\\", "/")
    stat = target.stat()
    mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%d.%m.%Y %H:%M")
    has_bak = _backup_path_for(target).is_file()

    body = (
        "<pre>"
        f"Размер   {_fmt_size(stat.st_size)}\n"
        f"Изменён  {mtime}\n"
        f"Бэкап    {'есть' if has_bak else 'нет'}"
        "</pre>"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [_btn("👁 Код", f"fcat:{rel}"), _btn("📥 Скачать", f"fget:{rel}")],
        [_btn("✏️ Обновить", f"fedit:{rel}"), _btn("🗑 Удалить", f"fdel:{rel}")],
    ]
    if has_bak:
        rows.append([_btn("↩️ Откатить из бэкапа", f"rollback:{rel}")])
    rows.append([_btn("◀️ К файлам", "files:0")])
    return _ui("📄", html.escape(rel), "файл", body, rows, banner=banner)


def render_ban_list(page: int, banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    banned = sorted(storage.get_banned_set())
    if not banned:
        return _ui("🚫", "БАН-ЛИСТ", "0", "<i>Заблокированных адресов нет.</i>", [[_btn("◀️ Система", "sys")]], banner=banner)

    total_pages = max(1, (len(banned) + BAN_PAGE_SIZE - 1) // BAN_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = banned[page * BAN_PAGE_SIZE:(page + 1) * BAN_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    for email in chunk:
        sid = storage.sender_id(email)
        rows.append([_btn(f"🔓 {email}", f"unban:{sid}"), _btn("✅ + довер.", f"unban_add:{sid}")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"bans:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"bans:{page + 1}"))
        rows.append(nav)

    rows.append([_btn("◀️ Система", "sys")])
    return _ui("🚫", "БАН-ЛИСТ", str(len(banned)), "<i>Выберите действие для адреса.</i>", rows, banner=banner)


def render_notes(page: int) -> tuple[str, InlineKeyboardMarkup]:
    notes = _load_notes()
    if not notes:
        return _ui("🗒", "ЗАМЕТКИ", "0", "<i>Блокнот пуст.</i>", [[_btn("➕ Добавить", "note_add"), _btn("◀️ Система", "sys")]])

    total_pages = max(1, (len(notes) + NOTES_PAGE_SIZE - 1) // NOTES_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * NOTES_PAGE_SIZE
    chunk = notes[start:start + NOTES_PAGE_SIZE]

    lines = []
    rows: list[list[InlineKeyboardButton]] = []
    for offset, n in enumerate(chunk):
        idx = start + offset
        lines.append(f"<b>#{idx + 1}</b> · <i>{_fmt_ts(n.get('ts', ''))}</i>\n{html.escape(_shorten(n.get('text', ''), 120))}")
        rows.append([_btn(f"🗑 #{idx + 1} · {_shorten(n.get('text', ''), 24)}", f"note_del:{idx}")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"notes:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"notes:{page + 1}"))
        rows.append(nav)

    rows.append([_btn("➕ Добавить", "note_add"), _btn("◀️ Система", "sys")])
    return _ui("🗒", "ЗАМЕТКИ", str(len(notes)), "\n\n".join(lines), rows)


def render_logs(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    items = list(_event_logs)
    if not items:
        return _ui("🧾", "ЛОГИ", "0", "<i>Событий пока нет.</i>", [[_btn("🔄 Обновить", "logs:0"), _btn("◀️ Система", "sys")]])

    total_pages = max(1, (len(items) + LOGS_PAGE_SIZE - 1) // LOGS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * LOGS_PAGE_SIZE:(page + 1) * LOGS_PAGE_SIZE]
    body = "<pre>" + "\n".join(html.escape(line) for line in chunk) + "</pre>"

    rows: list[list[InlineKeyboardButton]] = []
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"logs:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"logs:{page + 1}"))
        rows.append(nav)
    rows.append([_btn("🔄 Обновить", f"logs:{page}"), _btn("🧹 Очистить", "logs_clear"), _btn("◀️ Система", "sys")])
    return _ui("🧾", "ЛОГИ", str(len(items)), body, rows)


def render_status() -> tuple[str, InlineKeyboardMarkup]:
    uptime = _fmt_uptime(time.time() - STARTED_AT)
    data_sz = _fmt_size(_dir_size(storage.DATA_DIR))
    bak_sz = _fmt_size(_dir_size(BACKUP_DIR))
    disk = shutil.disk_usage(BASE_DIR)

    senders_n = len(storage.load_senders())
    banned_n = len(storage.get_banned_set())
    entries_n = sum(len(v) for v in storage.load_history().values())
    tracked_n = sum(len(dq) for dq in _chat_messages.values())

    body = (
        "<pre>"
        f"Uptime     {uptime}\n"
        f"Адреса     {senders_n} довер. / {banned_n} бан\n"
        f"История    {entries_n} записей\n"
        f"ID в RAM   {tracked_n} / {MAX_TRACKED_MSGS}\n"
        f"Логи       {len(_event_logs)} / {MAX_LOGS}\n"
        f"data/      {data_sz}\n"
        f".backups/  {bak_sz}\n"
        f"Диск       {_fmt_size(disk.free)} / {_fmt_size(disk.total)}\n"
        f"Gemini     {'подключён' if gemini_mod else 'не найден'}"
        "</pre>"
    )
    rows = [[_btn("🔄 Обновить", "status"), _btn("◀️ Система", "sys")]]
    return _ui("📡", "СТАТУС", "система", body, rows)


def render_system(banner: str = "") -> tuple[str, InlineKeyboardMarkup]:
    banned_count = len(storage.get_banned_set())
    rows = [
        [_btn("📁 Файлы", "files:0"), _btn(f"🚫 Бан-лист ({banned_count})", "bans:0")],
        [_btn("🗒 Заметки", "notes:0"), _btn("🧾 Логи", "logs:0")],
        [_btn("📡 Статус", "status"), _btn("🧪 Тест Gemini", "ai_test")],
        [_btn("📦 Бэкап ZIP", "backup_zip"), _btn("📊 Экспорт CSV", "export_csv")],
        [_btn("🧹 Чистка >30д", "prune_ask"), _btn("💥 Сброс данных", "factory_ask")],
    ]
    return _ui("⚙️", "СИСТЕМА", "управление", "<i>Выберите раздел. <code>bot.py</code> защищён.</i>", rows, banner=banner)


# ──────────────────────────── Очередь новых отправителей ────────────────────────────

def _pending_watcher() -> None:
    while True:
        try:
            for token, email, subject in storage.pop_unnotified_pending():
                subj = html.escape(subject[:80]) if subject else "без темы"
                _log_event("✉️", f"Новый отправитель: {email}")
                text, kb = _ui(
                    "✉️", "НОВЫЙ ОТПРАВИТЕЛЬ", "",
                    f"<code>{html.escape(email)}</code>\n<i>{subj}</i>",
                    [[_btn("✅ Принять", f"quickadd:{token}"), _btn("🚫 Отклонить", f"quickban:{token}")]],
                    with_dock=False,
                )
                sent = bot.send_message(OWNER_ID, text, reply_markup=kb)
                _track_msg(OWNER_ID, sent.message_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("Ошибка в _pending_watcher: %s", e)
        time.sleep(PENDING_POLL_SEC)


# ──────────────────────────── Команды ────────────────────────────

@bot.message_handler(commands=["start", "help", "menu"], func=is_owner)
def cmd_start(message: Message) -> None:
    clear_state(message.from_user.id)
    _clear_chat(message.chat.id, message.message_id)
    tmp = bot.send_message(message.chat.id, "…", reply_markup=ReplyKeyboardRemove())
    _delete_msg(message.chat.id, tmp.message_id)
    text, kb = render_stats("today")
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(commands=["cancel"], func=is_owner)
def cmd_cancel(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    text, kb = render_stats("today")
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(commands=["stats"], func=is_owner)
def cmd_stats(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    text, kb = render_stats("today")
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(commands=["list"], func=is_owner)
def cmd_list(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    text, kb = render_senders_list(0)
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(commands=["files"], func=is_owner)
def cmd_files(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    text, kb = render_files(0)
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(commands=["get"], func=is_owner)
def cmd_get(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        text, kb = _ui("📥", "КОМАНДА", "get", "<code>/get имя_файла.py</code>", [[_btn("📁 К файлам", "files:0")]])
        _send_clean(message.chat.id, text, kb)
        return
    target = _resolve_target(parts[1])
    if target is None or not target.is_file():
        text, kb = _ui("⛔", "ОШИБКА", "", "<i>Файл защищён или не найден.</i>", [[_btn("📁 К файлам", "files:0")]])
        _send_clean(message.chat.id, text, kb)
        return
    with target.open("rb") as f:
        sent = bot.send_document(message.chat.id, f, caption=str(target.relative_to(BASE_DIR)))
        _track_msg(message.chat.id, sent.message_id)


@bot.message_handler(commands=["write", "update"], func=is_owner)
def cmd_write(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2:
        text, kb = _ui("✏️", "КОМАНДА", "write", "<code>/write файл.py</code>", [[_btn("📁 К файлам", "files:0")]])
        _send_clean(message.chat.id, text, kb)
        return
    rest = raw[1]
    if "\n" in rest:
        rel_path, code = rest.split("\n", 1)
        _apply_code(message.chat.id, rel_path, code)
        return
    target = _resolve_target(rest.strip())
    if target is None:
        text, kb = _ui("⛔", "ОШИБКА", "", "<i>Файл защищён или недоступен.</i>", [[_btn("📁 К файлам", "files:0")]])
        _send_clean(message.chat.id, text, kb)
        return
    set_state(message.from_user.id, ST_WAIT_CODE, target_path=rest.strip())
    text, _ = _ui("✏️", "ОБНОВЛЕНИЕ", rest.strip(), "Пришлите код текстом или документом.")
    _send_clean(message.chat.id, text, _kb_cancel("files:0"))


# ──────────────────────────── Состояния ввода ────────────────────────────

@bot.message_handler(func=_owner_in_state(ST_WAIT_SEARCH), content_types=["text"])
def process_search(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    query = (message.text or "").strip().lower()
    if not query:
        text, kb = render_senders_list(0)
        _send_clean(message.chat.id, text, kb)
        return

    rows: list[list[InlineKeyboardButton]] = []
    for sid, item in storage.load_senders().items():
        if query in item["email"].lower() or query in (item.get("note") or "").lower():
            rows.append([_btn(f"👤 {item['note'] or item['email']}", f"card:{sid}:0")])
        if len(rows) >= 6:
            break

    hist_hits = 0
    for email, entries in storage.load_history().items():
        sid = storage.sender_id(email)
        for idx, e in enumerate(reversed(entries)):
            blob = f"{e.get('subject', '')} {e.get('request', '')} {e.get('response', '')}".lower()
            if query in blob:
                label = _shorten(e.get("subject") or e.get("request") or "запись", 26)
                rows.append([_btn(f"💬 {_name(email)[:12]} · {label}", f"ent:{sid}:{idx}")])
                hist_hits += 1
                if hist_hits >= 8:
                    break
        if hist_hits >= 8:
            break

    note_hits = [n for n in _load_notes() if query in n.get("text", "").lower()]
    if note_hits:
        rows.append([_btn(f"🗒 Совпадений в заметках: {len(note_hits)}", "notes:0")])

    rows.append([_btn("🔎 Новый поиск", "search"), _btn("◀️ Адреса", "list:0")])
    body = "<i>Ничего не найдено.</i>" if len(rows) == 1 else f"<i>Найдено результатов: {len(rows) - 1}</i>"
    text, kb = _ui("🔎", "ПОИСК", query, body, rows)
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(func=_owner_in_state(ST_BULK_IMPORT), content_types=["text"])
def process_bulk_import(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    raw = (message.text or "").splitlines()
    added, skipped, invalid = 0, 0, 0
    for line in raw:
        line = line.strip()
        if not line:
            continue
        parsed = parse_email_and_note(line)
        if parsed is None:
            invalid += 1
            continue
        email, note = parsed
        if storage.add_sender(email, note, added_by=message.from_user.id):
            added += 1
        else:
            skipped += 1
    _log_event("📥", f"Импорт: +{added}, дублей {skipped}, ошибок {invalid}")
    banner = f"📥 <i>Импорт: +{added} · дублей {skipped} · ошибок {invalid}</i>"
    text, kb = render_senders_list(0, banner=banner)
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(func=_owner_in_state(ST_WAIT_OWNER_NOTE), content_types=["text"])
def process_owner_note(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    body = (message.text or "").strip()
    if body:
        notes = _load_notes()
        notes.insert(0, {"text": body, "ts": storage.now_iso()})
        _save_notes(notes)
        _log_event("🗒", "Добавлена заметка")
    text, kb = render_notes(0)
    _send_clean(message.chat.id, text, kb)


@bot.message_handler(func=_owner_in_state(ST_WAIT_AI_TEST), content_types=["text"])
def process_ai_test(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    if gemini_mod is None:
        text, kb = _ui("🤖", "GEMINI", "ошибка", "<i>Модуль gemini.py не найден.</i>", [[_btn("◀️ Система", "sys")]])
        _send_clean(message.chat.id, text, kb)
        return
    prompt = (message.text or "").strip()
    started = time.monotonic()
    try:
        ans = gemini_mod.ask_gemini(prompt, [])
        ms = int((time.monotonic() - started) * 1000)
        _log_event("🧪", f"Тест Gemini ОК ({ms} ms)")
        text, kb = _ui(
            "🧪", "GEMINI", f"{ms} ms", html.escape((ans or "")[:3000]),
            [[_btn("🧪 Ещё тест", "ai_test"), _btn("◀️ Система", "sys")]],
        )
        _send_clean(message.chat.id, text, kb)
    except Exception as e:  # noqa: BLE001
        _log_event("⚠️", f"Ошибка теста Gemini: {e}")
        text, kb = _ui(
            "❌", "ОШИБКА GEMINI", "", f"<code>{html.escape(str(e))}</code>",
            [[_btn("🔄 Повторить", "ai_test"), _btn("◀️ Система", "sys")]],
        )
        _send_clean(message.chat.id, text, kb)


@bot.message_handler(func=_owner_in_state(ST_WAIT_NEW_FILE), content_types=["text"])
def process_new_file_name(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    rel_path = (message.text or "").strip()
    if _resolve_target(rel_path) is None:
        text, _ = _ui("⛔", "ОШИБКА", "", "<i>Недопустимое имя файла.</i>")
        _send_clean(message.chat.id, text, _kb_cancel("files:0"))
        return
    set_state(message.from_user.id, ST_WAIT_CODE, target_path=rel_path)
    text, _ = _ui("➕", "НОВЫЙ ФАЙЛ", rel_path, "Пришлите содержимое текстом или документом.")
    _send_clean(message.chat.id, text, _kb_cancel("files:0"))


@bot.message_handler(func=_owner_in_state(ST_WAIT_CODE), content_types=["text"])
def process_code_text(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    rel_path = get_state(message.from_user.id).get("target_path", "")
    clear_state(message.from_user.id)
    _apply_code(message.chat.id, rel_path, message.text or "")


@bot.message_handler(func=_owner_in_state(ST_WAIT_RESET), content_types=["text"])
def process_factory_reset(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    clear_state(message.from_user.id)
    if (message.text or "").strip().lower() == "удалить":
        storage.factory_reset()
        _save_notes([])
        _log_event("💥", "Выполнен полный сброс данных")
        text, kb = render_stats("today", banner="💥 <i>Данные сброшены.</i>")
        _send_clean(message.chat.id, text, kb)
    else:
        text, kb = render_system(banner="<i>Сброс отменён.</i>")
        _send_clean(message.chat.id, text, kb)


@bot.message_handler(func=is_owner, content_types=["document"])
def handle_code_document(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    doc = message.document
    if doc is None or not doc.file_name:
        return
    state_path = get_state(message.from_user.id).get("target_path")
    clear_state(message.from_user.id)
    rel_path = state_path or (message.caption or "").strip() or doc.file_name
    if _resolve_target(rel_path) is None:
        text, kb = _ui(
            "🛡️", "ЗАЩИЩЕНО", rel_path,
            f"<code>{html.escape(rel_path)}</code> нельзя перезаписывать.",
            [[_btn("📁 К файлам", "files:0")]],
        )
        _send_clean(message.chat.id, text, kb)
        return
    file_info = bot.get_file(doc.file_id)
    raw_bytes = bot.download_file(file_info.file_path)
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text, kb = _ui("⛔", "ОШИБКА", "", "<i>Файл должен быть в UTF-8.</i>", [[_btn("📁 К файлам", "files:0")]])
        _send_clean(message.chat.id, text, kb)
        return
    _apply_code(message.chat.id, rel_path, content)


# ──────────────────────────── Добавление адресов ────────────────────────────

def _finish_add(chat_id: int, user_id: int, email: str, note: str) -> None:
    clear_state(user_id)
    added = storage.add_sender(email, note, added_by=user_id)
    if added:
        _log_event("➕", f"Добавлен адрес: {email}")
    banner = f"✅ <i>Добавлен: {html.escape(note or email)}</i>" if added else f"ℹ️ <i>Уже в списке: {html.escape(email)}</i>"
    text, kb = render_senders_list(0, banner=banner)
    _send_clean(chat_id, text, kb)


def _handle_email_input(chat_id: int, user_id: int, raw_text: str) -> None:
    parsed = parse_email_and_note(raw_text)
    if parsed is None:
        text, _ = _ui("➕", "НОВЫЙ АДРЕС", "", "Пример: <code>user@mail.ru Имя</code>")
        _send_clean(chat_id, text, _kb_cancel("list:0"))
        return
    email, note = parsed
    if note:
        _finish_add(chat_id, user_id, email, note)
        return
    set_state(user_id, ST_NOTE, pending_email=email)
    text, _ = _ui("✏️", "ПОДПИСЬ", email, "Пришлите имя или пропустите.")
    _send_clean(chat_id, text, _kb_skip_note())


@bot.message_handler(func=_owner_in_state(ST_EMAIL), content_types=["text"])
def process_email(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    _handle_email_input(message.chat.id, message.from_user.id, message.text or "")


@bot.message_handler(func=_owner_in_state(ST_NOTE), content_types=["text"])
def process_note(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    user_id = message.from_user.id
    email = get_state(user_id).get("pending_email")
    note = (message.text or "").strip()
    if email:
        _finish_add(message.chat.id, user_id, email, "" if note == "-" else note)


@bot.message_handler(func=_owner_in_state(ST_EDIT_NOTE), content_types=["text"])
def process_edit_note(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    user_id = message.from_user.id
    sid = get_state(user_id).get("sender_id")
    note = (message.text or "").strip()
    clear_state(user_id)
    if sid and storage.update_note(sid, "" if note == "-" else note):
        text, kb = render_sender_card(sid, 0)
        _send_clean(message.chat.id, text, kb)
    else:
        text, kb = render_senders_list(0)
        _send_clean(message.chat.id, text, kb)


# ──────────────────────────── Callback-кнопки ────────────────────────────

@bot.callback_query_handler(func=_cb("noop", exact=True))
def cb_noop(call: CallbackQuery) -> None:
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=_cb("cancel", exact=True))
def cb_cancel(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    text, kb = render_stats("today")
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("add", exact=True))
def cb_add(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_EMAIL)
    text, _ = _ui("➕", "НОВЫЙ АДРЕС", "", "<code>user@mail.ru Имя</code>")
    _edit(call, text, _kb_cancel("list:0"))


@bot.callback_query_handler(func=_cb("bulk_import", exact=True))
def cb_bulk_import(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_BULK_IMPORT)
    text, _ = _ui(
        "📥", "МАССОВЫЙ ИМПОРТ", "",
        "Пришлите список (каждый с новой строки):\n<code>a@mail.ru Аня\nb@gmail.com Боб</code>",
    )
    _edit(call, text, _kb_cancel("list:0"))


@bot.callback_query_handler(func=_cb("search", exact=True))
def cb_search(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_WAIT_SEARCH)
    text, _ = _ui("🔎", "ПОИСК", "адреса, история, заметки", "Введите слово, e-mail или фрагмент.")
    _edit(call, text, _kb_cancel("list:0"))


@bot.callback_query_handler(func=_cb("skipnote", exact=True))
def cb_skip_note(call: CallbackQuery) -> None:
    email = get_state(call.from_user.id).get("pending_email")
    bot.answer_callback_query(call.id)
    if email:
        _finish_add(call.message.chat.id, call.from_user.id, email, "")


@bot.callback_query_handler(func=_cb("st:"))
def cb_stats(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    period = call.data.split(":")[1]
    text, kb = render_stats(period if period in PERIOD_DAYS else "today")
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("hrs:"))
def cb_hours(call: CallbackQuery) -> None:
    period = call.data.split(":")[1]
    text, kb = render_hours(period if period in PERIOD_DAYS else "today")
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("top:"))
def cb_top(call: CallbackQuery) -> None:
    _, period, page = call.data.split(":")
    text, kb = render_top(period if period in PERIOD_DAYS else "today", int(page))
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("list:"))
def cb_list(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    page = int(call.data.split(":")[1])
    text, kb = render_senders_list(page)
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("card:"))
def cb_card(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    _, sid, page = call.data.split(":")
    text, kb = render_sender_card(sid, int(page))
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("expmd:"))
def cb_export_md(call: CallbackQuery) -> None:
    sid = call.data.split(":", 1)[1]
    item = storage.load_senders().get(sid)
    if item is None:
        bot.answer_callback_query(call.id, "Адрес не найден", show_alert=True)
        return
    entries = storage.load_history().get(item["email"], [])
    buf = _build_sender_md(item["email"], item.get("note", ""), entries)
    bot.answer_callback_query(call.id, "Готовлю Markdown…")
    sent = bot.send_document(call.message.chat.id, (f"history_{sid}.md", buf), caption=f"📄 {item['email']}")
    _track_msg(call.message.chat.id, sent.message_id)


@bot.callback_query_handler(func=_cb("ent:"))
def cb_entry(call: CallbackQuery) -> None:
    _, sid, idx = call.data.split(":")
    text, kb = render_entry(sid, int(idx))
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("edit:"))
def cb_edit_note(call: CallbackQuery) -> None:
    sid = call.data.split(":", 1)[1]
    item = storage.load_senders().get(sid)
    if item is None:
        text, kb = render_senders_list(0)
        _edit(call, text, kb, answer_text="Не найден", show_alert=True)
        return
    set_state(call.from_user.id, ST_EDIT_NOTE, sender_id=sid)
    text, _ = _ui("✏️", "ПОДПИСЬ", item["email"], "Введите новое имя или «-» для сброса.")
    _edit(call, text, _kb_cancel(f"card:{sid}:0"))


@bot.callback_query_handler(func=_cb("del_yes:"))
def cb_delete_confirmed(call: CallbackQuery) -> None:
    sid = call.data.split(":", 1)[1]
    removed = storage.remove_sender(sid)
    if removed:
        _log_event("🗑", f"Удалён адрес: {removed}")
    text, kb = render_senders_list(0, banner="🗑 <i>Адрес удалён.</i>")
    _edit(call, text, kb, answer_text="Удалён")


@bot.callback_query_handler(func=_cb("del:"))
def cb_delete_ask(call: CallbackQuery) -> None:
    sid = call.data.split(":", 1)[1]
    item = storage.load_senders().get(sid)
    if item is None:
        return
    text, kb = _ui(
        "🗑", "УДАЛИТЬ АДРЕС", "", f"<code>{html.escape(item['email'])}</code>",
        [[_btn("✅ Удалить", f"del_yes:{sid}"), _btn("↩️ Отмена", f"card:{sid}:0")]],
    )
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("sys", exact=True))
def cb_sys(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    text, kb = render_system()
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("status", exact=True))
def cb_status(call: CallbackQuery) -> None:
    text, kb = render_status()
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("ai_test", exact=True))
def cb_ai_test(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_WAIT_AI_TEST)
    text, _ = _ui("🧪", "ТЕСТ GEMINI", "", "Отправьте короткий запрос для проверки.")
    _edit(call, text, _kb_cancel("sys"))


# ── Заметки и логи ──

@bot.callback_query_handler(func=_cb("notes:"))
def cb_notes(call: CallbackQuery) -> None:
    page = int(call.data.split(":", 1)[1])
    text, kb = render_notes(page)
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("note_add", exact=True))
def cb_note_add(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_WAIT_OWNER_NOTE)
    text, _ = _ui("🗒", "НОВАЯ ЗАМЕТКА", "", "Отправьте текст заметки:")
    _edit(call, text, _kb_cancel("notes:0"))


@bot.callback_query_handler(func=_cb("note_del:"))
def cb_note_del(call: CallbackQuery) -> None:
    idx = int(call.data.split(":", 1)[1])
    notes = _load_notes()
    if 0 <= idx < len(notes):
        notes.pop(idx)
        _save_notes(notes)
    text, kb = render_notes(0)
    _edit(call, text, kb, answer_text="Удалена")


@bot.callback_query_handler(func=_cb("logs:"))
def cb_logs(call: CallbackQuery) -> None:
    page = int(call.data.split(":", 1)[1])
    text, kb = render_logs(page)
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("logs_clear", exact=True))
def cb_logs_clear(call: CallbackQuery) -> None:
    _event_logs.clear()
    text, kb = render_logs(0)
    _edit(call, text, kb, answer_text="Логи очищены")


# ── Файловый менеджер ──

@bot.callback_query_handler(func=_cb("files:"))
def cb_files(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    page = int(call.data.split(":", 1)[1])
    text, kb = render_files(page)
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("fview:"))
def cb_file_view(call: CallbackQuery) -> None:
    clear_state(call.from_user.id)
    rel_path = call.data.split(":", 1)[1]
    text, kb = render_file_card(rel_path)
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("fcat:"))
def cb_file_cat(call: CallbackQuery) -> None:
    rel_path = call.data.split(":", 1)[1]
    target = _resolve_target(rel_path)
    if target is None or not target.is_file():
        bot.answer_callback_query(call.id, "Защищён или не найден", show_alert=True)
        return
    try:
        with target.open("r", encoding="utf-8") as f:
            snippet = f.read(CODE_PREVIEW_LIMIT + 1)
    except UnicodeDecodeError:
        bot.answer_callback_query(call.id, "Не UTF-8", show_alert=True)
        return
    more = "\n…" if len(snippet) > CODE_PREVIEW_LIMIT else ""
    snippet = snippet[:CODE_PREVIEW_LIMIT]
    text, kb = _ui(
        "👁", html.escape(rel_path), "код",
        f"<pre><code>{html.escape(snippet)}{more}</code></pre>",
        [[_btn("📥 Скачать", f"fget:{rel_path}"), _btn("◀️ Назад", f"fview:{rel_path}")]],
    )
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("fget:"))
def cb_file_get(call: CallbackQuery) -> None:
    rel_path = call.data.split(":", 1)[1]
    target = _resolve_target(rel_path)
    if target is None or not target.is_file():
        bot.answer_callback_query(call.id, "Защищён или не найден", show_alert=True)
        return
    bot.answer_callback_query(call.id, "Отправляю…")
    with target.open("rb") as f:
        sent = bot.send_document(call.message.chat.id, f, caption=f"📄 {rel_path}")
        _track_msg(call.message.chat.id, sent.message_id)


@bot.callback_query_handler(func=_cb("fedit:"))
def cb_file_edit(call: CallbackQuery) -> None:
    rel_path = call.data.split(":", 1)[1]
    if _resolve_target(rel_path) is None:
        bot.answer_callback_query(call.id, "Файл защищён", show_alert=True)
        return
    set_state(call.from_user.id, ST_WAIT_CODE, target_path=rel_path)
    text, _ = _ui("✏️", "ОБНОВИТЬ", rel_path, "Пришлите новый код текстом или документом.")
    _edit(call, text, _kb_cancel(f"fview:{rel_path}"))


@bot.callback_query_handler(func=_cb("fnew", exact=True))
def cb_file_new(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_WAIT_NEW_FILE)
    text, _ = _ui("➕", "НОВЫЙ ФАЙЛ", "", "Введите имя (например, <code>notes.txt</code>).")
    _edit(call, text, _kb_cancel("files:0"))


@bot.callback_query_handler(func=_cb("fdel:"))
def cb_file_del_ask(call: CallbackQuery) -> None:
    rel_path = call.data.split(":", 1)[1]
    if _resolve_target(rel_path) is None:
        bot.answer_callback_query(call.id, "Файл защищён", show_alert=True)
        return
    text, kb = _ui(
        "🗑", "УДАЛИТЬ ФАЙЛ", rel_path, "<i>Бэкап сохранится автоматически.</i>",
        [[_btn("✅ Удалить", f"fdel_yes:{rel_path}"), _btn("↩️ Отмена", f"fview:{rel_path}")]],
    )
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("fdel_yes:"))
def cb_file_del_yes(call: CallbackQuery) -> None:
    rel_path = call.data.split(":", 1)[1]
    target = _resolve_target(rel_path)
    if target and target.is_file():
        _backup_file(target)
        target.unlink()
        _log_event("🗑", f"Удалён файл: {rel_path}")
    text, kb = render_files(0, banner=f"🗑 <i>Удалён: {html.escape(rel_path)}</i>")
    _edit(call, text, kb, answer_text="Удалён")


@bot.callback_query_handler(func=_cb("rollback:"))
def cb_rollback(call: CallbackQuery) -> None:
    rel_path = call.data.split(":", 1)[1]
    target = _resolve_target(rel_path)
    backup_path = _backup_path_for(target) if target else None
    if target and backup_path and backup_path.is_file():
        shutil.copy2(backup_path, target)
        _log_event("↩️", f"Откат файла: {rel_path}")
        text, kb = render_file_card(rel_path, banner="↩️ <i>Восстановлен из бэкапа.</i>")
        _edit(call, text, kb, answer_text="Восстановлен")
    else:
        bot.answer_callback_query(call.id, "Бэкап не найден", show_alert=True)


# ── Бан-лист, экспорты, чистка ──

@bot.callback_query_handler(func=_cb("bans:"))
def cb_bans(call: CallbackQuery) -> None:
    page = int(call.data.split(":", 1)[1])
    text, kb = render_ban_list(page)
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("unban:"))
def cb_unban(call: CallbackQuery) -> None:
    sid = call.data.split(":", 1)[1]
    target_email = next((e for e in storage.get_banned_set() if storage.sender_id(e) == sid), None)
    if not target_email:
        text, kb = render_ban_list(0)
        _edit(call, text, kb, answer_text="Уже разблокирован")
        return
    storage.unban_sender(target_email)
    _log_event("🔓", f"Разблокирован: {target_email}")
    text, kb = render_ban_list(0, banner=f"🔓 <i>Разблокирован: {html.escape(target_email)}</i>")
    _edit(call, text, kb, answer_text="Разблокирован")


@bot.callback_query_handler(func=_cb("unban_add:"))
def cb_unban_add(call: CallbackQuery) -> None:
    sid = call.data.split(":", 1)[1]
    target_email = next((e for e in storage.get_banned_set() if storage.sender_id(e) == sid), None)
    if not target_email:
        text, kb = render_ban_list(0)
        _edit(call, text, kb, answer_text="Уже разблокирован")
        return
    storage.unban_sender(target_email)
    storage.add_sender(target_email, "", added_by=call.from_user.id)
    _log_event("✅", f"Разбанен и добавлен: {target_email}")
    text, kb = render_ban_list(0, banner=f"✅ <i>Добавлен в доверенные: {html.escape(target_email)}</i>")
    _edit(call, text, kb, answer_text="Добавлен")


@bot.callback_query_handler(func=_cb("backup_zip", exact=True))
def cb_backup_zip(call: CallbackQuery) -> None:
    bot.answer_callback_query(call.id, "Готовлю ZIP…")
    buf = _build_data_backup_zip()
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    sent = bot.send_document(call.message.chat.id, (f"email_tunnel_data_{stamp}.zip", buf), caption="📦 data/*.json")
    _track_msg(call.message.chat.id, sent.message_id)


@bot.callback_query_handler(func=_cb("export_csv", exact=True))
def cb_export_csv(call: CallbackQuery) -> None:
    bot.answer_callback_query(call.id, "Готовлю CSV…")
    buf = _build_history_csv()
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    sent = bot.send_document(call.message.chat.id, (f"email_tunnel_history_{stamp}.csv", buf), caption="📊 История (CSV)")
    _track_msg(call.message.chat.id, sent.message_id)


@bot.callback_query_handler(func=_cb("prune_ask", exact=True))
def cb_prune_ask(call: CallbackQuery) -> None:
    text, kb = _ui(
        "🧹", "ЧИСТКА ИСТОРИИ", ">30 дней",
        "Удалить записи старше <b>30 дней</b>?\n<i>Адреса и статистика останутся.</i>",
        [[_btn("✅ Очистить", "prune_yes"), _btn("↩️ Отмена", "sys")]],
    )
    _edit(call, text, kb)


@bot.callback_query_handler(func=_cb("prune_yes", exact=True))
def cb_prune_yes(call: CallbackQuery) -> None:
    removed = _prune_old_history(30)
    _log_event("🧹", f"Очистка истории: удалено {removed}")
    text, kb = render_system(banner=f"🧹 <i>Удалено старых записей: {removed}</i>")
    _edit(call, text, kb, answer_text=f"Удалено: {removed}")


@bot.callback_query_handler(func=_cb("factory_ask", exact=True))
def cb_factory_ask(call: CallbackQuery) -> None:
    set_state(call.from_user.id, ST_WAIT_RESET)
    text, _ = _ui(
        "💥", "СБРОС ДАННЫХ", "",
        "Будут удалены адреса, история, статистика, бан-лист, заметки и очереди.\n\n"
        "Для подтверждения введите: <code>удалить</code>",
    )
    _edit(call, text, _kb_cancel("sys"))


# ── Быстрое добавление / отклонение ──

@bot.callback_query_handler(func=_cb("quickadd:"))
def cb_quick_add(call: CallbackQuery) -> None:
    token = call.data.split(":", 1)[1]
    info = storage.get_pending_add_info(token)
    if not info or not info.get("email"):
        bot.answer_callback_query(call.id, "Предложение устарело", show_alert=True)
        return

    email = info["email"]
    added = storage.add_sender(email, "", added_by=call.from_user.id)
    storage.clear_pending_add(token)
    if added:
        _log_event("✅", f"Одобрен отправитель: {email}")
    banner = f"✅ <i>Добавлен: {html.escape(email)}</i>" if added else f"ℹ️ <i>Уже в списке: {html.escape(email)}</i>"
    text, kb = render_senders_list(0, banner=banner)
    _edit(call, text, kb, answer_text="✅ Добавлен" if added else "Уже в списке")


@bot.callback_query_handler(func=_cb("quickban:"))
def cb_quick_ban(call: CallbackQuery) -> None:
    token = call.data.split(":", 1)[1]
    info = storage.get_pending_add_info(token)
    if not info or not info.get("email"):
        bot.answer_callback_query(call.id, "Предложение устарело", show_alert=True)
        return

    email = info["email"]
    subject = info.get("subject", "")
    storage.ban_sender(email, "Отклонён владельцем")
    storage.enqueue_pending_reject(email, subject)
    storage.clear_pending_add(token)
    _log_event("🚫", f"Отклонён и забанен: {email}")

    text, kb = _ui(
        "🚫", "ЗАБЛОКИРОВАН", "",
        f"<code>{html.escape(email)}</code>\n<i>Письмо об отказе поставлено в очередь.</i>",
        [[_btn("OK", "noop")]],
        with_dock=False,
    )
    _edit(call, text, kb, answer_text="Заблокирован")


# ──────────────────────────── Заглушки ────────────────────────────

@bot.message_handler(func=is_owner, content_types=["text"])
def fallback_owner_text(message: Message) -> None:
    _track_msg(message.chat.id, message.message_id)
    parsed = parse_email_and_note(message.text or "")
    if parsed:
        _finish_add(message.chat.id, message.from_user.id, *parsed)
        return
    text, kb = render_stats("today")
    _send_clean(message.chat.id, text, kb)


@bot.callback_query_handler(func=is_owner)
def fallback_owner_cb(call: CallbackQuery) -> None:
    bot.answer_callback_query(call.id, "Кнопка устарела.")


@bot.message_handler(func=lambda m: True, content_types=["text", "photo", "document", "sticker", "voice"])
def deny_msg(message: Message) -> None:
    bot.send_message(message.chat.id, "⛔ Доступ ограничен.")


@bot.callback_query_handler(func=lambda c: True)
def deny_cb(call: CallbackQuery) -> None:
    bot.answer_callback_query(call.id, "⛔ Доступ ограничен", show_alert=True)


def main() -> None:
    bot.delete_webhook(drop_pending_updates=True)
    _log_event("🚀", "Бот запущен")
    threading.Thread(target=_pending_watcher, daemon=True).start()
    logger.info("Бот запущен (без PIN-кода).")
    bot.infinity_polling()


if __name__ == "__main__":
    main()