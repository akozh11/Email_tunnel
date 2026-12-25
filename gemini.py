"""
gemini.py — простая обёртка над Google Gemini API.

Использование:
    from gemini import ask

    answer = ask("Сколько будет 2 + 2?")
    answer = ask("Кратко перескажи документ", files=["report.pdf"])
    answer = ask("Опиши фото", files=["photo.jpg"])
"""

from __future__ import annotations

import logging
import mimetypes
import re
import time
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

from settings import GEMINI_API_KEY

logger = logging.getLogger("gemini")

MODEL = "gemini-3.5-flash-lite"
MAX_PROMPT_CHARS = 8000
MAX_OUTPUT_TOKENS = 1024

_SYSTEM_PROMPT = (
    "Отвечай кратко и по делу обычным текстом без LaTeX. "
    "Формулы пиши в строку Unicode-символами: x², √2, a/b, ≤, ≠, π."
)

_client = genai.Client(api_key=GEMINI_API_KEY)


class GeminiError(Exception):
    """Ошибка при обращении к Gemini."""


class GeminiBlocked(GeminiError):
    """Запрос или ответ заблокирован фильтрами безопасности."""


# ─────────────────────────── Анти-LaTeX ───────────────────────────

_REPLACEMENTS: list[tuple[str, str]] = [
    (r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)"),
    (r"\\dfrac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)"),
    (r"\\tfrac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)"),
    (r"\\sqrt\{([^{}]+)\}", r"√(\1)"),
    (r"\\(?:cdot|times)", "·"),
    (r"\\div", "÷"),
    (r"\\pm", "±"),
    (r"\\(?:leq|le)\b", "≤"),
    (r"\\(?:geq|ge)\b", "≥"),
    (r"\\(?:neq|ne)\b", "≠"),
    (r"\\approx", "≈"),
    (r"\\equiv", "≡"),
    (r"\\infty", "∞"),
    (r"\\(?:rightarrow|to)\b", "→"),
    (r"\\leftarrow", "←"),
    (r"\\Rightarrow", "⇒"),
    (r"\\sum", "∑"),
    (r"\\prod", "∏"),
    (r"\\int", "∫"),
    (r"\\partial", "∂"),
    (r"\\alpha", "α"), (r"\\beta", "β"), (r"\\gamma", "γ"), (r"\\delta", "δ"),
    (r"\\epsilon", "ε"), (r"\\theta", "θ"), (r"\\lambda", "λ"), (r"\\mu", "μ"),
    (r"\\pi", "π"), (r"\\sigma", "σ"), (r"\\phi", "φ"), (r"\\omega", "ω"),
    (r"\\Delta", "Δ"), (r"\\Sigma", "Σ"), (r"\\Omega", "Ω"),
    (r"\\(?:text|mathrm|mathbf|mathit|textbf|textit)\{([^{}]*)\}", r"\1"),
    (r"\\(?:left|right|quad|qquad|,|;|:|!)\b", " "),
]

_SUP = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")
_SUB = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")

def _to_sup(m: re.Match[str]) -> str:
    return m.group(1).translate(_SUP)


def _to_sub(m: re.Match[str]) -> str:
    return m.group(1).translate(_SUB)


def _clean_match(m: re.Match[str]) -> str:
    return _clean_math(m.group(1))

def _clean_math(expr: str) -> str:
    for pattern, repl in _REPLACEMENTS:
        expr = re.sub(pattern, repl, expr)
    expr = re.sub(r"\^\{([0-9+\-=()]+)}", _to_sup, expr)
    expr = re.sub(r"\^([0-9+\-])", _to_sup, expr)
    expr = re.sub(r"_\{([0-9+\-=()]+)}", _to_sub, expr)
    expr = re.sub(r"_([0-9+\-])", _to_sub, expr)
    expr = expr.replace("{", "").replace("}", "")
    return re.sub(r"[ \t]{2,}", " ", expr).strip()


def latex_to_text(text: str) -> str:
    """Убирает LaTeX-разметку, не трогая блоки кода."""
    if not text or ("\\" not in text and "$" not in text):
        return text

    code_blocks: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        code_blocks.append(m.group(0))
        return f"\x00{len(code_blocks) - 1}\x00"

    def _restore(m: re.Match[str]) -> str:
        return code_blocks[int(m.group(1))]

    text = re.sub(r"```.*?```|`[^`\n]*`", _stash, text, flags=re.S)
    text = re.sub(r"\$\$(.+?)\$\$", _clean_match, text, flags=re.S)
    text = re.sub(r"\\\[(.+?)\\]", _clean_match, text, flags=re.S)
    text = re.sub(r"\\\((.+?)\\\)", _clean_match, text, flags=re.S)
    text = re.sub(r"(?<!\\)\$([^$\n]+?)(?<!\\)\$", _clean_match, text)
    if "\\" in text:
        text = _clean_math(text)

    text = re.sub(r"\x00(\d+)\x00", _restore, text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ─────────────────────────── Оптимизация и файлы ───────────────────────────

def _optimize_prompt(prompt: str, max_chars: int = MAX_PROMPT_CHARS) -> str:
    """Сжимает лишние пробелы/переносы и ограничивает длину для экономии токенов."""
    cleaned = re.sub(r"[ \t]+", " ", (prompt or "").strip())
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned[:max_chars]


def _to_part(item: str | Path | dict[str, Any]) -> types.Part:
    """Превращает путь к файлу или словарь {'data', 'mime_type'} в Part для Gemini."""
    if isinstance(item, dict):
        return types.Part.from_bytes(
            data=item["data"],
            mime_type=item.get("mime_type") or "application/octet-stream",
        )

    path = Path(item)
    if not path.is_file():
        raise GeminiError(f"Файл не найден: {path}")

    mime_type, _ = mimetypes.guess_type(path.name)
    return types.Part.from_bytes(
        data=path.read_bytes(),
        mime_type=mime_type or "application/octet-stream",
    )


# ─────────────────────────── Основная функция ───────────────────────────

def ask(
    prompt: str,
    files: list[str | Path | dict[str, Any]] | None = None,
    *,
    model: str = MODEL,
    max_tokens: int = MAX_OUTPUT_TOKENS,
    retries: int = 3,
    delay: int = 4,
) -> str:
    """На вход — промпт (и опционально файлы/картинки), на выход — чистый ответ без LaTeX."""
    text = _optimize_prompt(prompt)
    if not text and files:
        text = "Проанализируй прикреплённые файлы."

    contents: list[Any] = [text]
    for item in (files or []):
        contents.append(_to_part(item))

    config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_PROMPT,
        max_output_tokens=max_tokens,
    )

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = _client.models.generate_content(model=model, contents=contents, config=config)
        except Exception as e:  # noqa: BLE001
            last_error = e
            if any(code in str(e) for code in ("429", "503", "UNAVAILABLE", "RESOURCE_EXHAUSTED")):
                logger.warning("Gemini перегружен, попытка %d/%d", attempt, retries)
                if attempt < retries:
                    time.sleep(delay)
                continue
            break

        out = getattr(response, "text", None)
        if out:
            return latex_to_text(out.strip())

        feedback = getattr(response, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise GeminiBlocked(f"prompt blocked: {feedback.block_reason}")
        raise GeminiError("Gemini вернул пустой ответ")

    raise GeminiError(f"Ошибка Gemini после {retries} попыток: {last_error}")


# Алиас для обратной совместимости с main.py
ask_gemini = ask