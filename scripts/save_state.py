"""Сохраняет память бота (state.json) и хвост журнала (logs/last.log) в репозиторий из GitHub Actions.

Зачем отдельный скрипт: два запуска могут идти друг за другом и оба менять state.json. Простой
`git pull --rebase` тогда ломается на конфликте, и память о видео терялась (так было с запуском №8).
Здесь: берём свежую версию из репозитория, ОБЪЕДИНЯЕМ списки видео (ничего не теряется), коммитим и пушим.
Не получилось за 5 попыток — выходим с ошибкой, чтобы это было видно на странице запуска.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE, LOG = ROOT / "state.json", ROOT / "logs" / "last.log"


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, check=check, capture_output=True, text=True)


def read_json(text: str) -> dict:
    try:
        d = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        d = {}
    if not isinstance(d, dict) or not isinstance(d.get("videos"), dict):
        d = {"videos": {}}
    return d


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    mine = read_json(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"videos": {}}
    log = LOG.read_text(encoding="utf-8") if LOG.exists() else None
    git("config", "user.name", "cs2-highlights-bot")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    for attempt in range(1, 6):
        git("fetch", "-q", "origin", "main")
        git("reset", "-q", "--hard", "origin/main")          # свежая версия репозитория
        theirs = read_json(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"videos": {}}
        merged = {**theirs, **mine}
        for k in set(theirs) | set(mine):     # словари (видео, ролики, каналы с вебкой) — складываем по ключам
            a, b = theirs.get(k), mine.get(k)
            if isinstance(a, dict) and isinstance(b, dict):
                merged[k] = {**a, **{x: ({**a[x], **y} if isinstance(a.get(x), dict) and isinstance(y, dict) else y)
                                     for x, y in b.items()}}
        merged["tg_offset"] = max(int(theirs.get("tg_offset", 0)), int(mine.get("tg_offset", 0)))  # не откатывать
        STATE.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
        files = ["state.json"]
        if log is not None:
            LOG.parent.mkdir(exist_ok=True)
            LOG.write_text(log, encoding="utf-8")
            files.append("logs/last.log")
        git("add", "-f", *files)
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            print("сохранять нечего — всё уже в репозитории")
            return 0
        git("commit", "-q", "-m", "state: использованные видео и журнал [skip ci]")
        push = git("push", "-q", "origin", "HEAD:main", check=False)
        if push.returncode == 0:
            print(f"сохранено (попытка {attempt}): видео в памяти — {len(merged['videos'])}")
            return 0
        print(f"попытка {attempt}: push не прошёл ({push.stderr.strip()[:200]}) — пробую ещё")
        time.sleep(5 * attempt)
    print("ОШИБКА: не удалось сохранить state.json за 5 попыток")
    return 1


if __name__ == "__main__":
    sys.exit(main())
