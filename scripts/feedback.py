"""Обратная связь и самообучение бота.

1. listen()  — слушает Telegram (между пачками, в цикле scripts/loop.py):
   - кнопка «✅ Выложено» под роликом → бот просит ссылку на TikTok → ссылка запоминается у ролика;
   - кнопка «👎 Не зашло» → бот спрашивает «почему?» → ответ запоминается;
   - ссылку можно прислать и просто сообщением в ответ на ролик (reply).
2. stats()   — раз в 12 часов смотрит просмотры/лайки/комментарии выложенных роликов (yt-dlp умеет TikTok).
3. learn()   — когда данных хватает, Gemini сравнивает: что набрало больше просмотров, что меньше, что
   ты забраковал и почему — и пишет правила «что заходит». Они попадают в промпты разведки и фокус-группы
   (process_cs2.TASTE), а тебе приходит короткий отчёт.
Всё хранится в state.json: clips (ролики), taste (правила), tg_offset, awaiting.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time

import requests

import process_cs2 as P

TIKTOK = re.compile(r"https?://(?:www\.|vm\.|vt\.|m\.)?tiktok\.com/\S+", re.I)
STATS_EVERY_H = 12          # как часто обновлять статистику ролика
STATS_DAYS = 14             # сколько дней после публикации следить за роликом
LEARN_EVERY_H = 24          # как часто пересматривать правила
LEARN_MIN_DATA = 3          # минимум роликов со статистикой (или отзывов «не зашло») для выводов


def chat_id() -> str:
    return os.environ.get("TELEGRAM_ADMIN_ID", "")


def api(method: str, **data) -> dict:
    """Короткий запрос к Telegram без повторов (ошибки — не роняют цикл)."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}",
                          data={k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in data.items()},
                          timeout=60)
        return r.json()
    except (requests.RequestException, ValueError, KeyError) as e:
        P.log(f"   Telegram {method}: {type(e).__name__}")
        return {}


def say(text: str, reply_to: int = 0, force_reply: bool = False) -> int:
    data = {"chat_id": chat_id(), "text": text[:4000]}
    if reply_to:
        data["reply_to_message_id"] = reply_to
    if force_reply:
        data["reply_markup"] = {"force_reply": True}
    return int(((api("sendMessage", **data) or {}).get("result") or {}).get("message_id") or 0)


def _clip_by_msg(state: dict, msg_id: int) -> str:
    for src in (state, P.load_state()):        # своя память, а если там нет — то, что пачка уже записала на диск
        for cid, c in (src.get("clips") or {}).items():
            if c.get("msg_id") == msg_id or msg_id in (c.get("ask_ids") or []):
                if cid not in state.setdefault("clips", {}):
                    state["clips"][cid] = dict(c)
                return cid
    return ""


FB_KEYS = ("posted_at", "tiktok", "bad", "bad_reason", "ask_ids")


def merge(dst: dict, src: dict) -> bool:
    """Переносит отметки (выложено, ссылка, «не зашло», причина) из памяти слушателя в свежую память."""
    changed = False
    for cid, c in (src.get("clips") or {}).items():
        marks = {k: c[k] for k in FB_KEYS if k in c}
        if marks:
            d = dst.setdefault("clips", {}).setdefault(cid, {"title": c.get("title", "")})
            for k, v in marks.items():
                if d.get(k) != v:
                    d[k] = v
                    changed = True
    if float(src.get("paused_cmd_at", 0)) > float(dst.get("paused_cmd_at", 0)):   # «пауза»/«старт» во время пачки
        dst["paused"], dst["paused_cmd_at"] = src.get("paused", False), src["paused_cmd_at"]
        changed = True
    if int(src.get("tg_offset", 0)) > int(dst.get("tg_offset", 0)):
        dst["tg_offset"] = src["tg_offset"]
        changed = True
    if src.get("awaiting") != dst.get("awaiting"):
        if src.get("awaiting"):
            dst["awaiting"] = src["awaiting"]
        else:
            dst.pop("awaiting", None)
        changed = True
    return changed


def listen(state: dict, seconds: float, stop=None) -> bool:
    """Слушает Telegram `seconds` секунд (длинные опросы по 25 с) или пока не выставят `stop`.
    → True, если что-то поменялось в state."""
    if not (os.getenv("TELEGRAM_BOT_TOKEN") and chat_id()):
        time.sleep(seconds)
        return False
    changed, end = False, time.time() + seconds
    clips = state.setdefault("clips", {})
    while time.time() < end and not (stop and stop.is_set()):
        res = api("getUpdates", offset=int(state.get("tg_offset", 0)), timeout=int(min(25, max(1, end - time.time()))),
                  allowed_updates=["message", "callback_query"])
        if not res.get("ok"):
            if "Conflict" in str(res.get("description", "")):
                P.log("   Telegram: этот же токен слушает другой бот — кнопки не ловлю")
                time.sleep(max(0.0, end - time.time()))
                return changed
            time.sleep(10)
            continue
        for u in res.get("result") or []:
            state["tg_offset"] = int(u["update_id"]) + 1
            changed = True
            try:
                handle(state, clips, u)
            except Exception as e:  # кривое обновление не должно ронять цикл
                P.log(f"   Telegram: не разобрал обновление — {type(e).__name__}: {e}")
    return changed


def handle(state: dict, clips: dict, u: dict) -> None:
    cb = u.get("callback_query")
    if cb:
        if str((cb.get("message") or {}).get("chat", {}).get("id")) != chat_id():
            return
        kind, _, cid = str(cb.get("data") or "").partition(":")
        if cid and cid not in clips:   # ролик из идущей сейчас пачки — в памяти его ещё нет: заводим заготовку
            disk = (P.load_state().get("clips") or {}).get(cid)
            clips[cid] = dict(disk) if disk else {"title": "этот ролик",
                                                  "msg_id": (cb.get("message") or {}).get("message_id", 0)}
        c = clips.get(cid)
        api("answerCallbackQuery", callback_query_id=cb["id"], text="Принято" if c else "Не понял кнопку")
        if not c:
            return
        if kind == "posted":
            c["posted_at"] = c.get("posted_at") or time.strftime("%Y-%m-%d %H:%M")
            ask = say(f"Пришли ссылку на TikTok для «{c['title']}» — ответом на это сообщение.",
                      c.get("msg_id", 0), force_reply=True)
            c.setdefault("ask_ids", []).append(ask)
            state["awaiting"] = {"cid": cid, "what": "link"}
            P.log(f"   отмечен как выложенный: {c['title']}")
        elif kind == "bad":
            c["bad"] = True
            ask = say(f"Почему «{c['title']}» не зашёл? Одной фразой — ответом на это сообщение. "
                      "Я учту при отборе.", c.get("msg_id", 0), force_reply=True)
            c.setdefault("ask_ids", []).append(ask)
            state["awaiting"] = {"cid": cid, "what": "reason"}
            P.log(f"   отмечен как «не зашло»: {c['title']}")
        return
    m = u.get("message") or {}
    if str(m.get("chat", {}).get("id")) != chat_id() or not m.get("text"):
        return
    text = m["text"].strip()
    cmd = text.lower().strip(" !./")
    if cmd in PAUSE_WORDS or cmd in RESUME_WORDS or cmd in QUEUE_WORDS:
        command(state, cmd, m["message_id"])
        return
    reply = (m.get("reply_to_message") or {}).get("message_id")
    cid = _clip_by_msg(state, reply) if reply else ""
    wait = state.get("awaiting") or {}
    link = TIKTOK.search(text)
    if link:
        cid = cid or (wait.get("cid") if wait.get("what") == "link" else "") or ""
        if cid in clips:
            clips[cid]["tiktok"] = link.group(0).rstrip(").,")
            clips[cid]["posted_at"] = clips[cid].get("posted_at") or time.strftime("%Y-%m-%d %H:%M")
            state.pop("awaiting", None)
            say(f"Записал ✅ Буду следить за просмотрами «{clips[cid]['title']}» и учиться на них.", m["message_id"])
        else:
            say("Ссылку вижу, но не понял, к какому ролику. Ответь ею на сам ролик (свайп → Ответить).",
                m["message_id"])
        return
    cid = cid or (wait.get("cid") if wait.get("what") == "reason" else "")
    if cid in clips and (clips[cid].get("bad") or wait.get("what") == "reason"):
        clips[cid]["bad"] = True
        clips[cid]["bad_reason"] = text[:300]
        state.pop("awaiting", None)
        say("Понял, учту 👌", m["message_id"])


PAUSE_WORDS = {"пауза", "стоп", "pause", "stop"}
RESUME_WORDS = {"старт", "продолжить", "продолжай", "возобнови", "resume"}
QUEUE_WORDS = {"очередь", "queue"}


def command(state: dict, cmd: str, msg_id: int) -> None:
    """Команды хозяина: «пауза» — готовить ролики в очередь без отправки, «старт» — снова присылать (сначала из
    очереди, с текущим баннером), «очередь» — сколько ждёт."""
    q = state.get("queue") or []
    if cmd in PAUSE_WORDS:
        state["paused"], state["paused_cmd_at"] = True, time.time()
        say(f"⏸ Пауза. Ролики не присылаю, а готовлю в очередь (сейчас в ней {len(q)}). "
            "Напиши «старт», когда будет новый баннер.", msg_id)
    elif cmd in RESUME_WORDS:
        state["paused"], state["paused_cmd_at"] = False, time.time()
        say(f"▶️ Продолжаю. В ближайшую пачку (09, 12, 15, 18, 21 по Киеву) сначала смонтирую ролики из очереди "
            f"({len(q)}) с текущим баннером. Срочно — Actions → Run workflow.", msg_id)
    else:
        top = "\n".join(f"• {str(x.get('title', ''))[:60]} ({x.get('score', '?')})" for x in q[:10])
        say(f"{'⏸ Пауза' if state.get('paused') else '▶️ Работаю'}. В очереди {len(q)} ролик(ов)."
            + (f"\n\n{top}" if top else ""), msg_id)


def _hours_since(stamp: str) -> float:
    try:
        t = datetime.datetime.strptime(stamp[:16], "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return 1e9
    return (datetime.datetime.now() - t).total_seconds() / 3600


def stats(state: dict, limit: int = 10) -> bool:
    """Просмотры/лайки/комментарии выложенных роликов (через yt-dlp). → True, если что-то обновили."""
    import yt_dlp
    changed = 0
    todo = [c for c in (state.get("clips") or {}).values()
            if c.get("tiktok") and _hours_since(c.get("posted_at", "")) < STATS_DAYS * 24
            and _hours_since((c.get("stats") or {}).get("at", "")) >= STATS_EVERY_H]
    for c in todo[:limit]:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as y:
                i = y.extract_info(c["tiktok"], download=False) or {}
            c["stats"] = {"views": int(i.get("view_count") or 0), "likes": int(i.get("like_count") or 0),
                          "comments": int(i.get("comment_count") or 0), "shares": int(i.get("repost_count") or 0),
                          "at": time.strftime("%Y-%m-%d %H:%M")}
            changed += 1
            P.log(f"   TikTok «{c['title'][:40]}»: {c['stats']['views']} просм., {c['stats']['likes']} лайков")
        except Exception as e:
            c.setdefault("stats", {})["at"] = time.strftime("%Y-%m-%d %H:%M")   # не долбим каждый раз
            P.log(f"   TikTok статистика не открылась ({type(e).__name__}: {str(e)[:120]})")
    return bool(changed)


LEARN_PROMPT = """Ты — аналитик TikTok-канала с роликами про CS2. Ниже ролики автора: что в них было, оценка
фокус-группы до публикации, реальные просмотры/лайки в TikTok и ролики, которые автор сам забраковал (с причиной).
Сравни лучшие и худшие. Сформулируй 4–8 коротких конкретных правил, какие ролики отбирать и как их подавать,
чтобы набирать БОЛЬШЕ просмотров у ЭТОЙ аудитории (тема, тип момента, длина, заголовок, подача). Опирайся только
на данные; если данных мало — правила осторожные. summary — 2–3 фразы автору по-человечески: что понял."""

LEARN_SCHEMA = {"type": "object", "required": ["rules", "summary"],
                "properties": {"rules": {"type": "array", "items": {"type": "string"}},
                               "summary": {"type": "string"}}}


def learn(state: dict, ai) -> bool:
    """Пересматривает правила «что заходит». → True, если правила обновились."""
    clips = list((state.get("clips") or {}).values())
    with_stats = [c for c in clips if (c.get("stats") or {}).get("views")]
    bad = [c for c in clips if c.get("bad")]
    taste = state.get("taste") or {}
    if len(with_stats) + len(bad) < LEARN_MIN_DATA or _hours_since(taste.get("updated", "")) < LEARN_EVERY_H:
        return False
    if not ai.ready():
        return False
    rows = []
    for c in sorted(with_stats, key=lambda c: c["stats"]["views"], reverse=True):
        s = c["stats"]
        rows.append(f"- ВЫЛОЖЕН: «{c['title']}» | {c.get('kind', '')} | {c.get('what', '')} | {c.get('dur', '?')} с | "
                    f"оценка группы {c.get('score', '?')} | просмотры {s['views']}, лайки {s['likes']}, "
                    f"комменты {s['comments']}")
    for c in bad:
        rows.append(f"- ЗАБРАКОВАН автором: «{c['title']}» | {c.get('kind', '')} | {c.get('what', '')} | "
                    f"причина: {c.get('bad_reason', 'не сказал')}")
    d = ai.ask(LEARN_PROMPT, LEARN_SCHEMA, "\n".join(rows[:80]))
    if not d or not d.get("rules"):
        return False
    rules = [str(r).strip() for r in d["rules"] if str(r).strip()][:8]
    state["taste"] = {"rules": rules, "summary": str(d.get("summary", ""))[:600],
                      "updated": time.strftime("%Y-%m-%d %H:%M"), "data": len(rows)}
    say("📈 Самообучение: посмотрел на твои выложенные и забракованные ролики.\n\n"
        f"{state['taste']['summary']}\n\nТеперь при отборе учитываю:\n" + "\n".join(f"• {r}" for r in rules))
    P.log(f"   правила вкуса обновлены ({len(rules)}) по {len(rows)} роликам")
    return True


def taste_text(state: dict) -> str:
    rules = (state.get("taste") or {}).get("rules") or []
    return "\n".join(f"- {r}" for r in rules)
