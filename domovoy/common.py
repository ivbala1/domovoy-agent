"""Общее для пробуждений, сторожа и синхронизации: пути, пояс, адресат, событие боту.

Бот claude-tg-bot для Домового только транспорт: Домовой шлёт ему POST /event,
а разговор идёт обычной Claude-сессией личного диалога. Готовый текст без
карточки шлёт командой бота `claude_tg_bot.notify` (`bot_notify`), отложенные
отклики читает командой `claude_tg_bot.otklik`; импорта бота нет.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from dotenv import dotenv_values, load_dotenv

from .i18n import N_, _, env_file_value
from .proc import run as proc_run

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPT_FILE = REPO_ROOT / "rules" / "prompt.md"
JOURNAL_DIR = REPO_ROOT / "journal"
# Правила дневника отдельным коротким файлом: его называет каждое пробуждение,
# иначе раздел в большом промте забывается первым.
DIARY_RULES_FILE = REPO_ROOT / "rules" / "diary.md"
# Паспорт мастерской: правила долгой работы в своей теме (проект 22.10.2026).
WORKSHOP_FILE = REPO_ROOT / "rules" / "workshop.md"
CONTACTS_FILE = REPO_ROOT / "data" / "voronka.md"
# Состояние машины (момент последней проверки сторожа, замок синхронизации)
# живёт вне репозитория: в git ему не место, и сессия claude сторожа не должна
# стартовать внутри репозитория с его CLAUDE.md.
STATE_ROOT = Path(os.environ.get("XDG_STATE_HOME", "").strip() or Path.home() / ".local" / "state") / "domovoy"
# Клон бота: его команды (`claude_tg_bot.otklik`, `claude_tg_bot.notify`) Домовой зовёт
# программой из venv бота, не импортом. Только из окружения, .env не читается.
BOT_DIR = Path(os.environ.get("DOMOVOY_BOT_DIR", "").strip() or Path.home() / "src" / "claude-tg-bot")
NOTIFY_TIMEOUT = 120



def _system_zone_name() -> str:
    """Имя часового пояса системы (Europe/Berlin) или пустая строка."""
    tz = os.environ.get("TZ", "").strip().lstrip(":")
    if tz:   # имя пояса («Europe/Berlin», «UTC»), если zoneinfo его знает; путь и POSIX-строка нет
        try:
            ZoneInfo(tz)
            return tz
        except (ZoneInfoNotFoundError, ValueError):
            pass
    try:
        name = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if name:
            return name
    except OSError:
        pass
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""


def _local_zone(env_file: Path | None = None) -> ZoneInfo:
    # Пояс нужен при импорте, раньше load_env(): DOMOVOY_TZ из .env читается
    # здесь же, иначе он не действовал бы нигде (ревизия повторов, шаг 4).
    env_file = REPO_ROOT / ".env" if env_file is None else env_file
    name = (os.environ.get("DOMOVOY_TZ", "").strip()
            or env_file_value("DOMOVOY_TZ", env_file).strip()
            or _system_zone_name())
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


# Пояс системы: в нём же идут таймеры systemd, отдельная настройка разъехалась
# бы с ними. DOMOVOY_TZ только для машины, где системный пояс не тот.
TZ = _local_zone()
WEEKDAYS_RU = (N_("понедельник"), N_("вторник"), N_("среда"), N_("четверг"), N_("пятница"), N_("суббота"),
               N_("воскресенье"))
WEEKDAYS_SHORT_RU = (N_("пн"), N_("вт"), N_("ср"), N_("чт"), N_("пт"), N_("сб"), N_("вс"))

DEFAULT_BOT_URL = "http://127.0.0.1:8788/event"
CONNECT_RETRIES = 3        # бот мог ещё не поднять /event после старта системы
CONNECT_RETRY_SLEEP = 20.0
# 503: бот ждёт конца работы перед перезапуском по заявке (claude-tg-bot,
# restart.py) и событие не принял. До 3 минут ожидания: укладывается в
# TimeoutStartSec=300 пробуждений. Дольше ждёт только долгий ран; тогда
# пробуждение пропадает, а сторож повторит через час (состояние не двигает).
BUSY_RETRIES = 7
BUSY_RETRY_SLEEP = 30.0
# Ответ post_event, когда срок события вышел до попытки: запрос не ушёл.
# Отличается от любой ошибки HTTP, после которой бот мог событие принять.
EXPIRED = "срок события вышел, не отправлено"


class ConfigError(Exception):
    pass


_SENTENCE_END = re.compile(r"[.!?…](?=\s|$)")


def clip_block(text: str, limit: int, hint: str) -> str:
    """Блок строк для модели не длиннее limit целыми строками, обрезку называет
    строка «… обрезано (hint)» в конце; одна строка длиннее limit режется по
    знакам. Срез [:N] оставлял модели обрывок строки (ревью отбора А1 27.11.2026)."""
    if len(text) <= limit:
        return text
    # limit + 1: перевод строки сразу за пределом не отнимает целую строку (ревью 27.11.2026).
    head = text[:limit + 1]
    cut = head.rsplit("\n", 1)[0] if "\n" in head else text[:limit]
    return _("{text}\n… обрезано ({hint})").format(text=cut, hint=hint)


def clip(line: str, limit: int) -> str:
    """Не длиннее limit и не посреди слова: по слову с «…», а по концу предложения,
    только если он у самого предела (иначе пропал бы весь хвост с выводом). 27.11.2026
    8 из 9 строк «Себе:» длиной в предел обрывались на полуслове."""
    if len(line) <= limit:
        return line
    ends = [m.end() for m in _SENTENCE_END.finditer(line[:limit + 1]) if m.end() <= limit]
    if ends and ends[-1] >= limit * 9 // 10:
        return line[:ends[-1]]
    head = line[:limit - 1]
    if not line[limit - 1].isspace():   # слово у самого предела целое: не отбрасывать его
        cut = re.search(r"\s\S*\Z", head)   # любой пробельный: просмотр сторожа несёт табуляцию и переносы
        head = head[:cut.start()] if cut else head
    head = re.sub(r"[\s,;:-]+$", "", head)
    return (head or line[:limit - 1]) + "…"


def load_env() -> None:
    load_dotenv(REPO_ROOT / ".env")


def read_target() -> tuple[int, int | None]:
    """(chat_id, thread_id) из DOMOVOY_CHAT_ID/DOMOVOY_THREAD_ID или ConfigError."""
    raw_chat = os.environ.get("DOMOVOY_CHAT_ID", "").strip()
    raw_thread = os.environ.get("DOMOVOY_THREAD_ID", "").strip()
    if not raw_chat:
        # Fail-closed: план дня в неправильном чате хуже недоставленного.
        raise ConfigError("DOMOVOY_CHAT_ID не задан")
    try:
        chat_id = int(raw_chat)
        thread_id = int(raw_thread) if raw_thread else None
    except ValueError:
        raise ConfigError("DOMOVOY_CHAT_ID/DOMOVOY_THREAD_ID не числа") from None
    if chat_id == 0:
        # Ноль обработчик /event заменил бы на чат по умолчанию: молчаливая
        # подмена адресата вместо отказа.
        raise ConfigError("DOMOVOY_CHAT_ID=0 недопустим")
    return chat_id, thread_id


def read_workshop_target() -> tuple[int, int] | None:
    """Тема мастерской (DOMOVOY_WORKSHOP_CHAT_ID и DOMOVOY_WORKSHOP_THREAD_ID)
    или None, если она не настроена: тогда долгая работа идёт в личке, как
    раньше. Задана наполовину или не числами: ConfigError (проект 22.10.2026)."""
    raw_chat = os.environ.get("DOMOVOY_WORKSHOP_CHAT_ID", "").strip()
    raw_thread = os.environ.get("DOMOVOY_WORKSHOP_THREAD_ID", "").strip()
    if not raw_chat and not raw_thread:
        return None
    try:
        chat_id, thread_id = int(raw_chat), int(raw_thread)
    except ValueError:
        raise ConfigError("DOMOVOY_WORKSHOP_CHAT_ID/DOMOVOY_WORKSHOP_THREAD_ID не числа") from None
    if chat_id == 0 or thread_id <= 0:
        raise ConfigError("DOMOVOY_WORKSHOP_CHAT_ID/DOMOVOY_WORKSHOP_THREAD_ID недопустимы")
    return chat_id, thread_id


def read_topic(name: str) -> tuple[int, int]:
    """Тема группы по имени из DOMOVOY_TOPICS («Имя=чат:тема» через запятую):
    помощники Домового по направлениям (проба 27.11.2026). Нет имени или не
    числа: ConfigError (адресат неверный хуже недоставленного)."""
    for pair in os.environ.get("DOMOVOY_TOPICS", "").split(","):
        key, sep, where = pair.strip().partition("=")
        if not sep or key.strip().casefold() != name.casefold():
            continue
        chat, sep, thread = where.strip().partition(":")
        try:
            chat_id, thread_id = int(chat), int(thread)
        except ValueError:
            raise ConfigError(f"DOMOVOY_TOPICS: тема {name} не в виде чат:тема") from None
        if not sep or chat_id == 0 or thread_id <= 0:
            raise ConfigError(f"DOMOVOY_TOPICS: тема {name} недопустима")
        return chat_id, thread_id
    raise ConfigError(f"тема {name} не настроена (DOMOVOY_TOPICS)")


def topic_or(name: str, chat_id: int, thread_id: int | None) -> tuple[int, int | None]:
    """Тема name из DOMOVOY_TOPICS, а нет её или задана с ошибкой: (chat_id,
    thread_id), обычно личка. Для сообщений без ответа: кометы, неполадки
    (слова Ивана 27.11.2026)."""
    try:
        return read_topic(name)
    except ConfigError as e:
        if "не настроена" not in str(e):   # опечатка в .env не должна молча вести в личку навсегда
            print(f"domovoy: {e}, сообщение идёт по запасному адресу", file=sys.stderr)
        return chat_id, thread_id


# Потерянный вход Telegram: сторож «сессия Telegram не авторизована», «нет … с
# ключами Telegram», «нет … строки сессии», «TELEGRAM_API_ID не число», отзыв
# ключа и ошибки 401 Telethon (AuthKeyUnregistered, AuthKeyDuplicated,
# SessionRevoked, SessionExpired, UserDeactivated, ActiveUserRequired,
# UnauthorizedError); слушатель «не авторизована» и «--login». Без входа
# Домовой глохнет: это в личку.
LOGIN_LOST = ("не авторизована", "--login", "ключами Telegram", "строки сессии", "API_ID не число", "AuthKey",
              "SessionRevoked", "SessionExpired", "UserDeactivated", "ActiveUserRequired", "UnauthorizedError")


def fault_target(chat_id: int, thread_id: int | None, text: str) -> tuple[int, int | None]:
    """Адрес неполадки сторожа, слушателя и синхронизации: тема «неполадки» из
    DOMOVOY_TOPICS (на ПК тема «Tg-bot», слова Ивана 27.11.2026), потерянный
    вход Telegram и ненастроенная тема: (chat_id, thread_id)."""
    if any(mark in text for mark in LOGIN_LOST):
        return chat_id, thread_id
    return topic_or("неполадки", chat_id, thread_id)


def workshop_note() -> str:
    """Начало события мастерской: наряд из лички, поиск, поручение."""
    return _("Ты в мастерской Домового: сначала прочитай {workshop_file} (правила мастерской, "
             "модели субагентов), из {prompt_file} ядро и нужные наряду разделы.").format(
        workshop_file=WORKSHOP_FILE, prompt_file=PROMPT_FILE)


def bot_endpoint() -> tuple[str, str]:
    url = os.environ.get("DOMOVOY_BOT_URL", "").strip() or DEFAULT_BOT_URL
    secret = os.environ.get("DOMOVOY_BOT_SECRET", "").strip()
    return url, secret


def event_key(kind: str, parts: Iterable[str]) -> str:
    """Ключ повтора пробуждения: те же поводы дают тот же ключ, и бот второй
    раз их не разбудит. Ответ 200 мог потеряться, а слушатель и сторож после
    неудачи шлют снова (ревью Codex 22.10.2026)."""
    digest = hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:40]
    return f"{kind}-{digest}"


def post_event(url: str, secret: str, payload: dict,
               still_wanted: Callable[[], bool] | None = None) -> tuple[bool, str]:
    """POST в loopback бота. trust_env=False: прокси из окружения не должен
    уносить локальный запрос с токеном наружу. Повтор при отказе соединения
    (бот ещё стартует) и один раз при ответе 502: бот так отвечает, когда
    Telegram не принял уведомление, до запуска рана (ревью 11.10.2026). После
    таймаута чтения и других ответов повторять нельзя, событие уже могло быть
    принято и агент уже разбужен. Попыток соединения не больше CONNECT_RETRIES:
    на этот предел рассчитан срок доставки у сторожа. Ответ 503 (бот готовится
    к перезапуску, событие не принято) повторяется отдельно, до BUSY_RETRIES.
    still_wanted проверяется перед каждой попыткой: событие со сроком (поиск
    до 08:00) после срока не уходит и после повторов (ревью Codex 14.10.2026).
    У пробуждения без своего ключа (event_key) ключ на этот вызов: повторы
    внутри него бот не задвоит."""
    headers = {"X-Approve-Token": secret} if secret else {}
    if payload.get("wake") and not payload.get("key"):
        payload = {**payload, "key": f"once-{uuid.uuid4().hex}"}
    retried_502 = False
    connects = busy = 0
    while True:
        if still_wanted is not None and not still_wanted():
            return False, EXPIRED
        try:
            r = httpx.post(url, json=payload, headers=headers, timeout=15.0, trust_env=False)
        except httpx.ConnectError as e:
            connects += 1
            if connects < CONNECT_RETRIES:
                time.sleep(CONNECT_RETRY_SLEEP)
                continue
            return False, f"нет соединения после {connects} попыток: {type(e).__name__}"
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            return False, f"{type(e).__name__}: {e}"
        if r.status_code == 503:
            busy += 1
            if busy < BUSY_RETRIES:
                time.sleep(BUSY_RETRY_SLEEP)
                continue
            return False, f"бот готовится к перезапуску, {busy} попыток: {r.text[:200]}"
        if r.status_code == 502 and not retried_502:
            retried_502 = True
            time.sleep(CONNECT_RETRY_SLEEP)
            continue
        if r.status_code != 200:
            return False, f"{r.status_code} {r.text[:200]}"
        return True, r.text[:200]


def post_or_back(url: str, secret: str, payload: dict, back: tuple[int, int | None],
                 post: Callable[..., tuple[bool, str]] = post_event) -> tuple[bool, str]:
    """post_event, а бот отказал явно (ответ 4xx или 502 после повтора: тему
    удалили, чат не разрешён): тот же payload по адресу back (личка), чтобы
    неполадка не пропала молча. Таймаут и 503 не повторяются: событие могло
    уйти, дубль хуже; так же тема отказала у machine_notify Свода и у хода
    перезапусков бота. post: post_event модуля вызывающего (его подменяют тесты)."""
    ok, info = post(url, secret, payload)
    if ok or (payload.get("chat_id"), payload.get("thread_id")) == back:
        return ok, info
    code = info[:3]
    if not (code.isdecimal() and (code[0] == "4" or code == "502")):
        return ok, info
    again = {k: v for k, v in payload.items() if k != "thread_id"}
    again["chat_id"] = back[0]
    if back[1] is not None:
        again["thread_id"] = back[1]
    ok, second = post(url, secret, again)
    print(f"domovoy: тема {payload.get('chat_id')}:{payload.get('thread_id')} отказала ({info}), "
          f"по запасному адресу {'ушло' if ok else 'тоже нет: ' + second}", file=sys.stderr)
    return ok, second if ok else f"тема: {info}; запасной адрес: {second}"


def bot_env() -> dict[str, str]:
    """Окружение для команды бота без переменных из .env Домового: бот читает
    свой .env без перекрытия, и совпавшее имя молча подменило бы его настройку."""
    try:
        own = set(dotenv_values(REPO_ROOT / ".env"))
    except (OSError, ValueError):
        own = set()
    return {k: v for k, v in os.environ.items() if k not in own}


def bot_notify(chat_id: int, thread_id: int | None, text: str, *, silent: bool = False,
               timeout: float = NOTIFY_TIMEOUT) -> tuple[bool, str]:
    """Сообщение как есть командой бота `claude_tg_bot.notify`: без карточки
    «🔔» и обрезки /event, длинное частями, прямо в Bot API, даже когда сам бот
    лежит (сторож Immich, перенос из бота 27.11.2026). Чат только из чатов бота
    (так проверяет notify). (True, "") ушло; (False, причина) нет или неизвестно:
    срок вышел, когда часть могла уйти, и повтор вызывающего даст дубль, а не
    потерю."""
    args = [str(BOT_DIR / ".venv" / "bin" / "python"), "-m", "claude_tg_bot.notify", "--chat-id", str(chat_id)]
    if thread_id is not None:
        args += ["--thread-id", str(thread_id)]
    if silent:
        args.append("--silent")
    try:
        # Текст через stdin, не аргументом: argv виден всем в списке процессов, а
        # у сводки чатов там пересказ личной переписки (ревью 27.11.2026).
        done = proc_run(args, input=text, cwd=BOT_DIR, timeout=timeout, env=bot_env())
    except subprocess.TimeoutExpired:
        return False, f"notify не ответил за {timeout:.0f} с"
    except OSError as e:
        return False, f"notify не запустился: {type(e).__name__}"
    if done.returncode == 0:
        if done.stderr.strip():
            # «часть не подтверждена, могла дойти» и подобное: в журнал вызывающего.
            print(done.stderr.strip()[:500], file=sys.stderr)
        return True, ""
    why = reason_lines(done, 300)
    return False, f"notify код {done.returncode}" + (f": {why[0]}" if why else "")


# Строки git, которые идут раньше причины и сами её не называют (ревью
# 08.11.2026): адрес у отказа push, подсказки, предупреждение о концах строк.
GIT_NOT_REASON = ("To ", "hint:", "warning: in the working copy of ")


def _git_lines(text: str | None) -> list[str]:
    # Пустая строка хука на удалённом приходит как «remote:» с пробелами.
    return [line.rstrip() for line in (text or "").splitlines() if line.strip() not in ("", "remote:")]


def reason_lines(proc: subprocess.CompletedProcess, limit: int, use_stdout: bool = True) -> list[str]:
    """Вывод git строками, причина первой, для текста ошибки: первую строку
    видит владелец (уведомление синхронизации берёт её начало). Строки stderr;
    нет среди них причины (пусто или только GIT_NOT_REASON), за ними stdout.
    Первой идёт первая строка не из GIT_NOT_REASON, нет такой, просто первая;
    предел limit знаков на всё после выбора причины. Нет вывода: [].
    use_stdout=False для команд, чей stdout данные, а не текст (status -z)."""
    lines = _git_lines(proc.stderr)
    if use_stdout and not any(not line.lstrip().startswith(GIT_NOT_REASON) for line in lines):
        lines += _git_lines(proc.stdout)
    if not lines:
        return []
    at = next((i for i, line in enumerate(lines) if not line.lstrip().startswith(GIT_NOT_REASON)), 0)
    lines.insert(0, lines.pop(at).strip())
    out = "\n".join(lines)[:limit].rstrip()
    return out.split("\n") if out else []
