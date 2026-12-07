"""Цикл бота: сам держит расписание, не полагаясь на «будильник» GitHub.

Зачем: GitHub запускает workflow по cron с опозданием на часы или вовсе пропускает (так и было 05.12: из 8 запусков
в день прошло 2). Поэтому один запуск живёт ~5,5 часа:
  - сразу делает пачку роликов (если сейчас день по Киеву),
  - потом ждёт следующего слота (каждые 2 часа с 08:00 до 22:00 по Киеву) и делает следующую пачку,
  - перед тем как GitHub его остановит (лимит 6 часов), выходит — а workflow запускает следующий такой же цикл.
Ночью цикл просто ждёт утра. Между пачками: свежая память из репозитория → пачка → журнал и память в репозиторий.
"""
import copy
import datetime
import os
import threading
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent.parent
try:
    KYIV = ZoneInfo("Europe/Kyiv")
except ZoneInfoNotFoundError:       # старые базы часовых поясов знают только старое написание
    KYIV = ZoneInfo("Europe/Kiev")
SLOT_HOURS = [9, 12, 15, 18, 21]        # пачки по Киеву (пользователь 07.12: меньше роликов, но качественнее)
LOOP_MINUTES = 330                      # цикл живёт 5,5 ч (job в workflow — до 355 мин)
BATCH_MINUTES = 35                      # пачка не начинает новые видео после 35 мин работы
MARGIN_MINUTES = 60                     # новую пачку не начинаем, если до конца цикла меньше часа

sys.path.insert(0, str(ROOT / "scripts"))
import feedback  # noqa: E402  — кнопки «Выложено», статистика TikTok, самообучение
import process_cs2 as P  # noqa: E402
from process_cs2 import redact  # noqa: E402  — вырезает секреты из журнала
LISTEN_CHUNK = 600                      # между пачками слушаем Telegram кусками по 10 мин и сохраняем память


def now() -> datetime.datetime:
    return datetime.datetime.now(KYIV)


def next_slot(after: datetime.datetime) -> datetime.datetime:
    """Ближайший слот (08, 10, … 22 по Киеву) строго позже `after`."""
    for d in range(3):
        day = after + datetime.timedelta(days=d)
        for h in SLOT_HOURS:
            t = day.replace(hour=h, minute=0, second=0, microsecond=0)
            if t > after:
                return t
    return after + datetime.timedelta(hours=2)


def is_day(t: datetime.datetime) -> bool:
    return SLOT_HOURS[0] <= t.hour < SLOT_HOURS[-1] + 1


def say(msg: str) -> None:
    print(f"[цикл {now():%d.%m %H:%M}] {msg}", flush=True)


def fresh_state() -> dict:
    """Самая свежая память из репозитория (её могли поменять другие запуски)."""
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT)
    subprocess.run(["git", "checkout", "origin/main", "--", "state.json"], cwd=ROOT)
    return P.load_state()


def push_state(state: dict) -> None:
    P.save_state(state)
    subprocess.run([sys.executable, "scripts/save_state.py"], cwd=ROOT)


def listen_and_learn(seconds: float) -> None:
    """Вместо простого ожидания: ловим кнопки/ссылки в Telegram, обновляем статистику TikTok и правила вкуса."""
    end = time.time() + seconds
    first = True
    while time.time() < end:
        state = fresh_state()
        changed = False
        if first:   # раз за ожидание: статистика выложенных роликов и самообучение
            try:
                changed |= feedback.stats(state)
                changed |= feedback.learn(state, P.AI())
            except Exception as e:
                say(f"статистика/обучение не получились: {type(e).__name__}: {e}")
            first = False
        changed |= feedback.listen(state, min(LISTEN_CHUNK, max(1.0, end - time.time())))
        if changed:
            push_state(state)


def batch() -> None:
    """Одна пачка: свежая память → бот → журнал и память в репозиторий."""
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT)
    subprocess.run(["git", "checkout", "origin/main", "--", "state.json"], cwd=ROOT)
    env = {**os.environ, "TIME_BUDGET_MIN": str(BATCH_MINUTES)}
    lines: list[str] = []
    # пока идёт пачка (20–40 мин), кнопки «Выложено»/«Не зашло» ловит отдельный слушатель — отвечает сразу.
    # У него своя копия памяти; после пачки его отметки переносим в свежую память и сохраняем.
    fb_state = copy.deepcopy(P.load_state())
    stop = threading.Event()
    listener = threading.Thread(target=feedback.listen, args=(fb_state, BATCH_MINUTES * 60 * 3, stop), daemon=True)
    listener.start()
    p = subprocess.Popen([sys.executable, "-u", "scripts/process_cs2.py"], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace")
    with open(ROOT / "bot.log", "a", encoding="utf-8") as full:
        for line in p.stdout:
            print(line, end="", flush=True)
            full.write(line)
            lines.append(line)
    p.wait()
    stop.set()
    listener.join(timeout=40)
    say(f"пачка закончилась (код {p.returncode})")
    (ROOT / "logs").mkdir(exist_ok=True)
    (ROOT / "logs" / "last.log").write_text(redact("".join(lines)[-15000:]), encoding="utf-8")
    subprocess.run([sys.executable, "scripts/save_state.py"], cwd=ROOT)
    state = fresh_state()
    if feedback.merge(state, fb_state):     # отметки, пойманные во время пачки
        push_state(state)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    deadline = time.time() + LOOP_MINUTES * 60
    due = now()                       # первая пачка — сразу (если день)
    while True:
        left = deadline - time.time()
        if left < MARGIN_MINUTES * 60:
            break
        t = now()
        if t >= due:
            if is_day(t):
                say("начинаю пачку")
                batch()
            else:
                say("ночь — жду утра")
            due = next_slot(now())
            continue
        wait = min((due - t).total_seconds(), left - MARGIN_MINUTES * 60)
        say(f"следующая пачка в {due:%H:%M} — жду {wait / 60:.0f} мин")
        listen_and_learn(max(30.0, wait))
    say("цикл окончен — workflow запустит следующий")
    return 0


if __name__ == "__main__":
    sys.exit(main())
