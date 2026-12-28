"""
storage.py — единое файловое хранилище Email Tunnel (папка data/).

Хранит:
  • senders.json        — доверенные отправители и подписи;
  • banned.json         — чёрный список адресов;
  • history.json        — история запросов и ответов;
  • stats.json          — суточная и общая статистика;
  • notified.json       — адреса, о которых уже отправлялось уведомление;
  • pending_add.json    — очередь новых отправителей (main.py -> bot.py);
  • pending_reject.json — очередь писем об отказе (bot.py -> main.py).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

SENDERS_FILE = DATA_DIR / "senders.json"
BANNED_FILE = DATA_DIR / "banned.json"
HISTORY_FILE = DATA_DIR / "history.json"
STATS_FILE = DATA_DIR / "stats.json"
_NOTIFIED_FILE = DATA_DIR / "notified.json"
_PENDING_ADD = DATA_DIR / "pending_add.json"
_PENDING_REJECT = DATA_DIR / "pending_reject.json"
_LOCK_FILE = DATA_DIR / ".storage.lock"
LOG_FILE = DATA_DIR / "app.log"

MAX_HISTORY_PER_SENDER = 200
_thread_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sender_id(email: str) -> str:
    return hashlib.sha1(email.lower().strip().encode("utf-8")).hexdigest()[:10]


@contextmanager
def _locked(timeout: float = 5.0) -> Iterator[None]:
    """Потоковая + межпроцессная блокировка для безопасной работы main.py и bot.py."""
    with _thread_lock:
        deadline = time.monotonic() + timeout
        fd: int | None = None
        while fd is None:
            try:
                fd = os.open(str(_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            except FileExistsError:
                if time.monotonic() >= deadline:
                    try:
                        os.unlink(str(_LOCK_FILE))
                    except OSError:
                        pass
                    continue
                time.sleep(0.05)
        try:
            yield
        finally:
            os.close(fd)
            try:
                os.unlink(str(_LOCK_FILE))
            except OSError:
                pass


def _read(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write(path: Path, data: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _mutate(path: Path, default: Any, fn: Callable[[Any], None]) -> Any:
    with _locked():
        data = _read(path, default)
        fn(data)
        _write(path, data)
        return data


# ──────────────────────────── Доверенные отправители ────────────────────────────

def load_senders() -> dict[str, dict[str, Any]]:
    with _locked():
        return _read(SENDERS_FILE, {})


def get_allowed_senders_set() -> set[str]:
    return {item["email"].lower().strip() for item in load_senders().values() if item.get("email")}


def get_note(email: str) -> str:
    item = load_senders().get(sender_id(email))
    return (item.get("note") or "") if item else ""


def add_sender(email: str, note: str = "", added_by: int = 0) -> bool:
    email_norm = email.lower().strip()
    sid = sender_id(email_norm)
    added = False

    def fn(data: dict[str, Any]) -> None:
        nonlocal added
        if sid in data:
            return
        data[sid] = {
            "email": email_norm,
            "note": (note or "").strip(),
            "added_at": now_iso(),
            "added_by": added_by,
        }
        added = True

    _mutate(SENDERS_FILE, {}, fn)
    return added


def remove_sender(sid: str) -> str | None:
    removed: str | None = None

    def fn(data: dict[str, Any]) -> None:
        nonlocal removed
        item = data.pop(sid, None)
        if item:
            removed = item["email"]

    _mutate(SENDERS_FILE, {}, fn)
    return removed


def update_note(sid: str, note: str) -> bool:
    updated = False

    def fn(data: dict[str, Any]) -> None:
        nonlocal updated
        if sid in data:
            data[sid]["note"] = (note or "").strip()
            updated = True

    _mutate(SENDERS_FILE, {}, fn)
    return updated


# ──────────────────────────── Бан-лист ────────────────────────────

def load_banned() -> dict[str, dict[str, Any]]:
    with _locked():
        return _read(BANNED_FILE, {})


def get_banned_set() -> set[str]:
    return {e.lower().strip() for e in load_banned().keys()}


def is_banned(email: str) -> bool:
    return email.lower().strip() in get_banned_set()


def ban_sender(email: str, reason: str = "") -> None:
    email_norm = email.lower().strip()

    def fn(data: dict[str, Any]) -> None:
        data[email_norm] = {"reason": (reason or "").strip(), "ts": now_iso()}

    _mutate(BANNED_FILE, {}, fn)


def unban_sender(email: str) -> bool:
    email_norm = email.lower().strip()
    removed = False

    def fn(data: dict[str, Any]) -> None:
        nonlocal removed
        if email_norm in data:
            del data[email_norm]
            removed = True

    _mutate(BANNED_FILE, {}, fn)
    return removed


# ──────────────────────────── История запросов ────────────────────────────

def load_history() -> dict[str, list[dict[str, Any]]]:
    with _locked():
        return _read(HISTORY_FILE, {})


def log_request(
    sender: str,
    subject: str,
    request_text: str,
    response_text: str,
    *,
    status: str = "ok",
    latency_ms: int = 0,
) -> None:
    email_norm = sender.lower().strip()

    def fn(data: dict[str, list[dict[str, Any]]]) -> None:
        entries = data.setdefault(email_norm, [])
        entries.append({
            "timestamp": now_iso(),
            "subject": (subject or "")[:200],
            "request": request_text or "",
            "response": response_text or "",
            "status": status,
            "latency_ms": latency_ms,
        })
        if len(entries) > MAX_HISTORY_PER_SENDER:
            del entries[:-MAX_HISTORY_PER_SENDER]

    _mutate(HISTORY_FILE, {}, fn)


def prune_history(days: int = 30) -> int:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    removed = 0

    def fn(data: dict[str, list[dict[str, Any]]]) -> None:
        nonlocal removed
        for email in list(data.keys()):
            old_list = data[email]
            new_list = [e for e in old_list if e.get("timestamp", "") >= cutoff]
            removed += len(old_list) - len(new_list)
            if new_list:
                data[email] = new_list
            else:
                del data[email]

    _mutate(HISTORY_FILE, {}, fn)
    return removed


# ──────────────────────────── Статистика ────────────────────────────

def _empty_bucket() -> dict[str, int]:
    return {"requests": 0, "ok": 0, "errors": 0, "images": 0, "latency_ms": 0, "latency_n": 0}


def record_stat(sender: str, status: str, *, images: int = 0, latency_ms: int = 0) -> None:
    email_norm = sender.lower().strip()
    today_key = date.today().isoformat()
    hour = datetime.now().hour

    def fn(data: dict[str, Any]) -> None:
        days = data.setdefault("days", {})
        day = days.setdefault(today_key, {"totals": _empty_bucket(), "by_sender": {}, "hours": [0] * 24})
        senders = data.setdefault("senders", {})
        s_bucket = senders.setdefault(email_norm, {**_empty_bucket(), "last_seen": ""})

        def _apply(b: dict[str, Any]) -> None:
            b["requests"] = b.get("requests", 0) + 1
            if status == "ok":
                b["ok"] = b.get("ok", 0) + 1
            elif status == "error":
                b["errors"] = b.get("errors", 0) + 1
            if images:
                b["images"] = b.get("images", 0) + images
            if latency_ms > 0:
                b["latency_ms"] = b.get("latency_ms", 0) + latency_ms
                b["latency_n"] = b.get("latency_n", 0) + 1

        _apply(day["totals"])
        _apply(s_bucket)
        by_sender = day.setdefault("by_sender", {})
        by_sender[email_norm] = by_sender.get(email_norm, 0) + 1
        hours = day.setdefault("hours", [0] * 24)
        hours[hour] = hours[hour] + 1
        s_bucket["last_seen"] = now_iso()

    _mutate(STATS_FILE, {}, fn)


def get_sender_stats(email: str) -> dict[str, Any]:
    with _locked():
        data = _read(STATS_FILE, {})
    return data.get("senders", {}).get(email.lower().strip(), {**_empty_bucket(), "last_seen": ""})


def get_stats(days: int | None = None, chart_days: int = 7) -> dict[str, Any]:
    with _locked():
        data = _read(STATS_FILE, {})
    all_days: dict[str, Any] = data.get("days", {})
    today = date.today()
    cutoff = (today - timedelta(days=days - 1)).isoformat() if days else ""

    totals = _empty_bucket()
    by_sender: dict[str, int] = {}
    hours = [0] * 24

    for day_key, info in all_days.items():
        if cutoff and day_key < cutoff:
            continue
        dt = info.get("totals", {})
        for k in totals:
            totals[k] += dt.get(k, 0)
        for email, n in info.get("by_sender", {}).items():
            by_sender[email] = by_sender.get(email, 0) + n
        dh = info.get("hours", [0] * 24)
        for h in range(24):
            hours[h] += dh[h] if h < len(dh) else 0

    series = [
        ((today - timedelta(days=i)).isoformat(), all_days.get((today - timedelta(days=i)).isoformat(), {}).get("totals", {}).get("requests", 0))
        for i in range(chart_days - 1, -1, -1)
    ]
    return {"totals": totals, "by_sender": by_sender, "hours": hours, "series": series}


# ──────────────────────────── Очереди уведомлений и отказов ────────────────────────────

def was_notified_unknown(email: str) -> bool:
    with _locked():
        return email.lower().strip() in _read(_NOTIFIED_FILE, {})


def mark_notified_unknown(email: str) -> None:
    def fn(data: dict[str, Any]) -> None:
        data[email.lower().strip()] = now_iso()

    _mutate(_NOTIFIED_FILE, {}, fn)


def forget_notified(email: str) -> None:
    def fn(data: dict[str, Any]) -> None:
        data.pop(email.lower().strip(), None)

    _mutate(_NOTIFIED_FILE, {}, fn)


def enqueue_pending_add(arg1: str, arg2: str = "", arg3: str = "") -> str:
    if "@" in arg1:
        token, email, subject = secrets.token_hex(6), arg1, arg2
    else:
        token, email, subject = arg1, arg2, arg3

    def fn(data: dict[str, Any]) -> None:
        data[token] = {
            "email": email.lower().strip(),
            "subject": (subject or "")[:100],
            "ts": now_iso(),
            "notified": False,
        }
        cutoff = (datetime.now() - timedelta(hours=24)).isoformat()
        for old in [t for t, v in data.items() if isinstance(v, dict) and v.get("ts", "") < cutoff]:
            del data[old]

    _mutate(_PENDING_ADD, {}, fn)
    return token


def pop_unnotified_pending() -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []

    def fn(data: dict[str, Any]) -> None:
        for token, info in data.items():
            if isinstance(info, dict) and not info.get("notified"):
                info["notified"] = True
                out.append((token, info["email"], info.get("subject", "")))

    _mutate(_PENDING_ADD, {}, fn)
    return out


def get_pending_add_info(token: str) -> dict[str, Any] | None:
    with _locked():
        data = _read(_PENDING_ADD, {})
    item = data.get(token)
    return item if isinstance(item, dict) else None


def clear_pending_add(token: str) -> None:
    def fn(data: dict[str, Any]) -> None:
        data.pop(token, None)

    _mutate(_PENDING_ADD, {}, fn)


def enqueue_pending_reject(email: str, subject: str = "") -> None:
    def fn(data: list[dict[str, Any]]) -> None:
        data.append({"email": email.lower().strip(), "subject": (subject or "")[:100], "ts": now_iso()})

    _mutate(_PENDING_REJECT, [], fn)


def pop_pending_rejects() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def fn(data: list[dict[str, Any]]) -> None:
        nonlocal out
        out = list(data)
        data.clear()

    _mutate(_PENDING_REJECT, [], fn)
    return out


def factory_reset() -> None:
    with _locked():
        for path in (SENDERS_FILE, BANNED_FILE, HISTORY_FILE, STATS_FILE, _NOTIFIED_FILE, _PENDING_ADD):
            _write(path, {})
        _write(_PENDING_REJECT, [])