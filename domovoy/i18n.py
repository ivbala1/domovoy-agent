"""Язык сообщений Домового: исходник русский, перевод из каталога.

Строки, которые видит человек в Telegram, в дневнике или читает модель, пишутся
в коде по-русски и оборачиваются в `_()`: msgid это сам русский текст. Язык
по умолчанию русский, и текст возвращается как есть; при другом DOMOVOY_LANG
берётся перевод из `locales/<язык>.json`, которого с 28.11.2026 нет (английский
словарь удалён, решение Ивана): остаётся русский текст.
Переменной нет в окружении процесса (команда дневника из рана бота, до загрузки
.env), язык берётся из .env Домового.

Правила для кода:
- подстановки только именованные и только через `.format()` после `_()`:
  `_("Работаю {n} мин").format(n=n)`; f-строку в `_()` не класть, иначе msgid
  каждый раз новый и перевода нет;
- на уровне модуля `_()` не звать: язык читается из окружения, а .env
  загружается позже импорта. Константу помечать `N_()` (для сборщика
  каталога), переводить `_()` там, где её показывают;
- журнал, исключения для журнала, регулярные выражения, callback_data и имена
  файлов не переводятся.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

LANG_ENV = "DOMOVOY_LANG"
DEFAULT_LANG = "ru"
SOURCE_LANG = "ru"
LOCALES_DIR = Path(__file__).resolve().parent / "locales"
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

# Явный язык поверх окружения (тесты, разовые утилиты). None значит окружение.
_override: str | None = None


def env_file_value(key: str, path: Path | None = None) -> str:
    """Значение ключа из .env Домового без правки окружения (нужно раньше
    load_env(): язык, пояс). Нет файла, ключа, прав или битая кодировка: пусто."""
    try:
        from dotenv import dotenv_values
        return dotenv_values(ENV_FILE if path is None else path).get(key) or ""
    except (ImportError, OSError, ValueError):
        return ""


@lru_cache(maxsize=1)
def _env_file_language() -> str:
    """DOMOVOY_LANG из .env Домового; нет файла или ключа, пусто."""
    return env_file_value(LANG_ENV)


def language() -> str:
    """Текущий язык: явный, иначе DOMOVOY_LANG из окружения (если
    переменная задана, даже пустой), иначе из .env Домового, иначе русский."""
    if _override:
        return _override
    value = os.environ.get(LANG_ENV)
    if value is None:
        value = _env_file_language()
    return value.strip().lower() or DEFAULT_LANG


def set_language(lang: str | None) -> None:
    """Задать язык явно; None возвращает выбор окружению."""
    global _override
    _override = lang.strip().lower() if lang and lang.strip() else None


@lru_cache(maxsize=None)
def catalog(lang: str) -> dict[str, str]:
    """Каталог перевода языка; нет файла или он битый, каталог пустой."""
    path = LOCALES_DIR / f"{lang}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(k, str) and isinstance(v, str) and v}


def _(msgid: str) -> str:
    """Перевод строки на текущий язык; без перевода исходный русский текст."""
    lang = language()
    if lang == SOURCE_LANG:
        return msgid
    return catalog(lang).get(msgid, msgid)


def N_(msgid: str) -> str:
    """Пометка строки для каталога без перевода (константы уровня модуля)."""
    return msgid


