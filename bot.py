"""
bot.py — единая точка входа Email Tunnel.

Запуск: python bot.py
В терминал выводит ровно одну строчку: «Сервер запущен».
Все события, ошибки и стектрейсы пишутся в data/app.log (ротация 10 МБ × 5).
"""

from __future__ import annotations

import ast
import atexit
import csv
import html
import io
import logging
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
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
    return logging.getLogger("bot")


logger = _setup_logging()

# ──────────────────────────── Константы ────────────────────────────

STARTED_AT = time.time()
BASE_DIR = Path(__file__).resolve().parent
MAIN_SCRIPT = BASE_DIR / "main.py"

ALLOWED_EXTS = {".py", ".txt", ".md", ".json", ".yml", ".yaml", ".env", ".example", ".log"}
BLOCKED_PARTS = {".venv", ".git", "__pycache__"}
PROTECTED_FILES = {"bot.py"}

PENDING_POLL_SEC = 3
MAX_TRACKED_MSGS = 300
SENDERS_PAGE_SIZE = 8
HISTORY_PAGE_SIZE = 5
FILES_PAGE_SIZE = 8
BAN_PAGE_SIZE = 8
LOGS_TAIL_LINES = 25
CODE_PREVIEW_LIMIT = 3300

RULE = "━━━━━━━━━━━━━━"
PERIODS = [("today", "Сегодня"), ("7", "7 дн"), ("30", "30 дн"), ("all", "Всё")]
PERIOD_DAYS: dict[str, int | None] = {"today": 1, "7": 7, "30": 30, "all": None}
STATUS_EMOJI = {"ok": "✅", "error": "⚠️"}

ST_EMAIL = "waiting_email"
ST_NOTE = "waiting_note"
ST_EDIT_NOTE = "waiting_edit_note"
ST_SEARCH = "waiting_search"
ST_WAIT_CODE = "waiting_code"
ST_WAIT_NEW_FILE = "waiting_new_file"
ST_WAIT_RESET = "waiting_reset"
ST_WAIT_AI_TEST = "waiting_ai_test"

user_states: dict[int, dict[str, Any]] = {}
_last_bot_msg: dict[int, int] = {}
_chat_messages: dict[int, deque[int]] = {}

_main_proc: subprocess.Popen[Any] | None = None
_main_lock = threading.Lock()

bot = telebot.TeleBot(TG_BOT_TOKEN, parse_mode="HTML", threaded=False)


# ──────────────────────────── Управление процессом main.py ────────────────────────────

def _is_main_running() -> bool:
    with _main_lock:
        return _main_proc is not None and _main_proc.poll() is None


def _start_main() -> tuple[bool, str]:
    global _main_proc
    with _main_lock:
        if _main_proc is not None and _main_proc.poll() is None:
            return False, f"Уже запущен (PID {_main_proc.pid})"
        if not MAIN_SCRIPT.is_file():
            logger.error("main_start_failed reason=file_missing path=%s", MAIN_SCRIPT)
            return False, "Файл main.py не найден"
        try:
            _main_proc = subprocess.Popen(
                [sys.executable, str(MAIN_SCRIPT)],
                cwd=str(BASE_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info("main_process_started pid=%d", _main_proc.pid)
            return True, f"Запущен (PID {_main_proc.pid})"
        except Exception as e:  # noqa: BLE001
            logger.exception("main_start_failed")
            return False, f"Ошибка: {e}"


def _stop_main() -> tuple[bool, str]:
    global _main_proc
    with _main_lock:
        if _main_proc is None or _main_proc.poll() is not None:
            _main_proc = None
            return False, "Уже остановлен"
        pid = _main_proc.pid
        try:
            _main_proc.terminate()
            try:
                _main_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _main_proc.kill()
                _main_proc.wait(timeout=3)
            logger.info("main_process_stopped pid=%d", pid)
            _main_proc = None
            return True, f"Остановлен (PID {pid})"
        except Exception as e:  # noqa: BLE001
            logger.exception("main_stop_failed pid=%d", pid)
            return False, f"Ошибка: {e}"


atexit.register(_stop_main)


# ──────────────────────────── Дизайн-система ────────────────────────────

def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _dock() -> list[InlineKeyboardButton]:
    return [
        _btn("📊 Обзор", "st:today"),
        _btn("👥 Адреса", "list:0"),
        _btn("⚙️ Система", "sys"),
    ]


def _screen(
    icon: str,
    title: str,
    badge: str = "",
    body: str = "",
    rows: list[list[InlineKeyboardButton]] | None = None,
    with_dock: bool = True,
    toast: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    head = f"{icon} <b>{title}</b>" + (f"  <code>{html.escape(badge)}</code>" if badge else "")
    parts = [head, RULE]
    if toast:
        parts.append(f"<blockquote>{toast}</blockquote>")
    if body:
        parts.append(body)
    kb_rows = list(rows or [])
    if with_dock:
        kb_rows.append(_dock())
    return "\n".join(parts), InlineKeyboardMarkup(kb_rows)


def _bar_chart(series: list[tuple[str, int]], width: int = 10) -> str:
    peak = max((n for _, n in series), default=0)
    lines = []
    for day_str, n in series:
        label = date.fromisoformat(day_str).strftime("%d.%m")
        filled = round(n / peak * width) if peak else 0
        if n and filled == 0:
            filled = 1
        lines.append(f"{label} │ {'█' * filled}{'░' * (width - filled)} │ {n:>3}")
    return "<pre>" + "\n".join(lines) + "</pre>"


# ──────────────────────────── Сообщения ────────────────────────────

def _track_msg(chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    dq = _chat_messages.setdefault(chat_id, deque(maxlen=MAX_TRACKED_MSGS))
    if message_id not in dq:
        dq.append(message_id)


def _delete_msg(chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except ApiTelegramException:
        pass


def _send_clean(chat_id: int, text: str, kb: InlineKeyboardMarkup | None = None) -> Message:
    _delete_msg(chat_id, _last_bot_msg.pop(chat_id, None))
    msg = bot.send_message(chat_id, text, reply_markup=kb)
    _last_bot_msg[chat_id] = msg.message_id
    _track_msg(chat_id, msg.message_id)
    return msg


def _edit(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup, answer_text: str | None = None, show_alert: bool = False) -> None:
    chat_id, msg_id = call.message.chat.id, call.message.message_id
    _last_bot_msg[chat_id] = msg_id
    _track_msg(chat_id, msg_id)
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=kb)
    except ApiTelegramException as e:
        if "message is not modified" not in str(e):
            _send_clean(chat_id, text, kb)
    bot.answer_callback_query(call.id, text=answer_text, show_alert=show_alert)


# ──────────────────────────── Утилиты ────────────────────────────

def is_owner(obj: Message | CallbackQuery) -> bool:
    return obj.from_user is not None and obj.from_user.id == OWNER_ID


def _owner_in_state(state: str):
    return lambda m: is_owner(m) and user_states.get(m.from_user.id, {}).get("state") == state


def _cb(prefix: str, exact: bool = False):
    return lambda c: is_owner(c) and (c.data == prefix if exact else (c.data or "").startswith(prefix))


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
    return f"{d}d {h}h {m}m" if d else (f"{h}h {m}m" if h else f"{m}m {s}s")


def _shorten(text: str, limit: int = 80) -> str:
    text = " ".join((text or "").split())
    return text[:limit].rstrip() + "…" if len(text) > limit else text


def _email_ok(email: str) -> bool:
    local, _, domain = email.partition("@")
    return bool(local) and "." in domain and " " not in email and email.count("@") == 1 and not domain.endswith(".")


def _kb_cancel(back_cb: str = "st:today") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("✖️ Отмена", back_cb)], _dock()])


# ──────────────────────────── Файлы (без бэкапов) ────────────────────────────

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
    if _is_protected(rel) or target.name.startswith("."):
        return None
    if target.suffix and target.suffix.lower() not in ALLOWED_EXTS:
        return None
    return target


def _list_files(only_data: bool = False) -> list[Path]:
    out: list[Path] = []
    for path in sorted(BASE_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(BASE_DIR)
        if any(part in BLOCKED_PARTS or part.startswith(".") for part in rel.parts):
            continue
        if _is_protected(rel):
            continue
        if path.suffix.lower() not in ALLOWED_EXTS:
            continue
        in_data = len(rel.parts) > 1 and rel.parts[0] == "data"
        if only_data and not in_data:
            continue
        if not only_data and in_data:
            continue
        out.append(path)
    return out


def _apply_code(chat_id: int, rel_path: str, content: str) -> None:
    target = _resolve_target(rel_path)
    if target is None:
        _send_clean(chat_id, *_screen("🛡️", "ЗАПРЕЩЕНО", rel_path, "Файл защищён или недоступен.", [[_btn("📁 К файлам", "files:0")]]))
        return
    if target.suffix.lower() == ".py":
        try:
            ast.parse(content, filename=target.name)
        except SyntaxError as e:
            _send_clean(chat_id, *_screen("❌", "СИНТАКСИС", target.name, f"Строка {e.lineno}: <code>{html.escape(e.msg)}</code>", [[_btn("📁 К файлам", "files:0")]]))
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    rel = target.relative_to(BASE_DIR).as_posix()
    in_data = rel.startswith("data/")
    logger.info("file_saved path=%s size=%d", rel, len(content.encode("utf-8")))
    _send_clean(
        chat_id,
        *_screen(
            "✅", "СОХРАНЕНО", _fmt_size(len(content.encode("utf-8"))),
            f"<code>{html.escape(rel)}</code>",
            [[_btn("📄 Открыть", f"fview:{rel}"), _btn("🗃 К data/" if in_data else "📁 К файлам", "data:0" if in_data else "files:0")]],
        ),
    )


def _read_log_tail(lines_n: int = LOGS_TAIL_LINES) -> str:
    if not storage.LOG_FILE.is_file():
        return "Лог-файл пуст."
    try:
        with storage.LOG_FILE.open("r", encoding="utf-8", errors="replace") as f:
            tail = deque(f, maxlen=lines_n)
        text = "".join(tail).strip()
        return text[-3500:] if text else "Лог-файл пуст."
    except OSError as e:
        return f"Ошибка чтения: {e}"


# ──────────────────────────── Экраны ────────────────────────────

def render_stats(period: str = "today", toast: str = "") -> tuple[str, InlineKeyboardMarkup]:
    stats = storage.get_stats(PERIOD_DAYS.get(period, 1), chart_days=7 if period in ("today", "7") else 14)
    t = stats["totals"]
    avg_s = f"{t['latency_ms'] / t['latency_n'] / 1000:.1f}s" if t["latency_n"] else "—"
    main_state = "🟢 работает" if _is_main_running() else "🔴 остановлен"
    kpi = (
        "<pre>"
        f"main.py   {main_state}\n"
        f"Запросов  {t['requests']:<5} Успех   {t['ok']}\n"
        f"Ошибок    {t['errors']:<5} Фото    {t['images']}\n"
        f"Отклик    {avg_s}"
        "</pre>"
    )
    body = f"{kpi}\n<b>Динамика</b>\n{_bar_chart(stats['series'])}"
    period_row = [_btn((f"• {lbl}" if p == period else lbl), f"st:{p}") for p, lbl in PERIODS]
    rows = [period_row, [_btn("🔄 Обновить", f"st:{period}")]]
    return _screen("📊", "ОБЗОР", dict(PERIODS).get(period, period), body, rows, toast=toast)


def render_senders(page: int = 0, toast: str = "") -> tuple[str, InlineKeyboardMarkup]:
    senders = sorted(storage.load_senders().items(), key=lambda kv: (kv[1]["note"] or kv[1]["email"]).lower())
    banned_n = len(storage.get_banned_set())
    actions = [_btn("➕ Добавить", "add"), _btn("🔎 Поиск", "search"), _btn(f"🚫 Бан-лист ({banned_n})", "bans:0")]

    if not senders:
        return _screen("👥", "АДРЕСА", "0", "<i>Список пуст.</i>", [actions], toast=toast)

    total_pages = max(1, (len(senders) + SENDERS_PAGE_SIZE - 1) // SENDERS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    rows: list[list[InlineKeyboardButton]] = [actions]
    for sid, item in senders[page * SENDERS_PAGE_SIZE:(page + 1) * SENDERS_PAGE_SIZE]:
        st = storage.get_sender_stats(item["email"])
        rows.append([_btn(f"👤 {item['note'] or item['email']}  ·  {st['requests']}", f"card:{sid}:0")])
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"list:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"list:{page + 1}"))
        rows.append(nav)
    return _screen("👥", "АДРЕСА", str(len(senders)), f"<i>Стр. {page + 1}/{total_pages}</i>", rows, toast=toast)


def render_sender_card(sid: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    item = storage.load_senders().get(sid)
    if not item:
        return _screen("👤", "КОНТАКТ", "удалён", "<i>Адрес не найден.</i>", [[_btn("◀️ К адресам", "list:0")]])
    email = item["email"]
    s = storage.get_sender_stats(email)
    history = list(reversed(storage.load_history().get(email, [])))
    total = len(history)
    body_lines = [
        f"<code>{html.escape(email)}</code>",
        f"<pre>Запросов {s['requests']:<4} OK {s['ok']}\nОшибок   {s['errors']:<4} Добавлен {_fmt_ts(item['added_at'])}</pre>",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    if total:
        for idx, e in enumerate(history[page * HISTORY_PAGE_SIZE:(page + 1) * HISTORY_PAGE_SIZE], page * HISTORY_PAGE_SIZE):
            em = STATUS_EMOJI.get(e.get("status", "ok"), "✅")
            body_lines.append(f"{em} <b>#{total - idx}</b> · {_fmt_ts(e.get('timestamp', ''))} — <i>{html.escape(_shorten(e.get('request', ''), 55))}</i>")
            rows.append([_btn(f"🔍 #{total - idx} · {_shorten(e.get('subject') or 'без темы', 25)}", f"ent:{sid}:{idx}")])
    rows.append([_btn("✏️ Подпись", f"edit:{sid}"), _btn("🚫 Забанить", f"ban_ask:{sid}"), _btn("🗑 Удалить", f"del:{sid}")])
    rows.append([_btn("◀️ К адресам", "list:0")])
    return _screen("👤", html.escape(item["note"] or email), "контакт", "\n".join(body_lines), rows)


def render_ban_list(page: int = 0, toast: str = "") -> tuple[str, InlineKeyboardMarkup]:
    banned = sorted(storage.get_banned_set())
    if not banned:
        return _screen("🚫", "БАН-ЛИСТ", "0", "<i>Заблокированных нет.</i>", [[_btn("◀️ К адресам", "list:0")]], toast=toast)
    total_pages = max(1, (len(banned) + BAN_PAGE_SIZE - 1) // BAN_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    rows = [
        [_btn(f"🔓 {e}", f"unban:{storage.sender_id(e)}"), _btn("✅ + довер.", f"unban_add:{storage.sender_id(e)}")]
        for e in banned[page * BAN_PAGE_SIZE:(page + 1) * BAN_PAGE_SIZE]
    ]
    rows.append([_btn("◀️ К адресам", "list:0")])
    return _screen("🚫", "БАН-ЛИСТ", str(len(banned)), "<i>Нажмите для разблокировки.</i>", rows, toast=toast)


def render_files(page: int = 0, only_data: bool = False, toast: str = "") -> tuple[str, InlineKeyboardMarkup]:
    files = _list_files(only_data=only_data)
    prefix = "data" if only_data else "files"
    title = "ФАЙЛЫ · DATA/" if only_data else "ФАЙЛЫ"
    rows: list[list[InlineKeyboardButton]] = []
    if not only_data:
        rows.append([_btn("🗃 data/ (данные и логи)", "data:0"), _btn("➕ Новый файл", "fnew")])
    else:
        rows.append([_btn("📁 Код проекта", "files:0")])

    total_pages = max(1, (len(files) + FILES_PAGE_SIZE - 1) // FILES_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    for p in files[page * FILES_PAGE_SIZE:(page + 1) * FILES_PAGE_SIZE]:
        rel = p.relative_to(BASE_DIR).as_posix()
        icon = "🧾" if p.suffix == ".log" else ("🗃" if only_data else ("🐍" if p.suffix == ".py" else "📄"))
        rows.append([_btn(f"{icon} {rel} · {_fmt_size(p.stat().st_size)}", f"fview:{rel}")])
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("⬅️", f"{prefix}:{page - 1}"))
        nav.append(_btn(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("➡️", f"{prefix}:{page + 1}"))
        rows.append(nav)
    rows.append([_btn("◀️ Система", "sys")])
    hint = "<i>Данные бота (можно скачивать и удалять).</i>" if only_data else "<i>bot.py скрыт и защищён.</i>"
    return _screen("🗃" if only_data else "📁", title, str(len(files)), hint, rows, toast=toast)


def render_file_card(rel_path: str) -> tuple[str, InlineKeyboardMarkup]:
    target = _resolve_target(rel_path)
    in_data = rel_path.replace("\\", "/").startswith("data/")
    back_cb = "data:0" if in_data else "files:0"
    if not target or not target.is_file():
        return _screen("📄", "ФАЙЛ", "ошибка", "<i>Файл защищён или не найден.</i>", [[_btn("◀️ Назад", back_cb)]])
    rel = target.relative_to(BASE_DIR).as_posix()
    st = target.stat()
    body = f"<pre>Размер  {_fmt_size(st.st_size)}\nИзменён {datetime.fromtimestamp(st.st_mtime):%d.%m.%Y %H:%M}</pre>"
    rows = [
        [_btn("👁 Смотреть", f"fcat:{rel}"), _btn("📥 Скачать", f"fget:{rel}")],
        [_btn("✏️ Обновить", f"fedit:{rel}"), _btn("🗑 Удалить", f"fdel:{rel}")],
        [_btn("◀️ Назад", back_cb)],
    ]
    return _screen("🗃" if in_data else "📄", html.escape(rel), "файл", body, rows)


def render_logs(toast: str = "") -> tuple[str, InlineKeyboardMarkup]:
    sz = _fmt_size(storage.LOG_FILE.stat().st_size) if storage.LOG_FILE.is_file() else "0 B"
    tail = _read_log_tail()
    rows = [
        [_btn("📥 Скачать app.log", "log_get"), _btn("🧹 Очистить", "log_clear")],
        [_btn("🔄 Обновить", "logs"), _btn("◀️ Система", "sys")],
    ]
    return _screen("🧾", "ЛОГИ", sz, f"<pre>{html.escape(tail)}</pre>", rows, toast=toast)


def render_system(toast: str = "") -> tuple[str, InlineKeyboardMarkup]:
    running = _is_main_running()
    pid_txt = f"PID {_main_proc.pid}" if running and _main_proc else "остановлен"
    main_btn = _btn("⏹ Остановить main.py", "main_stop") if running else _btn("▶️ Запустить main.py", "main_start")
    disk = shutil.disk_usage(BASE_DIR)
    body = (
        "<pre>"
        f"main.py  {'🟢 ' if running else '🔴 '}{pid_txt}\n"
        f"Uptime   {_fmt_uptime(time.time() - STARTED_AT)}\n"
        f"Диск     {_fmt_size(disk.free)} / {_fmt_size(disk.total)}"
        "</pre>"
    )
    rows = [
        [main_btn],
        [_btn("📁 Файлы", "files:0"), _btn("🧾 Логи", "logs")],
        [_btn("🧪 Тест Gemini", "ai_test"), _btn("📊 Экспорт CSV", "export_csv")],
        [_btn("🧹 Чистка >30д", "prune_ask"), _btn("💥 Сброс данных", "factory_ask")],
    ]
    return _screen("⚙️", "СИСТЕМА", "управление", body, rows, toast=toast)


# ──────────────────────────── Очередь новых отправителей ────────────────────────────

def _pending_watcher() -> None:
    while True:
        try:
            for token, email, subject in storage.pop_unnotified_pending():
                subj = html.escape(subject[:80]) if subject else "без темы"
                logger.info("pending_notify_sent email=%s token=%s", email, token)
                text, kb = _screen(
                    "✉️", "НОВЫЙ ОТПРАВИТЕЛЬ", "",
                    f"<code>{html.escape(email)}</code>\n<i>{subj}</i>",
                    [[_btn("✅ Принять", f"quickadd:{token}"), _btn("🚫 Отклонить", f"quickban:{token}")]],
                    with_dock=False,
                )
                sent = bot.send_message(OWNER_ID, text, reply_markup=kb)
                _track_msg(OWNER_ID, sent.message_id)
        except Exception:  # noqa: BLE001
            logger.exception("pending_watcher_error")
        time.sleep(PENDING_POLL_SEC)


# ──────────────────────────── Команды и ввод ────────────────────────────

@bot.message_handler(commands=["start", "menu", "help"], func=is_owner)
def cmd_start(m: Message) -> None:
    user_states.pop(m.from_user.id, None)
    tmp = bot.send_message(m.chat.id, "…", reply_markup=ReplyKeyboardRemove())
    _delete_msg(m.chat.id, tmp.message_id)
    _send_clean(m.chat.id, *render_stats("today"))


@bot.message_handler(func=_owner_in_state(ST_EMAIL), content_types=["text"])
def on_email(m: Message) -> None:
    parts = (m.text or "").strip().split(maxsplit=1)
    if not parts or not _email_ok(parts[0].lower()):
        _send_clean(m.chat.id, _screen("➕", "НОВЫЙ АДРЕС", "", "Пример: <code>user@mail.ru Имя</code>")[0], _kb_cancel("list:0"))
        return
    email, note = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
    user_states.pop(m.from_user.id, None)
    if note:
        storage.add_sender(email, note, added_by=m.from_user.id)
        logger.info("sender_added email=%s note=%r", email, note)
        _send_clean(m.chat.id, *render_senders(0, toast=f"Добавлен: <code>{html.escape(email)}</code>"))
    else:
        user_states[m.from_user.id] = {"state": ST_NOTE, "email": email}
        _send_clean(m.chat.id, _screen("✏️", "ПОДПИСЬ", email, "Пришлите имя или «-» без подписи.")[0], _kb_cancel("list:0"))


@bot.message_handler(func=_owner_in_state(ST_NOTE), content_types=["text"])
def on_note(m: Message) -> None:
    email = user_states.pop(m.from_user.id, {}).get("email", "")
    note = "" if (m.text or "").strip() == "-" else (m.text or "").strip()
    if email:
        storage.add_sender(email, note, added_by=m.from_user.id)
        logger.info("sender_added email=%s note=%r", email, note)
    _send_clean(m.chat.id, *render_senders(0))


@bot.message_handler(func=_owner_in_state(ST_EDIT_NOTE), content_types=["text"])
def on_edit_note(m: Message) -> None:
    sid = user_states.pop(m.from_user.id, {}).get("sid", "")
    note = "" if (m.text or "").strip() == "-" else (m.text or "").strip()
    if sid and storage.update_note(sid, note):
        _send_clean(m.chat.id, *render_sender_card(sid, 0))
    else:
        _send_clean(m.chat.id, *render_senders(0))


@bot.message_handler(func=_owner_in_state(ST_SEARCH), content_types=["text"])
def on_search(m: Message) -> None:
    user_states.pop(m.from_user.id, None)
    q = (m.text or "").strip().lower()
    rows = [
        [_btn(f"👤 {v['note'] or v['email']}", f"card:{sid}:0")]
        for sid, v in storage.load_senders().items()
        if q in v["email"].lower() or q in (v.get("note") or "").lower()
    ][:10]
    rows.append([_btn("◀️ К адресам", "list:0")])
    _send_clean(m.chat.id, *_screen("🔎", "ПОИСК", q, "<i>Результаты:</i>" if len(rows) > 1 else "<i>Ничего не найдено.</i>", rows))


@bot.message_handler(func=_owner_in_state(ST_WAIT_AI_TEST), content_types=["text"])
def on_ai_test(m: Message) -> None:
    user_states.pop(m.from_user.id, None)
    if gemini_mod is None:
        _send_clean(m.chat.id, *_screen("🧪", "GEMINI", "ошибка", "Модуль gemini.py не найден.", [[_btn("◀️ Система", "sys")]]))
        return
    t0 = time.monotonic()
    try:
        ans = gemini_mod.ask((m.text or "").strip(), [])
        ms = int((time.monotonic() - t0) * 1000)
        logger.info("gemini_test_ok latency_ms=%d", ms)
        _send_clean(m.chat.id, *_screen("🧪", "GEMINI", f"{ms} ms", html.escape(ans[:3000]), [[_btn("◀️ Система", "sys")]]))
    except Exception as e:  # noqa: BLE001
        logger.exception("gemini_test_failed")
        _send_clean(m.chat.id, *_screen("❌", "ОШИБКА GEMINI", "", f"<code>{html.escape(str(e))}</code>", [[_btn("◀️ Система", "sys")]]))


@bot.message_handler(func=_owner_in_state(ST_WAIT_NEW_FILE), content_types=["text"])
def on_new_file(m: Message) -> None:
    rel = (m.text or "").strip()
    if _resolve_target(rel) is None:
        user_states.pop(m.from_user.id, None)
        _send_clean(m.chat.id, *_screen("⛔", "ОШИБКА", "", "Недопустимое имя файла.", [[_btn("📁 К файлам", "files:0")]]))
        return
    user_states[m.from_user.id] = {"state": ST_WAIT_CODE, "target": rel}
    _send_clean(m.chat.id, _screen("➕", "НОВЫЙ ФАЙЛ", rel, "Пришлите содержимое текстом или файлом.")[0], _kb_cancel("files:0"))


@bot.message_handler(func=_owner_in_state(ST_WAIT_CODE), content_types=["text"])
def on_code(m: Message) -> None:
    rel = user_states.pop(m.from_user.id, {}).get("target", "")
    _apply_code(m.chat.id, rel, m.text or "")


@bot.message_handler(func=_owner_in_state(ST_WAIT_RESET), content_types=["text"])
def on_reset(m: Message) -> None:
    user_states.pop(m.from_user.id, None)
    if (m.text or "").strip().lower() == "удалить":
        storage.factory_reset()
        logger.warning("factory_reset_executed by=%d", m.from_user.id)
        _send_clean(m.chat.id, *render_stats("today", toast="Данные сброшены."))
    else:
        _send_clean(m.chat.id, *render_system(toast="Сброс отменён."))


@bot.message_handler(func=is_owner, content_types=["document"])
def on_doc(m: Message) -> None:
    doc = m.document
    if not doc or not doc.file_name:
        return
    rel = user_states.pop(m.from_user.id, {}).get("target") or (m.caption or "").strip() or doc.file_name
    raw = bot.download_file(bot.get_file(doc.file_id).file_path)
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        _send_clean(m.chat.id, *_screen("⛔", "ОШИБКА", "", "Нужен UTF-8.", [[_btn("📁 К файлам", "files:0")]]))
        return
    _apply_code(m.chat.id, rel, content)


# ──────────────────────────── Callback-кнопки ────────────────────────────

@bot.callback_query_handler(func=_cb("noop", exact=True))
def cb_noop(c: CallbackQuery) -> None:
    bot.answer_callback_query(c.id)


@bot.callback_query_handler(func=_cb("st:"))
def cb_st(c: CallbackQuery) -> None:
    user_states.pop(c.from_user.id, None)
    _edit(c, *render_stats(c.data.split(":", 1)[1]))


@bot.callback_query_handler(func=_cb("list:"))
def cb_list(c: CallbackQuery) -> None:
    user_states.pop(c.from_user.id, None)
    _edit(c, *render_senders(int(c.data.split(":", 1)[1])))


@bot.callback_query_handler(func=_cb("add", exact=True))
def cb_add(c: CallbackQuery) -> None:
    user_states[c.from_user.id] = {"state": ST_EMAIL}
    _edit(c, _screen("➕", "НОВЫЙ АДРЕС", "", "<code>user@mail.ru Имя</code>")[0], _kb_cancel("list:0"))


@bot.callback_query_handler(func=_cb("search", exact=True))
def cb_search(c: CallbackQuery) -> None:
    user_states[c.from_user.id] = {"state": ST_SEARCH}
    _edit(c, _screen("🔎", "ПОИСК", "", "Введите часть e-mail или подписи:")[0], _kb_cancel("list:0"))


@bot.callback_query_handler(func=_cb("card:"))
def cb_card(c: CallbackQuery) -> None:
    _, sid, page = c.data.split(":")
    _edit(c, *render_sender_card(sid, int(page)))


@bot.callback_query_handler(func=_cb("ent:"))
def cb_ent(c: CallbackQuery) -> None:
    _, sid, idx = c.data.split(":")
    item = storage.load_senders().get(sid)
    if not item:
        _edit(c, *render_senders(0))
        return
    history = list(reversed(storage.load_history().get(item["email"], [])))
    if 0 <= int(idx) < len(history):
        e = history[int(idx)]
        body = f"<b>Запрос</b>\n{html.escape((e.get('request') or '')[:1600])}\n\n<b>Ответ</b>\n{html.escape((e.get('response') or '')[:1600])}"
        _edit(c, *_screen("📄", "ЗАПИСЬ", _fmt_ts(e.get("timestamp", "")), body, [[_btn("◀️ Назад", f"card:{sid}:0")]]))
    else:
        bot.answer_callback_query(c.id, "Не найдена")


@bot.callback_query_handler(func=_cb("edit:"))
def cb_edit(c: CallbackQuery) -> None:
    sid = c.data.split(":", 1)[1]
    user_states[c.from_user.id] = {"state": ST_EDIT_NOTE, "sid": sid}
    _edit(c, _screen("✏️", "ПОДПИСЬ", "", "Введите новое имя или «-» для сброса:")[0], _kb_cancel(f"card:{sid}:0"))


@bot.callback_query_handler(func=_cb("del:"))
def cb_del_ask(c: CallbackQuery) -> None:
    sid = c.data.split(":", 1)[1]
    item = storage.load_senders().get(sid)
    if not item:
        return
    _edit(c, *_screen("🗑", "УДАЛИТЬ", "", f"<code>{html.escape(item['email'])}</code>", [[_btn("✅ Удалить", f"del_yes:{sid}"), _btn("↩️ Отмена", f"card:{sid}:0")]]))


@bot.callback_query_handler(func=_cb("del_yes:"))
def cb_del_yes(c: CallbackQuery) -> None:
    removed = storage.remove_sender(c.data.split(":", 1)[1])
    if removed:
        storage.forget_notified(removed)
        logger.info("sender_removed email=%s", removed)
    _edit(c, *render_senders(0, toast=f"Удалён: <code>{html.escape(removed or '')}</code>"), answer_text="Удалён")


@bot.callback_query_handler(func=_cb("ban_ask:"))
def cb_ban_ask(c: CallbackQuery) -> None:
    sid = c.data.split(":", 1)[1]
    item = storage.load_senders().get(sid)
    if not item:
        return
    _edit(c, *_screen("🚫", "ЗАБАНИТЬ", "", f"<code>{html.escape(item['email'])}</code>", [[_btn("🚫 Забанить", f"ban_yes:{sid}"), _btn("↩️ Отмена", f"card:{sid}:0")]]))


@bot.callback_query_handler(func=_cb("ban_yes:"))
def cb_ban_yes(c: CallbackQuery) -> None:
    sid = c.data.split(":", 1)[1]
    item = storage.load_senders().get(sid)
    if item:
        storage.remove_sender(sid)
        storage.ban_sender(item["email"], "Заблокирован из карточки")
        storage.forget_notified(item["email"])
        logger.info("sender_banned email=%s", item["email"])
    _edit(c, *render_senders(0, toast="Адрес забанен."), answer_text="Забанен")


@bot.callback_query_handler(func=_cb("bans:"))
def cb_bans(c: CallbackQuery) -> None:
    _edit(c, *render_ban_list(int(c.data.split(":", 1)[1])))


@bot.callback_query_handler(func=_cb("unban:"))
def cb_unban(c: CallbackQuery) -> None:
    sid = c.data.split(":", 1)[1]
    target = next((e for e in storage.get_banned_set() if storage.sender_id(e) == sid), None)
    if target:
        storage.unban_sender(target)
        logger.info("sender_unbanned email=%s", target)
    _edit(c, *render_ban_list(0, toast="Разблокирован."), answer_text="OK")


@bot.callback_query_handler(func=_cb("unban_add:"))
def cb_unban_add(c: CallbackQuery) -> None:
    sid = c.data.split(":", 1)[1]
    target = next((e for e in storage.get_banned_set() if storage.sender_id(e) == sid), None)
    if target:
        storage.unban_sender(target)
        storage.add_sender(target, "", added_by=c.from_user.id)
        logger.info("sender_unbanned_and_added email=%s", target)
    _edit(c, *render_ban_list(0, toast="Возвращён в доверенные."), answer_text="OK")


@bot.callback_query_handler(func=_cb("sys", exact=True))
def cb_sys(c: CallbackQuery) -> None:
    user_states.pop(c.from_user.id, None)
    _edit(c, *render_system())


@bot.callback_query_handler(func=_cb("main_start", exact=True))
def cb_main_start(c: CallbackQuery) -> None:
    _, msg = _start_main()
    _edit(c, *render_system(toast=msg), answer_text=msg)


@bot.callback_query_handler(func=_cb("main_stop", exact=True))
def cb_main_stop(c: CallbackQuery) -> None:
    _, msg = _stop_main()
    _edit(c, *render_system(toast=msg), answer_text=msg)


@bot.callback_query_handler(func=_cb("logs", exact=True))
def cb_logs(c: CallbackQuery) -> None:
    _edit(c, *render_logs())


@bot.callback_query_handler(func=_cb("log_get", exact=True))
def cb_log_get(c: CallbackQuery) -> None:
    if storage.LOG_FILE.is_file() and storage.LOG_FILE.stat().st_size > 0:
        with storage.LOG_FILE.open("rb") as f:
            bot.send_document(c.message.chat.id, f, caption="🧾 data/app.log")
        bot.answer_callback_query(c.id, "Отправлено")
    else:
        bot.answer_callback_query(c.id, "Лог пуст", show_alert=True)


@bot.callback_query_handler(func=_cb("log_clear", exact=True))
def cb_log_clear(c: CallbackQuery) -> None:
    storage.LOG_FILE.write_text("", encoding="utf-8")
    logger.info("log_cleared by=%d", c.from_user.id)
    _edit(c, *render_logs(toast="Лог очищен."), answer_text="Очищено")


@bot.callback_query_handler(func=_cb("files:"))
def cb_files(c: CallbackQuery) -> None:
    _edit(c, *render_files(int(c.data.split(":", 1)[1]), only_data=False))


@bot.callback_query_handler(func=_cb("data:"))
def cb_data(c: CallbackQuery) -> None:
    _edit(c, *render_files(int(c.data.split(":", 1)[1]), only_data=True))


@bot.callback_query_handler(func=_cb("fview:"))
def cb_fview(c: CallbackQuery) -> None:
    _edit(c, *render_file_card(c.data.split(":", 1)[1]))


@bot.callback_query_handler(func=_cb("fcat:"))
def cb_fcat(c: CallbackQuery) -> None:
    rel = c.data.split(":", 1)[1]
    t = _resolve_target(rel)
    if not t or not t.is_file():
        bot.answer_callback_query(c.id, "Недоступно", show_alert=True)
        return
    snippet = t.read_text(encoding="utf-8", errors="replace")[:CODE_PREVIEW_LIMIT]
    _edit(c, *_screen("👁", html.escape(rel), "", f"<pre><code>{html.escape(snippet)}</code></pre>", [[_btn("◀️ Назад", f"fview:{rel}")]]))


@bot.callback_query_handler(func=_cb("fget:"))
def cb_fget(c: CallbackQuery) -> None:
    rel = c.data.split(":", 1)[1]
    t = _resolve_target(rel)
    if t and t.is_file():
        with t.open("rb") as f:
            bot.send_document(c.message.chat.id, f, caption=rel)
    bot.answer_callback_query(c.id)


@bot.callback_query_handler(func=_cb("fedit:"))
def cb_fedit(c: CallbackQuery) -> None:
    rel = c.data.split(":", 1)[1]
    user_states[c.from_user.id] = {"state": ST_WAIT_CODE, "target": rel}
    _edit(c, _screen("✏️", "ОБНОВИТЬ", rel, "Пришлите новый код текстом или файлом.")[0], _kb_cancel(f"fview:{rel}"))


@bot.callback_query_handler(func=_cb("fnew", exact=True))
def cb_fnew(c: CallbackQuery) -> None:
    user_states[c.from_user.id] = {"state": ST_WAIT_NEW_FILE}
    _edit(c, _screen("➕", "НОВЫЙ ФАЙЛ", "", "Введите имя файла:")[0], _kb_cancel("files:0"))


@bot.callback_query_handler(func=_cb("fdel:"))
def cb_fdel(c: CallbackQuery) -> None:
    rel = c.data.split(":", 1)[1]
    in_data = rel.replace("\\", "/").startswith("data/")
    _edit(c, *_screen("🗑", "УДАЛИТЬ", rel, "Файл будет удалён без бэкапа.", [[_btn("✅ Удалить", f"fdel_yes:{rel}"), _btn("↩️ Отмена", f"fview:{rel}")]]))


@bot.callback_query_handler(func=_cb("fdel_yes:"))
def cb_fdel_yes(c: CallbackQuery) -> None:
    rel = c.data.split(":", 1)[1]
    in_data = rel.replace("\\", "/").startswith("data/")
    t = _resolve_target(rel)
    if t and t.is_file():
        try:
            t.unlink()
            logger.info("file_deleted path=%s", rel)
            toast = f"Удалён: <code>{html.escape(rel)}</code>"
        except OSError as e:
            logger.exception("file_delete_failed path=%s", rel)
            toast = f"Ошибка: <code>{html.escape(str(e))}</code>"
    else:
        toast = "Файл не найден или защищён."
    _edit(c, *render_files(0, only_data=in_data, toast=toast))


@bot.callback_query_handler(func=_cb("ai_test", exact=True))
def cb_ai_test(c: CallbackQuery) -> None:
    user_states[c.from_user.id] = {"state": ST_WAIT_AI_TEST}
    _edit(c, _screen("🧪", "ТЕСТ GEMINI", "", "Отправьте короткий запрос:")[0], _kb_cancel("sys"))


@bot.callback_query_handler(func=_cb("export_csv", exact=True))
def cb_csv(c: CallbackQuery) -> None:
    sbuf = io.StringIO()
    w = csv.writer(sbuf)
    w.writerow(["timestamp", "sender", "status", "latency_ms", "subject", "request", "response"])
    for email, entries in storage.load_history().items():
        for e in entries:
            w.writerow([e.get("timestamp", ""), email, e.get("status", ""), e.get("latency_ms", 0), e.get("subject", ""), e.get("request", ""), e.get("response", "")])
    bot.send_document(c.message.chat.id, (f"history_{datetime.now():%Y%m%d_%H%M}.csv", io.BytesIO(sbuf.getvalue().encode("utf-8-sig"))))
    bot.answer_callback_query(c.id, "Готово")


@bot.callback_query_handler(func=_cb("prune_ask", exact=True))
def cb_prune_ask(c: CallbackQuery) -> None:
    _edit(c, *_screen("🧹", "ЧИСТКА", ">30 дн", "Удалить историю старше 30 дней?", [[_btn("✅ Очистить", "prune_yes"), _btn("↩️ Отмена", "sys")]]))


@bot.callback_query_handler(func=_cb("prune_yes", exact=True))
def cb_prune_yes(c: CallbackQuery) -> None:
    n = storage.prune_history(30)
    logger.info("history_pruned count=%d", n)
    _edit(c, *render_system(toast=f"Удалено записей: {n}"))


@bot.callback_query_handler(func=_cb("factory_ask", exact=True))
def cb_factory(c: CallbackQuery) -> None:
    user_states[c.from_user.id] = {"state": ST_WAIT_RESET}
    _edit(c, _screen("💥", "СБРОС ДАННЫХ", "", "Введите <code>удалить</code> для подтверждения.")[0], _kb_cancel("sys"))


@bot.callback_query_handler(func=_cb("quickadd:"))
def cb_quickadd(c: CallbackQuery) -> None:
    token = c.data.split(":", 1)[1]
    info = storage.get_pending_add_info(token)
    if info and info.get("email"):
        storage.add_sender(info["email"], "", added_by=c.from_user.id)
        storage.clear_pending_add(token)
        logger.info("sender_quick_added email=%s", info["email"])
        _edit(c, *render_senders(0, toast=f"Добавлен: <code>{html.escape(info['email'])}</code>"), answer_text="Добавлен")
        return
    bot.answer_callback_query(c.id, "Запрос устарел", show_alert=True)


@bot.callback_query_handler(func=_cb("quickban:"))
def cb_quickban(c: CallbackQuery) -> None:
    token = c.data.split(":", 1)[1]
    info = storage.get_pending_add_info(token)
    if info and info.get("email"):
        storage.ban_sender(info["email"], "Отклонён владельцем")
        storage.enqueue_pending_reject(info["email"], info.get("subject", ""))
        storage.clear_pending_add(token)
        logger.info("sender_quick_banned email=%s", info["email"])
        _edit(c, *_screen("🚫", "ЗАБЛОКИРОВАН", "", f"<code>{html.escape(info['email'])}</code>\n<i>Письмо об отказе в очереди.</i>", [[_btn("OK", "st:today")]]))
        return
    bot.answer_callback_query(c.id, "Запрос устарел", show_alert=True)


@bot.message_handler(func=lambda m: True)
def deny_msg(m: Message) -> None:
    bot.send_message(m.chat.id, "⛔ Доступ ограничен.")


def main() -> None:
    bot.delete_webhook(drop_pending_updates=True)
    _start_main()
    threading.Thread(target=_pending_watcher, daemon=True).start()
    logger.info("bot_started owner_id=%s", OWNER_ID)
    print("Сервер запущен", flush=True)
    try:
        bot.infinity_polling(logger_level=logging.ERROR)
    except KeyboardInterrupt:
        logger.info("bot_stopped_by_keyboard")
    finally:
        _stop_main()


if __name__ == "__main__":
    main()