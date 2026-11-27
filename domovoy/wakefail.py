"""Юнит пробуждения упал или убит systemd (OnFailure=): записать сбой туда же,
откуда его берёт сторож (FAILED_FILE), и он назовёт его Ивану одним тихим
сообщением. Аудит 11.2026: упавший до отправки (ошибка импорта) или убитый по
TimeoutStartSec юнит сам сбой на диск не пишет.

Вызывается юнитом domovoy-wake-failed@<имя упавшего юнита>.service. Если сам
wake.py за последние минуты уже записал причину (бот не принял событие), она
точнее и остаётся.
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta

# Только common: импорт wake и его зависимостей упал бы вместе с тем, о чём пишем.
from .common import STATE_ROOT, TZ
from .statefile import flock, read_json, write_json

# Пробуждения, которые бот не принял (аудит 11.2026): юнит падает, повтора нет,
# а сказать Ивану через лежащего бота нельзя. Сбой лежит здесь, его называет
# ближайший прогон сторожа (watch.wake_failure_notice), удачное пробуждение
# того же слота его снимает. {слот: {"at": ISO, "title": ..., "info": ...}}
FAILED_FILE = STATE_ROOT / "wake" / "failed.json"
# Причина пропуска окна, когда попыток отправки не было (interview, poruch).
SLEPT = "ни одной попытки в окне: ПК спал или был выключен, таймер стоял или строка пришла после окна"


# Чтение, правка и запись failed.json под замком: участников семь (wake, avia,
# comets, interview, poruch, сторож, юнит OnFailure), без замка новый сбой мог пропасть.
LOCK_WAIT_SEC = 10


def _lock():
    return flock(FAILED_FILE.with_suffix(".lock"), LOCK_WAIT_SEC)


def wake_failures() -> dict[str, dict]:
    raw = read_json(FAILED_FILE, {})
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)
            and all(isinstance(v.get(f), str) for f in ("at", "title", "info"))}


def _write_failures(failed: dict[str, dict]) -> None:
    if not failed:
        FAILED_FILE.unlink(missing_ok=True)
        return
    FAILED_FILE.parent.mkdir(parents=True, exist_ok=True)
    write_json(FAILED_FILE, failed)


def note_wake_failure(slot: str, title: str, info: str, when: datetime, streak: bool = False) -> bool:
    """False: записать не удалось, вызывающий не должен считать сбой названным.
    streak: сбой полосой (юниты из STREAK_UNITS): сторож говорит о нём один
    раз, повтор того же слота отметку «сказано» сохраняет и молчит."""
    try:
        with _lock():
            failed = wake_failures()
            rec = {"at": when.isoformat(timespec="minutes"), "title": title, "info": info[:200]}
            if streak:
                rec["streak"] = True
                prev = failed.get(slot, {})
                # Сказано о полосе, а «снова работает» ещё не сказано (юнит
                # отработал раз и упал снова до прогона сторожа): та же полоса.
                if prev.get("told") or prev.get("recovered"):
                    rec["told"] = True
            failed[slot] = rec
            _write_failures(failed)
    except OSError as e:
        print(f"domovoy.wake: сбой пробуждения не записан: {e}", file=sys.stderr)
        return False
    return True


def forget_wake_failures(slots: list[str], told: dict[str, dict] | None = None) -> None:
    """told: снимок, о котором уже сказали; новый сбой того же слота остаётся."""
    try:
        with _lock():
            failed = wake_failures()
            gone = [s for s in slots if s in failed and (told is None or failed[s] == told.get(s))]
            if gone:
                _write_failures({k: v for k, v in failed.items() if k not in gone})
    except OSError as e:
        print(f"domovoy.wake: сбой пробуждения не снят: {e}", file=sys.stderr)

def mark_told(told: dict[str, dict]) -> None:
    """Сторож сказал о сбое полосой: запись остаётся с отметкой told, пока юнит
    не отработает удачно (mark_recovered). told: снимок, о котором сказали.
    Новый сбой того же слота за время отправки та же полоса. Юнит успел
    отработать за время отправки (запись снята молча): о сбое уже сказано,
    поэтому запись становится «снова работает»."""
    try:
        with _lock():
            failed = wake_failures()
            for s, snap in told.items():
                if s not in failed:
                    failed[s] = {"at": datetime.now(TZ).isoformat(timespec="minutes"), "title": snap["title"],
                                 "info": "", "streak": True, "recovered": True}
                elif not failed[s].get("recovered"):
                    failed[s] = {**failed[s], "told": True}
            _write_failures(failed)
    except OSError as e:
        print(f"domovoy.wakefail: отметка «сказано» не записана: {e}", file=sys.stderr)


def forget_recovered(told: dict[str, dict]) -> None:
    """Сторож сказал «снова работает» о снимке told. Запись без изменений
    снимается; юнит за время отправки снова упал: это новая полоса, о ней
    ещё не сказано (отметка told снимается)."""
    try:
        with _lock():
            failed = wake_failures()
            for s, snap in told.items():
                cur = failed.get(s)
                # Снимок или новое «снова работает» за время отправки (упал и
                # отработал снова): Иван услышал, что юнит работает, этого хватит.
                if cur == snap or (cur and cur.get("recovered")):
                    del failed[s]
                elif cur and not cur.get("recovered"):
                    cur.pop("told", None)
            _write_failures(failed)
    except OSError as e:
        print(f"domovoy.wakefail: «снова работает» не снято: {e}", file=sys.stderr)


def mark_recovered(slot: str, when: datetime) -> None:
    """Юнит полосы отработал удачно. О сбое уже сказали: запись становится
    «снова работает» (её называет сторож и снимает); не сказали: снимается молча."""
    try:
        with _lock():
            failed = wake_failures()
            rec = failed.get(slot)
            if rec is None or rec.get("recovered"):
                return
            if rec.get("told"):
                failed[slot] = {"at": when.isoformat(timespec="minutes"), "title": rec["title"], "info": "",
                                "streak": True, "recovered": True}
            else:
                del failed[slot]
            _write_failures(failed)
    except OSError as e:
        print(f"domovoy.wakefail: восстановление не записано: {e}", file=sys.stderr)


# Упавший юнит -> (слот в failed.json, название пробуждения для Ивана).
UNITS = {
    "domovoy-morning.service": ("morning", "Утро"),
    "domovoy-evening.service": ("evening", "Вечер"),
    "domovoy-prep.service": ("prep", "Подготовка"),
    "domovoy-search.service": ("search", "Поиск"),
    "domovoy-search-day.service": ("search_day", "Поиск днём"),
    # Сторож цены билетов (05.11.2026): календарь цен не ответил или наряд не принят.
    "domovoy-avia.service": ("avia", "Сторож цены билетов"),
    # Яркие кометы (18.11.2026): тот же слот, что пишет сам domovoy.comets.
    "domovoy-comets.service": ("comets", "Проверка ярких комет"),
    # Ночной снимок хранилища Obsidian (20.11.2026): причина в journalctl юнита.
    "domovoy-vault.service": ("vault", "Ночной коммит хранилища"),
}
# Юниты, чей сбой молчал до 27.11.2026 (ревизия повторов, шаг 6): о сбое одно
# сообщение на полосу, по удачному запуску (ExecStartPost, --ok) строка
# «снова работает». Интервью проверяется раз в 10 минут: без полосы сторож
# говорил бы каждый час.
STREAK_UNITS = {
    "domovoy-review.service": ("review", "Разбор недели"),
    "domovoy-interview.service": ("interview", "Напоминания об интервью"),
    "domovoy-photos.service": ("photos", "Фото дня в дневник"),
    "domovoy-reflect.service": ("reflect", "Ночная рефлексия"),
    # Поручения на время (27.11.2026): таймер раз в 10 минут, как интервью.
    "domovoy-poruch.service": ("poruch", "Поручения на время"),
    # Дела из личных чатов (27.11.2026): таймер раз в 10 минут.
    "domovoy-lichka.service": ("lichka", "Дела из личных чатов"),
    # Сторожа Immich (27.11.2026, слово Ивана «сообщать, не особенно громко»):
    # сообщение в тему «неполадки» без звука; uptime падает, когда тема Immich
    # не приняла сообщение, relay ещё и при отказе входа по ssh.
    "domovoy-immich-uptime.service": ("immich_uptime", "Проверка доступности Immich"),
    "domovoy-immich-relay.service": ("immich_relay", "Отчёты градуации Immich"),
}
# Result юнита (systemctl show) простыми словами.
RESULTS = {"exit-code": "завершился с ошибкой", "timeout": "не уложился в срок и остановлен",
           "signal": "убит сигналом", "core-dump": "упал с дампом памяти",
           "start-limit-hit": "слишком много перезапусков подряд", "oom-kill": "не хватило памяти"}
FRESH = timedelta(minutes=15)


# Код выхода «не сбой, о нём уже сказано или запуск не нужен» (разбор недели:
# второй запуск при идущем). Юнит при нём падает, но сторож молчит.
SKIP_CODE = 75


def unit_reason(unit: str) -> tuple[str, str, str]:
    """(Result, код выхода, причина одной строкой) по свойствам юнита, без
    текста из его журнала (там может быть чужой текст и секреты)."""
    from .proc import run   # только stdlib: импорт не упадёт вместе с упавшим

    try:
        out = run(["systemctl", "--user", "show", unit, "-p", "Result", "-p", "ExecMainStatus"], timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    props = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    result, status = props.get("Result", ""), props.get("ExecMainStatus", "")
    why = RESULTS.get(result, f"сбой ({result})" if result else "сбой")
    if result == "exit-code" and status not in ("", "0"):
        why += f", код {status}"
    return result, status, f"{why} (journalctl --user -u {unit})"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--ok"]:
        # ExecStartPost юнита полосы: идёт только после удачного ExecStart.
        # Код всегда 0: сбой здесь не должен ронять отработавший юнит.
        unit = args[1] if len(args) > 1 else ""
        if unit in STREAK_UNITS:
            mark_recovered(STREAK_UNITS[unit][0], datetime.now(TZ))
        else:
            print(f"domovoy.wakefail: --ok: неизвестный юнит «{unit}»", file=sys.stderr)
        return 0
    unit = args[0] if args else ""
    if unit in STREAK_UNITS:
        slot, title = STREAK_UNITS[unit]
        result, status, why = unit_reason(unit)
        if result == "success":
            # Обработчик опоздал, следующий запуск уже удачен.
            print(f"domovoy.wakefail: {slot}: юнит уже отработал удачно")
            return 0
        if result == "exit-code" and status == str(SKIP_CODE):
            print(f"domovoy.wakefail: {slot}: код {SKIP_CODE}, не сбой")
            return 0
        if result == "start-limit-hit" and not wake_failures().get(slot, {"recovered": True}).get("recovered"):
            # Отказ по пределу после серии сбоев: настоящая причина уже записана.
            print(f"domovoy.wakefail: {slot}: предел перезапусков, причина прежняя")
            return 0
        if not note_wake_failure(slot, title, why, datetime.now(TZ), streak=True):
            return 1
        print(f"domovoy.wakefail: {slot}: сбой записан")
        return 0
    if unit not in UNITS:
        print(f"domovoy.wakefail: неизвестный юнит «{unit}»", file=sys.stderr)
        return 1
    slot, title = UNITS[unit]
    now = datetime.now(TZ)
    known = wake_failures().get(slot)
    if known:
        try:
            if now - datetime.fromisoformat(known["at"]) < FRESH:
                print(f"domovoy.wakefail: {slot}: причина уже записана")
                return 0
        except ValueError:
            pass
    if not note_wake_failure(slot, title, f"юнит {unit} упал или убит systemd до отправки "
                                          f"(journalctl --user -u {unit})", now):
        return 1        # ревью 20.11.2026: «сбой записан» без записи сторож не увидит
    print(f"domovoy.wakefail: {slot}: сбой записан")
    return 0


if __name__ == "__main__":
    sys.exit(main())
