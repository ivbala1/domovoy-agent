"""Общее для тестов: замок дневника и журнал сторожа во временном каталоге, а
не в живом ~/.local/state/domovoy и journal/ репозитория. Сообщения по-русски,
как в исходнике."""
from __future__ import annotations

import os

# Пояс тестов без перехода на летнее время, задан до импорта domovoy: TZ
# вычисляется при импорте common из системного или DOMOVOY_TZ.
os.environ.setdefault("DOMOVOY_TZ", "Asia/Dubai")

import errno  # noqa: E402
import socket  # noqa: E402

import pytest  # noqa: E402

from domovoy import diary, i18n, journal, sync  # noqa: E402

try:
    from domovoy import watch
except ImportError:  # открытая копия без сторожа
    watch = None

try:
    from domovoy import reflect
except ImportError:  # открытая копия без рефлексии
    reflect = None

i18n.set_language("ru")


@pytest.fixture(autouse=True)
def _diary_lock_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(diary, "LOCK_FILE", tmp_path / "diary.lock")


@pytest.fixture(autouse=True)
def _watch_journal_in_tmp(tmp_path, monkeypatch):
    """Сторож и слушатель пишут строку в журнал (domovoy.journal): в тестах
    это временный каталог, иначе прогон дописывал бы живой journal/."""
    jdir = tmp_path / "journal"
    jdir.mkdir()
    monkeypatch.setattr(journal, "JOURNAL_DIR", jdir)
    # Очередь строк, не дождавшихся замка синхронизации (ревью 11.10.2026).
    monkeypatch.setattr(journal, "QUEUE_FILE", tmp_path / "watch" / "journal-queue.jsonl")
    if watch is None:
        return
    monkeypatch.setattr(watch, "JOURNAL_DIR", jdir)
    # Файлы слушателя (разбуженное, пульс, замок отправки) тоже во временном каталоге.
    monkeypatch.setattr(watch, "LISTEN_DIR", tmp_path / "listen")
    # Срочное без ответа: тесты не читают живой data/srochno.md.
    monkeypatch.setattr(watch, "SROCHNO_FILE", tmp_path / "srochno.md")
    # Воронка для отказа после этапа (10.11.2026): тесты не читают живой data/voronka.md.
    monkeypatch.setattr(watch, "CONTACTS_FILE", tmp_path / "voronka.md")
    # Вопрос об автоотказе (22.10.2026) по умолчанию «отказов нет»: тесты прогона
    # подменяют оценку одним ответом на весь прогон, и второй вопрос получил бы
    # те же оценки. Тесты отказа берут настоящую функцию (REAL_REJECT_SCORES).
    monkeypatch.setattr(watch, "reject_scores", lambda *a, **kw: {})
    # Контекст чата Telegram (разбор 05.11.2026) по умолчанию прочитан и пуст:
    # тесты не ходят в живой Telegram. Ветку сбоя проверяет test_watch_context.
    monkeypatch.setattr(watch.sources, "telegram_context", lambda keys, budget=60: {k: [">> повод"] for k in keys})
    # Тему «Телефон» проверяем с поддельным Telegram только в test_phone.
    monkeypatch.setattr(watch.sources, "phone_items", lambda since, seen, walk: ([], ""))
    # Чаты заказчиков «ждёт ответа» (27.11.2026): тесты не читают живые чаты,
    # даже если DOMOVOY_CLIENT_CHATS задан в окружении оболочки.
    monkeypatch.setattr(watch.sources, "client_chats", lambda ids: ({}, {}, ""))
    # Ящик Яндекса (24.11.2026) по умолчанию не подключён: тесты не читают живой
    # ~/.config/yandex-mail/env и не ходят в сеть. Подключённый проверяет test_yandex.
    monkeypatch.setattr(watch.sources, "YANDEX_ENV", tmp_path / "yandex-env")
    monkeypatch.delenv("YANDEX_USER", raising=False)
    monkeypatch.delenv("YANDEX_APP_PASSWORD", raising=False)
    # Пониженный порог из окружения отправил бы уведомления тестов сторожа
    # (разбор 27.11.2026): тесты порогов ставят их сами.
    for name in ("DOMOVOY_WATCH_THRESHOLD", "DOMOVOY_LISTEN_THRESHOLD", "DOMOVOY_REJECT_THRESHOLD"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _wake_state_in_tmp(tmp_path, monkeypatch):
    """Недошедшие пробуждения (аудит 11.2026) пишутся во временный каталог."""
    from domovoy import wakefail
    monkeypatch.setattr(wakefail, "FAILED_FILE", tmp_path / "wake" / "failed.json")


@pytest.fixture(autouse=True)
def _razbor_state_in_tmp(tmp_path, monkeypatch):
    """Очередь разбора сбоев не живая, и прогон тестов не выглядит прогоном
    сторожа по таймеру (ревью 30.11.2026: тесты сторожа ставили сбои в живую
    очередь). В открытой копии модуля нет (он часть сторожа)."""
    try:
        from domovoy import razbor
    except ImportError:
        return
    monkeypatch.setattr(razbor, "STATE_FILE", tmp_path / "razbor" / "state.json")
    monkeypatch.setattr(razbor, "LOG_FILE", tmp_path / "razbor" / "log.jsonl")
    monkeypatch.delenv("SYSTEMD_EXEC_PID", raising=False)


@pytest.fixture(autouse=True)
def _reflect_state_in_tmp(tmp_path, monkeypatch):
    """Утро читает состояние ночной рефлексии: в тестах не живой reflect.json."""
    if reflect is not None:
        monkeypatch.setattr(reflect, "STATE_FILE", tmp_path / "reflect.json")


@pytest.fixture(autouse=True)
def _sync_state_in_tmp(tmp_path, monkeypatch):
    """Строка сторожа в журнал берёт замок синхронизации (ревью 11.10.2026):
    в тестах его файл во временном каталоге, а не в живом состоянии."""
    monkeypatch.setattr(sync, "STATE_DIR", tmp_path / "sync")


@pytest.fixture(autouse=True)
def _no_network():
    """Тесты не ходят в сеть, в том числе на живой порт бота 127.0.0.1:8788:
    тест сторожа без подмены post_event слал живому боту событие с chat_id=1,
    в клоне с настоящим ключом его разбудил бы и верный чат (разбор 27.11.2026).
    Соединение по IP получает отказ ECONNREFUSED, а тест падает после конца
    со списком адресов, даже если код проглотил ошибку. Своя подмена, а не
    monkeypatch теста: monkeypatch.undo() в тесте не снимает преграду."""
    tried = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def blocked(sock, address) -> bool:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            tried.append(address)
            return True
        return False

    def connect(sock, address):
        if blocked(sock, address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, f"тест пошёл в сеть: {address}")
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if blocked(sock, address):
            return errno.ECONNREFUSED
        return real_connect_ex(sock, address)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket.socket, "connect", connect)
        mp.setattr(socket.socket, "connect_ex", connect_ex)
        yield
    if tried:
        pytest.fail(f"тест пытался соединиться по сети: {tried}")


@pytest.fixture(autouse=True)
def _no_live_topics(monkeypatch):
    """DOMOVOY_TOPICS из живого .env не уводит сообщения тестов в темы."""
    monkeypatch.delenv("DOMOVOY_TOPICS", raising=False)
