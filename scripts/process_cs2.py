"""CS2-ролики для TikTok: видео про CS2 с YouTube (хайлайты, мувики, обзоры, лайфхаки) → законченные куски 30–60 с
с сутью, без английской речи и без стримеров → вертикальный монтаж с заголовком и баннером → Telegram.

Шаги:
0. search_videos()  — ищет на YouTube видео про CS2 (хайлайты, мувики, обзоры, лайфхаки) по русским и английским
                      запросам; стримы, читы, кейсы и другие игры отсеиваются по названию.
1. download()       — качает видео.
2. transcribe()     — Whisper (бесплатно, на процессоре) расшифровывает речь с таймингом слов: для субтитров,
                      для Gemini и чтобы резать по границам фраз, а не на полуслове.
3. scout()          — «разведка»: Gemini смотрит видео кусками по 10 минут (со звуком + расшифровка) и предлагает
                      фрагменты, которые сами по себе законченный ролик.
4. verdict()        — «человеческий фактор»: каждый фрагмент Gemini смотрит ещё раз как обычный зритель TikTok и
                      честно говорит, понравилось ли, досмотрел бы до конца, понятно ли без контекста — и почему.
                      Выкладываем только то, что «зашло». Перед этим speech_language(): если в куске
                      слышна речь и она не русская (английский) — кусок выбрасывается.
5. render()         — размытый фон + видео 16:9 по центру + заголовок (+ субтитры, если SUBTITLES) + баннер на стоп-кадре
                      посередине + loudnorm + x264, файл < 50 МБ.
6. send_video()     — в личку Telegram (TELEGRAM_ADMIN_ID) с заголовком, описанием, хэштегами и ссылкой на автора.
Всё бесплатно: Gemini (Google AI Studio), запасной — бесплатные модели OpenRouter, Whisper — локально.
Ошибка одного клипа не роняет скрипт.

Запуск:  python scripts/process_cs2.py                 (сам найдёт видео)
         python scripts/process_cs2.py --url <ссылка>  (своё видео)
         python scripts/process_cs2.py --file video.mp4 --no-send
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent     # корень репозитория
TEMP = ROOT / "temp"                              # исходники, расшифровки, служебные файлы (не в git)
OUTPUT = ROOT / "output"                          # готовые клипы (не в git; в Actions — артефакт на 3 дня)
ASSETS = ROOT / "assets"
STATE = ROOT / "state.json"                       # какие видео уже разобраны (коммитится из Actions)

# ───────── настройки ─────────
W, H, FPS = 1080, 1920, 30
FG_W, FG_H = 1080, 608              # видео 16:9 по ширине экрана — видно всё: прицел, киллфид, раскидку
BLUR, DARKEN = "20:5", -0.15        # фон: boxblur и затемнение
TITLE_Y, TITLE_SIZE, TITLE_MIN_SIZE = 260, 76, 48   # заголовок: верхняя безопасная зона
TITLE_MAX_W, TITLE_MAX_LINES, TITLE_GAP = 960, 3, 18
SUBTITLES = False                   # субтитры на видео (решение пользователя 03.12.2026: без субтитров)
CREDIT_ON_VIDEO = False             # «автор: …» на самом видео — нет
CREDIT_IN_CAPTION = False           # строка «автор: …» в описании поста — нет (решение пользователя)
SPEECH_LANGS = {"ru"}               # речь в ролике — только на этих языках; без речи (музыка, игра) — можно
MAX_FOREIGN_SPEECH = 0.10           # речь на другом языке дольше 10 % ролика — выбрасываем
SUB_SIZE, SUB_BOTTOM = 62, 1350     # субтитры: размер и нижняя граница (под видео, над баннером)
BANNER_W, BANNER_BOTTOM_Y = 900, 1420
BANNER_MODE = "freeze"              # freeze — стоп-кадр посередине ролика, на нём баннер (mp4 — со своим звуком);
                                    # overlay — баннер поверх всего клипа, mp4 по кругу (-stream_loop -1)
BANNER_PNG_SECONDS = 3.0
BANNER_CHROMA = ""                  # убрать зелёный фон у banner.mp4: "0x00FF00:0.30:0.10"
# видимый монтаж (решение пользователя 03.12.2026): вспышка на старте, заголовок появляется, наезд на главный
# момент, полоска прогресса, затухание в конце
FLASH_IN = 0.35                     # белая вспышка в начале, секунд (0 — выкл.)
TITLE_FADE = 0.5                    # заголовок проявляется за столько секунд
PUNCH_ZOOM, PUNCH_LEN = 1.15, 1.6   # один плавный зум на ролик: на главный момент, ×1.15, держим 1.6 с
ZOOM_RAMP = 0.35                    # за сколько секунд камера подъезжает и отъезжает
PROGRESS_BAR = False                # полоска прогресса под видео (пользователь: не нужна, 05.12.2026)
FADE_OUT = 0.5                      # затухание картинки и звука в конце, секунд
LOUDNORM = "I=-14:TP=-1.5:LRA=11"
CRF, PRESET, AUDIO_BR, MAX_MB = 20, "fast", 128, 45   # crf 20 — чётче картинка; потолок битрейта держит < 50 МБ
HASHTAGS = "#cs2 #кс2 #counterstrike2 #кс2фишки #cs2tips"
FALLBACK_TITLE = "ЭТО НУЖНО ЗНАТЬ В CS2"
MIN_SCORE = 7.5                     # средняя оценка фокус-группы ниже — не выкладываем (8 — слишком строго: 0 из 2)
MIN_FINISH = 3                      # сколько из 4 зрителей панели должны досмотреть до конца
COVER_OVERLAYS = False              # размывать вебку/чат вместо отказа (пользователь 05.12: лучше видео без вебки)
WEBCAM_CHANNEL_LIMIT = 2            # канал, у которого вебка попалась столько раз, больше не берём
MAX_PER_VIDEO = 3                   # не больше 3 роликов с одного видео — остальное из других (разнообразие)
INTRO_SKIP, OUTRO_SKIP = 15.0, 10.0 # первые 15 с видео (заставка канала) и последние 10 с (концовка) не берём
WHISPER_MODEL = "base"              # base — быстро на процессоре; расшифровка нужна Gemini, для резки по фразам
                                    # и чтобы узнать язык речи
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"

# ───────── поиск ─────────
SEARCH_QUERIES = [
    # английские запросы — только мувики (музыка + игра, без речи); английские хайлайты/гайды — с английской речью
    "cs2 frag movie", "cs2 fragmovie", "cs2 montage", "cs2 edit",
    # хайлайты и мувики
    "cs2 хайлайты", "кс2 лучшие моменты", "cs2 мувик", "кс2 мувик", "cs2 frag movie", "кс2 эйс", "кс2 клатч",
    "кс2 смешные моменты", "кс2 фейлы", "фейсит кс2 моменты",
    # обзоры
    "кс2 обзор обновления", "cs2 обзор", "кс2 новая операция", "кс2 обзор карты",
    # лайфхаки и гайды
    "кс2 лайфхаки", "кс2 фишки", "cs2 гайд", "раскидка гранат cs2", "кс2 мувмент", "кс2 баги", "кс2 настройки",
    "как поднять эло кс2",
    # ещё темы — чтобы новых видео хватало надолго
    "кс2 приколы", "кс2 угар", "кс2 жиза", "кс2 рофл", "кс2 тролль", "кс2 читеры спалились", "кс2 топ моменты",
    "кс2 история", "кс2 эксперимент", "кс2 мифы", "кс2 пасхалки", "кс2 скины обзор", "кс2 обновление что нового",
    "кс2 нож", "кс2 awp", "кс2 дигл", "кс2 ваншот", "кс2 1 vs 5", "кс2 рандомы", "кс2 напарники", "кс2 премьер угар",
    "cs2 awp montage", "cs2 deagle montage",
]
# английское название — берём, только если это мувик/монтаж (там обычно музыка без речи)
MOVIE_WORDS = ["movie", "montage", "fragmovie", "frag movie", "edit", "мувик"]
BAD_WORDS = ["чит", "cheat", "hvh", "хвх", "wallhack", "aimbot", "софт", "standoff", "стандофф", "стендофф",
             "valorant", "валорант", "fortnite", "roblox", "minecraft", "кейс", "case opening", "открыт",
             "казино", "casino", "рулет", "ставк", "промокод", "стрим", "stream", "twitch", "kick",
             "реакц", "reaction"]
CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")   # китайский, японский, корейский
VIDEO_MIN, VIDEO_MAX = 60, 25 * 60   # 1–25 минут: длиннее — долго качать и расшифровывать на сервере GitHub
TIME_BUDGET = float(os.getenv("TIME_BUDGET_MIN") or 130) * 60   # после стольких секунд новые видео не начинаем
YT_BLOCK_HINT = ("YouTube не пускает сервер GitHub («подтвердите, что вы не бот»). Добавь секрет YT_COOKIES — "
                 "см. README, раздел «YouTube не пускает».")
T0 = time.time()


# ───────────────────────────── общее ─────────────────────────────

def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), redact(str(msg)), flush=True)


def redact(text: str) -> str:
    """Вырезает секреты из текста (адрес Telegram с токеном может попасть в текст ошибки)."""
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID", "GEMINI_API_KEY", "GEMINI_API_KEY_2",
                 "OPENROUTER_API_KEY"):
        v = os.getenv(name)
        if v and len(v) > 6:
            text = text.replace(v, f"<{name}>")
    return text


def load_dotenv(path: Path) -> None:
    """Локально секреты — в .env (в Actions — в Secrets). Края обрезаем: перенос строки в токене ломает адрес."""
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID", "GEMINI_API_KEY", "GEMINI_API_KEY_2", "OPENROUTER_API_KEY"):
        if os.getenv(k):
            os.environ[k] = os.environ[k].strip()


def ffmpeg_exe() -> str:
    """Системный ffmpeg (в Actions — через apt); локально на Windows — из пакета imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        sys.exit("Не найден ffmpeg: установи его (https://ffmpeg.org) или pip install imageio-ffmpeg")


def run_ffmpeg(args: list[str], what: str) -> subprocess.CompletedProcess:
    """ffmpeg из корня репозитория (пути в фильтрах — относительные, без «C:» и кириллицы)."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-y", *args], cwd=ROOT, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg ({what}) упал: {p.stderr.decode('utf-8', 'replace').strip()[-1200:]}")
    return p


@dataclass
class Probe:
    duration: float
    has_audio: bool
    width: int = 0
    height: int = 0


def probe(path: Path) -> Probe:
    """Длина, наличие звука и размер кадра — из вывода `ffmpeg -i` (ffprobe есть не везде)."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True)
    s = p.stderr.decode("utf-8", "replace")
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", s)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0
    wh = re.search(r"Video:.*?, (\d{2,5})x(\d{2,5})", s)
    return Probe(dur, "Audio:" in s, int(wh.group(1)) if wh else 0, int(wh.group(2)) if wh else 0)


def tc(t: float) -> str:
    return f"{int(t) // 60}:{int(t) % 60:02d}"


def load_state() -> dict:
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        st = {}
    if not isinstance(st, dict) or not isinstance(st.get("videos"), dict):
        st = {"videos": {}}
    return st


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ───────────────────────────── 0–1. поиск и скачивание ─────────────────────────────

def ytdlp_opts(**extra) -> dict:
    """Общие настройки yt-dlp. YT_COOKIES (необязательный секрет) — если YouTube не пускает сервер GitHub."""
    o = {"quiet": True, "no_warnings": True, "noprogress": True,
         # новые версии yt-dlp решают задачи YouTube через JavaScript: Deno или Node (Node стоит на серверах GitHub)
         "js_runtimes": {"deno": {}, "node": {}}, **extra}
    global _COOKIES_LOGGED
    c = os.getenv("YT_COOKIES", "").strip()
    if c:
        TEMP.mkdir(exist_ok=True)
        lines = c.replace("\r\n", "\n").split("\n")
        if not lines[0].startswith(("# Netscape", "# HTTP Cookie")):
            lines.insert(0, "# Netscape HTTP Cookie File")    # yt-dlp требует этот заголовок первой строкой
        # строка куки — 7 полей через табуляцию; если при копировании табы стали пробелами — чиним
        fixed = [ln if ln.startswith("#") or "\t" in ln or not ln.strip() else "\t".join(ln.split(None, 6))
                 for ln in lines]
        (TEMP / "cookies.txt").write_text("\n".join(fixed) + "\n", encoding="utf-8")
        o["cookiefile"] = str(TEMP / "cookies.txt")
        if not _COOKIES_LOGGED:   # в журнал — только сводка, без значений кук
            yt = [ln for ln in fixed if "youtube.com" in ln and not ln.startswith("#")]
            names = {ln.split("\t")[5] for ln in yt if ln.count("\t") >= 6}
            login = any(n in names for n in ("SID", "SAPISID", "__Secure-3PSID", "LOGIN_INFO"))
            log(f"   куки YouTube: строк {len(fixed)}, записей youtube.com {len(yt)}, "
                f"вход в аккаунт: {'да' if login else 'НЕТ — куки без входа, YouTube их не примет'}")
            _COOKIES_LOGGED = True
    elif not _COOKIES_LOGGED:
        log("   секрета YT_COOKIES нет (или он пустой)")
        _COOKIES_LOGGED = True
    return o


_COOKIES_LOGGED = False


def search_videos(state: dict, limit: int = 8) -> list[dict]:
    """Видео про CS2, которых ещё не было. Популярные — выше, но с перемешиванием, чтобы каждый запуск
    приносил разное."""
    import yt_dlp
    found: dict[str, dict] = {}
    cams = state.get("webcam_channels") or {}
    errors = []
    queries = random.sample(SEARCH_QUERIES, k=6)
    with yt_dlp.YoutubeDL(ytdlp_opts(extract_flat=True, playlistend=20)) as y:
        for q in queries:
            url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(q)}"
            try:
                res = y.extract_info(url, download=False) or {}
            except Exception as e:
                errors.append(str(e))
                log(f"   поиск «{q}» не удался: {type(e).__name__}: {str(e)[:150]}")
                continue
            for e in res.get("entries") or []:
                vid, title = e.get("id"), e.get("title") or ""
                low = f"{title} {e.get('channel') or ''}".lower()
                if (not vid or vid in state["videos"] or vid in found
                        or CJK.search(title)                                   # иероглифы в названии
                        or cams.get(e.get("channel") or "", 0) >= WEBCAM_CHANNEL_LIMIT   # канал с вебкой
                        or (not re.search("[а-яё]", low) and not any(w in low for w in MOVIE_WORDS))
                        or not VIDEO_MIN <= int(e.get("duration") or 0) <= VIDEO_MAX
                        or any(w in low for w in BAD_WORDS)):
                    continue
                found[vid] = {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "title": title,
                              "channel": e.get("channel") or "", "views": int(e.get("view_count") or 0)}
    if len(errors) == len(queries):
        raise RuntimeError(YT_BLOCK_HINT if is_yt_block(" ".join(errors)) else f"поиск YouTube не работает: {errors[0][:300]}")
    best = sorted(found.values(), key=lambda v: v["views"], reverse=True)[:limit * 4]
    random.shuffle(best)
    return best[:limit]


def is_yt_block(text: str) -> bool:
    t = text.lower()
    return any(w in t for w in ("not a bot", "sign in to confirm", "confirm you", "http error 429", "too many requests"))


def download(url: str) -> tuple[Path, dict]:
    """Качает в temp/source.mp4. Для YouTube возвращает и сведения о видео (название, автор)."""
    TEMP.mkdir(exist_ok=True)
    out = TEMP / "source.mp4"
    for old in TEMP.glob("source.*"):
        old.unlink()
    info: dict = {}
    if "drive.google.com" in url or "docs.google.com" in url:
        import gdown
        if not gdown.download(url, str(out), quiet=True, fuzzy=True):
            raise RuntimeError("gdown не скачал файл — проверь доступ «всем, у кого есть ссылка»")
    elif re.search(r"\.(mp4|mov|mkv|webm)(\?|$)", url, re.I):
        with requests.get(url, stream=True, timeout=60, headers={"User-Agent": UA}) as r:
            r.raise_for_status()
            with open(out, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    f.write(chunk)
    else:
        import yt_dlp
        opts = ytdlp_opts(format="bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
                          outtmpl=str(TEMP / "source.%(ext)s"), merge_output_format="mp4", noplaylist=True,
                          ffmpeg_location=ffmpeg_exe())
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(url, download=True) or {}
        except Exception as e:
            raise RuntimeError(YT_BLOCK_HINT if is_yt_block(str(e)) else f"yt-dlp: {str(e)[:300]}") from e
        got = next((p for p in TEMP.glob("source.*") if p.suffix != ".part"), None)
        if not got:
            raise RuntimeError("yt-dlp ничего не скачал")
        if got != out:
            got.replace(out)
    if not out.exists() or out.stat().st_size < 100_000:
        raise RuntimeError("скачанный файл пустой или слишком маленький — это точно ссылка на видео?")
    return out, info


# ───────────────────────────── 2. расшифровка ─────────────────────────────

def transcribe(source: Path, cache: Path) -> tuple[list[dict], str, float]:
    """Whisper → (фразы [{start, end, text, words}], язык видео, уверенность). Кэш — чтобы не расшифровывать дважды."""
    if cache.exists():
        d = json.loads(cache.read_text(encoding="utf-8"))
        return (d, "", 0.0) if isinstance(d, list) else (d["segs"], d.get("lang", ""), d.get("prob", 0.0))
    log(f"   расшифровка речи (Whisper {WHISPER_MODEL})…")
    t0 = time.time()
    # звук достаёт ffmpeg (16 кГц, моно) и отдаёт Whisper готовым массивом: так не зависим от библиотеки PyAV,
    # у новых версий которой Whisper падает («open() got an unexpected keyword argument 'metadata_errors'»)
    import numpy as np
    p = run_ffmpeg(["-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"], "звук для Whisper")
    audio = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    segs, info = whisper().transcribe(audio, word_timestamps=True, vad_filter=True, beam_size=1)
    log(f"   язык видео: {info.language} ({info.language_probability:.0%})")
    out = [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip(),
            "words": [[round(w.start, 2), round(w.end, 2), w.word.strip()] for w in (s.words or [])]} for s in segs]
    cache.write_text(json.dumps({"segs": out, "lang": info.language, "prob": float(info.language_probability)},
                                ensure_ascii=False), encoding="utf-8")
    log(f"   фраз: {len(out)}, {time.time() - t0:.0f} с")
    return out, info.language, float(info.language_probability)


_WHISPER = None


def whisper():
    """Модель Whisper загружается один раз за запуск."""
    global _WHISPER
    if _WHISPER is None:
        from faster_whisper import WhisperModel
        _WHISPER = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _WHISPER


def speech_language(source: Path, st: float, en: float) -> tuple[float, str]:
    """(доля речи в куске, язык речи). Речь ищет детектор Silero VAD, язык — Whisper по самим кускам речи.
    Без речи (только игра/музыка) — (0, '')."""
    import numpy as np
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    p = run_ffmpeg(["-ss", f"{st:.3f}", "-t", f"{en - st:.3f}", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
                    "-f", "s16le", "-"], "звук куска")
    audio = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    if len(audio) < 16000:
        return 0.0, ""
    stamps = get_speech_timestamps(audio, vad_options=VadOptions(threshold=0.6, min_speech_duration_ms=300))
    ratio = sum(x["end"] - x["start"] for x in stamps) / len(audio)
    if ratio < 0.03:
        return ratio, ""
    speech = np.concatenate([audio[x["start"]:x["end"]] for x in stamps])
    lang, _prob, _all = whisper().detect_language(speech[:16000 * 30])
    return ratio, lang


def transcript_text(segs: list[dict], a: float, b: float, shift: float = 0.0) -> str:
    """Расшифровка куска [a; b] строками «[мм:сс] фраза» (время — от shift)."""
    return "\n".join(f"[{tc(s['start'] - shift)}] {s['text']}" for s in segs if s["end"] > a and s["start"] < b)


def cover_boxes(raw) -> list[tuple[float, float, float, float]]:
    """Прямоугольники от Gemini (доли кадра) → проверенные (x, y, w, h) с запасом 2 %. Мусор отбрасываем."""
    out = []
    for b in raw if isinstance(raw, list) else []:
        if not isinstance(b, dict):
            continue
        x, y, w, h = (num(b.get(k), -1) for k in ("x", "y", "w", "h"))
        if max(x, y, w, h) > 1.5:          # прислала в процентах или тысячных — приводим к долям
            x, y, w, h = (v / (100 if max(x, y, w, h) <= 100 else 1000) for v in (x, y, w, h))
        if min(x, y) < -0.05 or w <= 0.02 or h <= 0.02 or w * h > 0.35:
            continue                       # кривые или слишком большие — такое не размываем
        x, y = max(0.0, x - 0.02), max(0.0, y - 0.02)
        w, h = min(1.0 - x, w + 0.04), min(1.0 - y, h + 0.04)
        out.append((round(x, 3), round(y, 3), round(w, 3), round(h, 3)))
    return out[:4]


def snap(segs: list[dict], start: float, end: float) -> tuple[float, float]:
    """Двигает границы к началу/концу фраз, чтобы ролик не начинался и не обрывался на полуслове."""
    if not segs:
        return start, end
    inside = [s for s in segs if s["end"] > start + 0.3 and s["start"] < end - 0.3]
    if not inside:
        return start, end
    st = min(start, inside[0]["start"]) if inside[0]["start"] < start + 2 else start
    en = max(end, inside[-1]["end"]) if inside[-1]["end"] < end + 4 else end
    return max(0.0, st - 0.2), en + 0.4


# ───────────────────────────── 3–4. ИИ: разведка и «человеческий» вердикт ─────────────────────────────

# 03.12: gemini-3.8-flash почти всё время 503/504, flash-lite-latest — 404 (нет такой) → стабильная первой
GEMINI_MODELS = ["gemini-3.5-flash", "gemini-3.7-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"]

SCOUT = """Ты — монтажёр вирусных роликов про CS2 для русского TikTok и сам фанат CS. Тебе дали кусок видео
(со звуком) и расшифровку речи с таймкодами (время — от начала этого куска). Найди до {n} фрагментов
по {lo:.0f}–{hi:.0f} секунд, каждый из которых САМ ПО СЕБЕ законченный ролик с сутью:
- гайд/лайфхак/фишка/раскидка: понятно, ЧТО показывают и ЗАЧЕМ, есть вывод или результат;
- мувик/фраг-мувик: самый сочный отрезок — фраги под музыку целиком, с началом и концом связки;
- хайлайт/клатч/эйс/смешное/баг: есть завязка и развязка, ясно, что произошло;
- обзор (обновление, карта, скин, операция): одна новость/мысль целиком, с объяснением.
Не бери: ЗАСТАВКУ/ИНТРО канала (логотип, анимация названия), приветствия, «подписывайтесь», рекламу, перечисление без объяснения, середину мысли без начала,
куски с АНГЛИЙСКОЙ речью, куски, где говорит стример (чат, донаты, алерты стрима),
куски, где В КАДРЕ ВЕБКА — лицо или руки человека (даже маленькое окошко в углу): нужны чистые кадры игры;
куски, где на экране ИЕРОГЛИФЫ (китайские, японские, корейские надписи) или аниме-вставки.
Русская речь за кадром (ютубер рассказывает) — можно; без речи (игра, музыка) — можно.
start — с начала фразы, где начинается мысль (никакой долгой раскачки), end — когда мысль договорена.
Для каждого: start, end (секунды от начала куска), kind, what (одной фразой, о чём), hook (что зацепит в первые
3 секунды), why_watch (почему досмотрят), score 1–10 (строго, как зритель)."""

SCOUT_SCHEMA = {"type": "object", "required": ["segments"], "properties": {"segments": {"type": "array", "items": {
    "type": "object", "required": ["start", "end", "kind", "what", "hook", "why_watch", "score"],
    "properties": {"start": {"type": "number"}, "end": {"type": "number"}, "kind": {"type": "string"},
                   "what": {"type": "string"}, "hook": {"type": "string"}, "why_watch": {"type": "string"},
                   "score": {"type": "integer"}}}}}}

VERDICT = """Ты — фокус-группа из 4 зрителей русского TikTok. Вам попался этот ролик про CS2 (видео со звуком;
ниже расшифровка). Каждый смотрит честно, как живой человек, и решает, досмотрел бы он до конца или свайпнул:
  1) «Школьник» — 14–16 лет, играет в CS2 каждый день, любит угар, мемы, жёсткие фраги;
  2) «Фанат про-сцены» — 18–25, смотрит турниры, ценит скилл, клатчи, фишки и пользу;
  3) «Казуал» — 20–30, играет пару раз в неделю после работы, ему нужно понятно и быстро;
  4) «Девушка, которая не играет» — смотрит, если смешно или эмоционально, игровые термины ей непонятны.
Цель — ролик, который наберёт МАКСИМУМ просмотров: цепляет в первые 2 секунды и держит до конца.
- panel: для каждого из 4 — who (кто), score 1–10 (строго: 9–10 переслал бы другу, 7–8 досмотрел, ≤6 свайп),
  finish (досмотрел бы до конца), comment (1 фраза от первого лица: что зацепило или почему свайпнул).
- feeling: общий вывод группы одной-двумя фразами по-человечески («угар, все досмотрели», «скучно, мямлит»).
- liked: понравился ли ролик большинству.
- would_finish: досмотрело бы большинство.
- clear: понятно ли без остального видео (нет «как я говорил выше», не обрывается на середине мысли).
  Если слышна английская речь или это стрим (чат, донаты, алерты) — clear=false.
- webcam: true, если ХОТЯ БЫ НА СЕКУНДУ в кадре видна вебка — лицо, голова или руки человека (окошко в углу,
  камера во весь экран, руки на клавиатуре). Голос за кадром без лица — это не вебка (false).
- foreign_text: true, если хоть на секунду на экране ИЕРОГЛИФЫ (китайские, японские, корейские надписи) или
  аниме-вставки. Обычный интерфейс игры и английские слова в игре — не считаются (false).
- score: средняя оценка группы 1–10.
- trim_start, trim_end: сколько секунд отрезать в начале/конце, если там лишнее (0 — ничего). Если в начале
  заставка/интро канала, логотип, «всем привет» — trim_start до её конца, ролик должен сразу цеплять.
- punch_at: секунда от начала ролика, где ГЛАВНЫЙ момент (фраг, панчлайн, самый важный показ) — там будет
  плавный зум. Нет такого момента — -1.
- callouts: 1–2 короткие надписи поверх ролика в сильные моменты, чтобы удержать внимание: at — секунда от
  начала ролика, text — 1–3 слова ЗАГЛАВНЫМИ («КАК?!», «ЖЕСТЬ», «СМОТРИ СЮДА», «1 ПАТРОН», «ЭЙС»). Не повторяй
  заголовок. Нет хороших моментов — [].
- title: хук-заголовок на русском, 3–7 слов, ЗАГЛАВНЫМИ, живой сленг CS2, про суть ролика, чтобы захотелось
  досмотреть. 1–3 самых цепляющих слова оберни в *звёздочки* — они будут ЖЁЛТЫМИ, остальные белыми:
  «*ЛУЧШИЕ* МОМЕНТЫ В CS2 КОТОРЫЕ ПОВЕРГНУТ В *ШОК*», «*1 В 4* С ДИГЛА», «*90%* ИГРОКОВ НЕ ЗНАЮТ *ЭТО*».
  Без эмодзи и кавычек.
- description: 1–2 живых предложения для поста + хэштеги #cs2 #кс2 #counterstrike2 и 1–3 по теме.
{taste}"""

VERDICT_SCHEMA = {"type": "object",
                  "required": ["panel", "feeling", "liked", "would_finish", "clear", "webcam", "foreign_text",
                               "score", "trim_start", "trim_end", "punch_at", "callouts", "title", "description"],
                  "properties": {
                      "panel": {"type": "array", "items": {
                          "type": "object", "required": ["who", "score", "finish", "comment"],
                          "properties": {"who": {"type": "string"}, "score": {"type": "integer"},
                                         "finish": {"type": "boolean"}, "comment": {"type": "string"}}}},
                      "feeling": {"type": "string"}, "liked": {"type": "boolean"},
                      "would_finish": {"type": "boolean"}, "clear": {"type": "boolean"},
                      "webcam": {"type": "boolean"}, "foreign_text": {"type": "boolean"},
                      "score": {"type": "integer"}, "trim_start": {"type": "number"}, "trim_end": {"type": "number"},
                      "punch_at": {"type": "number"},
                      "callouts": {"type": "array", "items": {
                          "type": "object", "required": ["at", "text"],
                          "properties": {"at": {"type": "number"}, "text": {"type": "string"}}}},
                      "title": {"type": "string"}, "description": {"type": "string"}}}

PAUSED = False   # пауза: state["paused"] (команды «пауза»/«старт» в Telegram) — готовим в очередь, не отправляем
QUEUE_MAX = 40   # сколько роликов держать в очереди на паузе (лучшие по оценке)
TASTE = ""   # правила «что заходит у этого автора» — выучены по статистике TikTok и оценкам (feedback.learn)


def taste_block() -> str:
    return (f"\nЧТО ЗАХОДИТ У ЭТОГО АВТОРА (выучено по его просмотрам в TikTok и отзывам — учитывай строго):\n{TASTE}"
            if TASTE else "")


def proxy(source: Path, start: float, dur: float, out: Path, height: int = 360, fps: int = 2) -> Path:
    """Лёгкая копия куска для Gemini (она и так смотрит ~1 кадр в секунду): 10 минут ≈ 5–8 МБ."""
    run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source), "-vf", f"scale=-2:{height},fps={fps}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "34", "-c:a", "aac", "-b:a", "32k", "-ac", "1",
                str(out)], "превью для Gemini")
    return out


class AI:
    """Gemini (1–2 бесплатных ключа, перебор моделей) → запасной OpenRouter :free (только по тексту расшифровки).
    Лимит/нет модели (4xx) — модель отдыхает до конца запуска; перегрузка (5xx) — пропускаем только этот раз."""

    def __init__(self):
        self.gemini, self.types = [], None
        keys = [k for k in (os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_2")) if k]
        if keys:
            from google import genai
            from google.genai import types
            self.types = types
            # 90 с на ответ: дольше Gemini «висит» только при перегрузке (видели 504 через 4 минуты)
            self.gemini = [genai.Client(api_key=k, http_options=types.HttpOptions(timeout=90_000)) for k in keys]
        self.or_key = os.getenv("OPENROUTER_API_KEY", "")
        self.or_models: list[str] | None = None
        self.dead: set[str] = set()
        self.answers = 0                  # сколько раз ИИ ответил за запуск
        self.fails: dict[str, int] = {}   # сколько раз подряд модель была перегружена (5xx)
        self.errors: list[str] = []       # последние ошибки ИИ (для сообщения в Telegram)

    def ready(self) -> bool:
        return bool(self.gemini or self.or_key)

    def ask(self, system: str, schema: dict, text: str, video: Path | None = None, low_res: bool = False) -> dict | None:
        return self._gemini(system, schema, text, video, low_res) or self._openrouter(system, schema, text)

    def _gemini(self, system: str, schema: dict, text: str, video: Path | None, low_res: bool = False) -> dict | None:
        if not self.gemini:
            return None
        t = self.types
        parts = ([t.Part.from_bytes(data=video.read_bytes(), mime_type="video/mp4")] if video else []) + [text]
        extra = {"media_resolution": t.MediaResolution.MEDIA_RESOLUTION_LOW} if low_res else {}
        # low_res: 10 минут видео ≈ 60 тыс. токенов вместо ≈ 170 тыс. — влезает в бесплатный лимит Gemini
        conf = t.GenerateContentConfig(system_instruction=system, temperature=0.5,
                                       response_mime_type="application/json", response_schema=schema, **extra)
        for m in GEMINI_MODELS:                   # сначала лучшая модель на всех ключах, потом следующая
            for ci, client in enumerate(self.gemini):
                key = f"g{ci}:{m}"
                if key in self.dead:
                    continue
                try:
                    r = client.models.generate_content(model=m, contents=parts, config=conf)
                    d = json.loads(r.text or "")
                    d["model"] = f"{m}, ключ {ci + 1}"
                    self.answers += 1
                    self.fails[key] = 0
                    return d
                except Exception as e:
                    code = getattr(e, "code", 0) or 0
                    self.errors = (self.errors + [f"Gemini {m}: {type(e).__name__} {code or ''} {str(e)[:120]}"])[-5:]
                    self.fails[key] = self.fails.get(key, 0) + 1
                    text = str(e)
                    per_day = "PerDay" in text or "per day" in text.lower() or "limit: 0" in text
                    if code == 429 and not per_day and self.fails[key] <= 2:
                        # лимит запросов В МИНУТУ — через полминуты проходит; ждём и пробуем эту же модель снова
                        log(f"   Gemini {m}: лимит в минуту — жду 35 с")
                        time.sleep(35)
                        try:
                            r = client.models.generate_content(model=m, contents=parts, config=conf)
                            d = json.loads(r.text or "")
                            d["model"] = f"{m}, ключ {ci + 1}"
                            self.answers += 1
                            self.fails[key] = 0
                            return d
                        except Exception as e2:
                            log(f"   Gemini {m}: снова {type(e2).__name__} {getattr(e2, 'code', '') or ''}")
                    # лимит в день / нет модели (4xx) — до конца запуска; перегрузка (5xx) — после 2 раз подряд
                    if not (isinstance(code, int) and code >= 500) or self.fails[key] >= 2:
                        self.dead.add(key)
                    log(f"   Gemini {m} (ключ {ci + 1}): {type(e).__name__} {code or ''} — дальше")
        return None

    def _openrouter(self, system: str, schema: dict, text: str) -> dict | None:
        """Запасной путь без видео: бесплатные текстовые модели OpenRouter читают расшифровку."""
        if not self.or_key:
            return None
        if self.or_models is None:
            try:
                data = requests.get("https://openrouter.ai/api/v1/models", timeout=30).json()["data"]
                self.or_models = [m["id"] for m in data if m["id"].endswith(":free")][:8]
            except (requests.RequestException, ValueError, KeyError):
                self.or_models = []
        fields = ", ".join(schema.get("required", []))
        for m in self.or_models:
            if m in self.dead:
                continue
            try:
                r = requests.post("https://openrouter.ai/api/v1/chat/completions", timeout=180,
                                  headers={"Authorization": f"Bearer {self.or_key}"},
                                  json={"model": m, "messages": [
                                      {"role": "system", "content": system + "\nВидео не видно — суди по расшифровке."},
                                      {"role": "user", "content": f"{text}\n\nОтветь ТОЛЬКО JSON с полями: {fields}."}]})
                d = json.loads(re.search(r"\{.*\}", r.json()["choices"][0]["message"]["content"] or "", re.S).group(0))
                if not all(k in d for k in schema.get("required", [])):
                    raise ValueError("не все поля")
                d["model"] = m
                self.answers += 1
                return d
            except Exception as e:
                self.dead.add(m)
                log(f"   OpenRouter {m}: {type(e).__name__} — дальше")
        return None


def num(x, default: float = 0.0) -> float:
    """Число из ответа ИИ (бывает строкой «8» или «8/10»)."""
    try:
        return float(x)
    except (TypeError, ValueError):
        m = re.search(r"-?\d+(?:\.\d+)?", str(x or ""))
        return float(m.group(0)) if m else default


def truthy(x) -> bool:
    return x is True or str(x).strip().lower() in ("true", "1", "yes", "да")


def scout(ai: AI, source: Path, segs: list[dict], dur_all: float, lo: float, hi: float, need: int) -> list[dict]:
    """Разведка: видео кусками по 10 минут → кандидаты [{start, end, what, score, …}] (время — от начала видео)."""
    cands: list[dict] = []
    chunk = 600.0
    k = 0
    while k * chunk < dur_all:
        a = k * chunk
        b = min(dur_all, a + chunk + 30)          # +30 с внахлёст: мысль на стыке не потеряется
        k += 1
        if b - a < lo:
            break
        text = f"Расшифровка речи:\n{transcript_text(segs, a, b, a) or '(речи нет)'}"
        vid = proxy(source, a, b - a, TEMP / f"scout{k}.mp4") if ai.gemini else None
        d = ai.ask(SCOUT.format(n=max(3, need), lo=lo, hi=hi) + taste_block(), SCOUT_SCHEMA, text, vid, low_res=True)
        if not d:
            log(f"   разведка {tc(a)}–{tc(b)}: ИИ не ответил")
            continue
        short = 0
        for s in d.get("segments") or []:
            if not isinstance(s, dict):
                continue
            st, en = a + num(s.get("start"), -1), a + num(s.get("end"), -1)
            s["score"] = num(s.get("score"))
            if st < a or st >= b - 1:      # Gemini ошиблась со временем (бывает «20:12» в 19-минутном видео)
                short += 1
                continue
            en = min(en, b, dur_all)
            if en - st < lo * 0.7 or en <= st:
                short += 1
                continue
            cands.append({**s, "start": st, "end": en})
        log(f"   разведка {tc(a)}–{tc(b)} ({d['model']}): кандидатов {len(d.get('segments') or [])}"
            + (f", отброшено (короче {lo * 0.7:.0f} с или время за концом видео): {short}" if short else ""))
    return sorted(cands, key=lambda c: c.get("score", 0), reverse=True)


def verdict(ai: AI, source: Path, segs: list[dict], st: float, en: float, tag: str) -> dict | None:
    """«Человеческий фактор»: ИИ смотрит сам ролик как обычный зритель и честно говорит, зашло ли и почему."""
    text = f"Расшифровка ролика:\n{transcript_text(segs, st, en, st) or '(речи нет)'}"
    vid = proxy(source, st, en - st, TEMP / f"{tag}.mp4", height=480, fps=5) if ai.gemini else None
    return ai.ask(VERDICT.replace("{taste}", taste_block()), VERDICT_SCHEMA, text, vid)


# ───────────────────────────── 5. монтаж ─────────────────────────────

ALLOWED = re.compile(r"[^0-9A-Za-zА-Яа-яЁё .,!?:;\"'«»()\-–—%+#&/]")


def font_path() -> str:
    """Шрифт: assets/font.ttf (Montserrat Bold качается в workflow); запасной — DejaVu Sans Bold."""
    if (ASSETS / "font.ttf").exists():
        return "assets/font.ttf"
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"):
        if Path(f).exists():
            return f
    raise RuntimeError("нет шрифта с кириллицей: положи assets/font.ttf")


def _font_file(font: str) -> str:
    return font if font.startswith("/") else str(ROOT / font)


def wrap_title(text: str, font: str) -> tuple[list[str], int]:
    """Перенос по словам: строка уже TITLE_MAX_W px (меряем настоящим шрифтом). Не влезает в 3 строки —
    уменьшаем шрифт; совсем не влезает — обрезаем с «…»."""
    from PIL import ImageFont
    text = re.sub(r"\s+", " ", ALLOWED.sub("", text)).strip().upper()
    if not text:
        return [], TITLE_SIZE
    size = TITLE_SIZE
    while True:
        f = ImageFont.truetype(_font_file(font), size)
        lines: list[str] = []
        for word in text.split(" "):
            if lines and f.getlength(f"{lines[-1]} {word}") <= TITLE_MAX_W:
                lines[-1] += f" {word}"
            else:
                while f.getlength(word) > TITLE_MAX_W and len(word) > 1:
                    word = word[:-1]
                lines.append(word)
        if 1 < len(lines) <= TITLE_MAX_LINES:   # выравниваем: строки примерно одной ширины, без «висящего» слова
            words, n = text.split(" "), len(lines)
            target = f.getlength(text) / n
            bal, cur = [], ""
            for w in words:
                cand = f"{cur} {w}".strip()
                if cur and f.getlength(cand) > target * 1.08 and len(bal) < n - 1:
                    bal.append(cur)
                    cur = w
                else:
                    cur = cand
            bal.append(cur)
            if all(f.getlength(x) <= TITLE_MAX_W for x in bal) and len(bal) == n:
                lines = bal
        if len(lines) <= TITLE_MAX_LINES or size <= TITLE_MIN_SIZE:
            break
        size -= 4
    if len(lines) > TITLE_MAX_LINES:
        lines = lines[:TITLE_MAX_LINES]
        while lines[-1] and f.getlength(lines[-1] + "…") > TITLE_MAX_W:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines, size


YELLOW, WHITE = "&H00D7FF&", "&HFFFFFF&"   # цвета ASS пишутся как BGR: жёлтый #FFD700, белый


CALLOUT_SIZE, CALLOUT_Y, CALLOUT_LEN = 96, 1360, 1.6   # надписи по ходу ролика: размер, высота (под видео), длина


def ass_time(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def callout_line(t: float, text: str) -> str:
    """Надпись «КАК?!» в момент t: под видео, жёлтая, «выпрыгивает» и гаснет."""
    w = re.sub(r"\s+", " ", ALLOWED.sub("", text)).strip().upper()
    if not w:
        return ""
    fx = "{\\an5\\pos(540," + str(CALLOUT_Y) + ")\\fad(120,250)\\fscx135\\fscy135\\t(0,180,\\fscx100\\fscy100)}"
    return f"Dialogue: 1,{ass_time(t)},{ass_time(t + CALLOUT_LEN)},C,,0,0,0,,{fx}{w}\n"


def make_title_ass(title: str, font: str, out: Path,
                   callouts: list | None = None) -> tuple[Path, list[str], int] | None:
    """Заголовок в формате .ass: слова в *звёздочках* — жёлтые, остальные — белые (если звёздочек нет — жёлтые
    первое и последнее слово и слова с цифрами). Перенос строк — wrap_title (меряем настоящим шрифтом)."""
    from PIL import ImageFont
    words, flags, inside = [], [], False
    for tok in str(title or "").replace("*", " * ").split():
        if tok == "*":
            inside = not inside
            continue
        w = re.sub(r"\s+", "", ALLOWED.sub("", tok)).upper()
        if w:
            words.append(w)
            flags.append(inside)
    if not words:
        return None
    if not any(flags):
        flags = [i in (0, len(words) - 1) or bool(re.search(r"\d", w)) for i, w in enumerate(words)]
    lines, size = wrap_title(" ".join(words), font)
    k, parts = 0, []
    for line in lines:
        cur = []
        for w in line.split(" "):
            yellow = flags[k] if k < len(flags) else False
            cur.append(f"{{\\c{YELLOW if yellow else WHITE}}}{w.replace('{', '').replace('}', '')}")
            k += 1
        parts.append(" ".join(cur))
    family = ImageFont.truetype(_font_file(font), 20).getname()[0]
    pop = "{\\fad(250,0)\\fscx115\\fscy115\\t(0,300,\\fscx100\\fscy100)}"   # плавно и чуть «выпрыгивает»
    out.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        f"Style: T,{family},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,1,0,1,7,4,8,"
        f"40,40,{TITLE_Y},1\n"
        f"Style: C,{family},{CALLOUT_SIZE},{YELLOW},&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,2,0,1,8,4,5,"
        f"40,40,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        f"Dialogue: 0,0:00:00.00,9:00:00.00,T,,0,0,0,,{pop}" + "\\N".join(parts) + "\n"
        + "".join(callout_line(t, txt) for t, txt in (callouts or [])), encoding="utf-8")
    return out, lines, size


def make_subs(segs: list[dict], st: float, en: float, font: str, out: Path) -> Path | None:
    """Субтитры .ass по словам Whisper: по 2–4 слова, крупно, белым с обводкой, под видео.
    В TikTok многие смотрят без звука — без субтитров суть гайда теряется."""
    from PIL import ImageFont
    words = [w for s in segs for w in s.get("words") or [] if w[1] > st and w[0] < en and w[2]]
    if not words:
        return None
    family = ImageFont.truetype(_font_file(font), 20).getname()[0]

    def ts(t: float) -> str:
        t = max(0.0, t)
        return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"

    lines, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= 4 or (len(cur) >= 2 and re.search(r"[.,!?…:;]$", w[2])):
            lines.append(cur)
            cur = []
    if cur:
        lines.append(cur)
    events = []
    for i, ln in enumerate(lines):
        a = ln[0][0] - st
        b = (lines[i + 1][0][0] - st) if i + 1 < len(lines) else ln[-1][1] - st + 0.3
        b = min(b, ln[-1][1] - st + 0.6)
        txt = re.sub(r"[{}\\]", "", " ".join(x[2] for x in ln)).strip()
        if txt and b > a:
            events.append(f"Dialogue: 0,{ts(a)},{ts(b)},Sub,,0,0,0,,{txt}")
    out.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Sub,{family},{SUB_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,"
        f"60,60,{H - SUB_BOTTOM},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + "\n".join(events) + "\n", encoding="utf-8")
    return out


def find_banner() -> Path | None:
    for name in ("banner.mp4", "banner.png"):
        if (ASSETS / name).exists():
            return ASSETS / name
    return None


def render(source: Path, start: float, dur: float, title: str, out: Path, banner_position: str,
           subs: Path | None = None, credit: str = "", punch: float | None = None,
           cover: list | None = None, callouts: list | None = None, crf: int = CRF) -> Path:
    """Монтаж одной командой ffmpeg: фон (растянут + boxblur + затемнение) + видео 1080×608 по центру со вспышкой
    на старте и наездом на главный момент (punch — секунда от начала клипа) → заголовок (проявляется) → полоска
    прогресса → баннер (стоп-кадр посередине) → затухание в конце → loudnorm → x264/aac, файл < 50 МБ."""
    src = probe(source)
    font = font_path()
    inputs = ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source)]
    # посторонние блоки поверх игры (вебка, чат) размываем: вырезаем участок, сильно размываем, кладём на место
    fc = [f"[0:v]fps={FPS}[c0]"]
    for i, (x, y, w, h) in enumerate(cover or []):
        fc += [f"[c{i}]split=2[cm{i}][cc{i}]",
               f"[cc{i}]crop=w=iw*{w}:h=ih*{h}:x=iw*{x}:y=ih*{y},"
               f"boxblur=luma_radius='min(w,h)/5':luma_power=3:chroma_radius='min(cw,ch)/5':chroma_power=3[cb{i}]",
               f"[cm{i}][cb{i}]overlay=x=main_w*{x}:y=main_h*{y}[c{i + 1}]"]
    fc += [f"[c{len(cover or [])}]split=2[s1][s2]",
          f"[s1]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur={BLUR},"
          f"eq=brightness={DARKEN}[bg]",
          f"[s2]scale={FG_W}:{FG_H}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
          + (f",fade=in:st=0:d={FLASH_IN}:color=white" if FLASH_IN else "") + "[fg0]"]
    if punch is not None and 0.8 <= punch <= dur - 0.8:
        # плавный зум на главный момент: за ZOOM_RAMP с мягко подъезжаем (×PUNCH_ZOOM), держим, мягко отъезжаем.
        # Картинку перед zoompan увеличиваем в 2 раза — иначе при зуме дрожит (округление координат)
        a = max(0.0, punch - ZOOM_RAMP - 0.2)
        b = min(dur - ZOOM_RAMP, a + ZOOM_RAMP + PUNCH_LEN)
        ease = (f"(clip((it-{a:.2f})/{ZOOM_RAMP},0,1)-clip((it-{b:.2f})/{ZOOM_RAMP},0,1))")
        fc += [f"[fg0]scale=iw*2:ih*2:flags=bicubic,"
               f"zoompan=z='1+{PUNCH_ZOOM - 1:.3f}*{ease}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':"
               f"d=1:s={FG_W}x{FG_H}:fps={FPS},setsar=1[fg]"]
    else:
        fc.append("[fg0]null[fg]")
    fc.append("[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]")

    # заголовок: бело-жёлтый (ключевые слова жёлтые), обводка + тень, «выпрыгивает» в начале — файл .ass
    fdir = Path(_font_file(font)).parent
    fdir_s = fdir.relative_to(ROOT).as_posix() if fdir.is_relative_to(ROOT) else fdir.as_posix()
    draws = []
    lines, size = [], TITLE_SIZE
    tass = make_title_ass(title, font, TEMP / f"{out.stem}_title.ass", callouts)
    if tass:
        tpath, lines, size = tass
        draws.append(f"ass={tpath.relative_to(ROOT).as_posix()}:fontsdir={fdir_s}")
    line_h = int(size * 1.25)
    fg_top = (H - FG_H) // 2
    if credit:
        cf = TEMP / f"{out.stem}_credit.txt"
        cf.write_text(credit, encoding="utf-8")
        draws.append(f"drawtext=fontfile={font}:textfile={cf.relative_to(ROOT).as_posix()}:fontsize=30:"
                     f"fontcolor=white@0.85:borderw=3:bordercolor=black:x=(w-text_w)/2:y={fg_top - 46}")
    if subs:
        draws.append(f"ass={subs.relative_to(ROOT).as_posix()}:fontsdir={fdir_s}")
    fc.append("[base]" + (",".join(draws) if draws else "null") + "[tt]")
    if PROGRESS_BAR:   # белая полоска под видео «выезжает» слева: к концу ролика — во всю ширину
        fc += [f"color=c=white:s={W}x10:r={FPS}:d={dur:.3f},format=rgba,colorchannelmixer=aa=0.9[bar]",
               f"[tt][bar]overlay=x='-w+w*t/{dur:.3f}':y={fg_top + FG_H + 6}:eof_action=pass[tb]"]
    else:
        fc.append("[tt]null[tb]")
    fc.append("[tb]" + (f"fade=out:st={max(0.0, dur - FADE_OUT):.3f}:d={FADE_OUT}" if FADE_OUT else "null")
              + "[titled]")
    title_bottom = TITLE_Y + len(lines) * line_h

    afade = f",afade=out:st={max(0.0, dur - FADE_OUT):.3f}:d={FADE_OUT}" if FADE_OUT else ""
    fc.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo{afade}[a0]" if src.has_audio
              else f"anullsrc=r=48000:cl=stereo,atrim=0:{dur:.3f}[a0]")

    banner = find_banner()
    total = dur
    if banner:
        b = probe(banner)
        bh = int(BANNER_W * b.height / b.width) if b.width else 300
        if banner_position == "center":       # по центру экрана (решение пользователя 04.12.2026)
            y = str((H - bh) // 2)
        elif banner_position == "top":
            y = str(max(title_bottom + 10, fg_top - 16 - bh))
        else:
            y = str(min(BANNER_BOTTOM_Y, H - bh))
        scale = f"scale={BANNER_W}:-2" + (f",chromakey={BANNER_CHROMA}" if BANNER_CHROMA else "") + ",format=rgba"
        is_png = banner.suffix == ".png"
        if BANNER_MODE == "freeze":
            bd = BANNER_PNG_SECONDS if is_png else b.duration
            mid = round(dur / 2, 3)   # ровно середина самого ролика: ролик 22 с → баннер с 11-й секунды
            total = dur + bd
            inputs += (["-loop", "1", "-framerate", str(FPS), "-t", f"{bd:.3f}", "-i", str(banner)] if is_png
                       else ["-i", str(banner)])
            fc += ["[titled]split=2[v1][v2]",
                   # видео «выключено» на время баннера: стоп-кадр, затемнённый на 80 %, звука ролика нет
                   f"[v1]trim=0:{mid},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={bd:.3f},"
                   f"drawbox=x=0:y=0:w=iw:h=ih:color=black@0.8:t=fill:enable='gte(t,{mid})'[va]",
                   f"[v2]trim=start={mid},setpts=PTS-STARTPTS[vb]",
                   f"[1:v]fps={FPS},{scale},setpts=PTS-STARTPTS+{mid}/TB[bn]",
                   f"[va][bn]overlay=x=(W-w)/2:y={y}:enable='between(t,{mid},{mid + bd:.3f})':eof_action=pass[vab]",
                   "[vab][vb]concat=n=2:v=1:a=0,format=yuv420p[vout]",
                   "[a0]asplit=2[x1][x2]",
                   f"[x1]atrim=0:{mid},asetpts=PTS-STARTPTS[aa]",
                   f"[x2]atrim=start={mid},asetpts=PTS-STARTPTS[ab]",
                   (f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,apad,atrim=0:{bd:.3f},"
                    f"asetpts=PTS-STARTPTS[ba]") if (not is_png and b.has_audio)
                   else f"anullsrc=r=48000:cl=stereo,atrim=0:{bd:.3f}[ba]",
                   "[aa][ba][ab]concat=n=3:v=0:a=1[am]"]
        else:
            inputs += (["-loop", "1", "-framerate", str(FPS), "-i", str(banner)] if is_png
                       else ["-stream_loop", "-1", "-i", str(banner)])
            fc += [f"[1:v]fps={FPS},{scale}[bn]",
                   f"[titled][bn]overlay=x=(W-w)/2:y={y}:shortest=1,format=yuv420p[vout]", "[a0]anull[am]"]
    else:
        fc += ["[titled]format=yuv420p[vout]", "[a0]anull[am]"]
    fc.append(f"[am]loudnorm={LOUDNORM},aresample=48000[aout]")

    vk = max(1000, int(MAX_MB * 8 * 1024 / total - AUDIO_BR - 40))   # потолок битрейта под лимит Telegram
    run_ffmpeg([*inputs, "-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", PRESET, "-crf", str(crf), "-pix_fmt", "yuv420p",
                "-maxrate", f"{vk}k", "-bufsize", f"{vk * 2}k", "-r", str(FPS),
                "-c:a", "aac", "-b:a", f"{AUDIO_BR}k", "-t", f"{total:.3f}",
                "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "монтаж")
    mb = out.stat().st_size / 1024 / 1024
    if mb > 49 and crf < 35:
        log(f"   {mb:.1f} МБ — больше лимита Telegram, пережимаю")
        return render(source, start, dur, title, out, banner_position, subs, credit, punch, cover, callouts, crf + 5)
    log(f"   готово: {out.name} — {probe(out).duration:.1f} с, {mb:.1f} МБ"
        + (f", баннер {banner.name}" if banner else ", без баннера") + (", субтитры" if subs else ""))
    return out


# ───────────────────────────── 6. Telegram ─────────────────────────────

def tg(method: str, data: dict, video: Path | None = None, field: str = "video", mime: str = "video/mp4") -> dict:
    """Запрос к Telegram Bot API, 3 попытки; на 429 ждём столько, сколько просит Telegram."""
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"
    last = ""
    for attempt in range(3):
        try:
            if video:
                with open(video, "rb") as f:
                    r = requests.post(url, data=data, files={field: (video.name, f, mime)}, timeout=600)
            else:
                r = requests.post(url, data=data, timeout=60)
            j = r.json()
            if j.get("ok"):
                return j
            last = j.get("description", r.text[:200])
            wait = (j.get("parameters") or {}).get("retry_after")
            if r.status_code == 429 and wait:
                time.sleep(float(wait) + 1)
                continue
            if r.status_code < 500:
                break
        except (requests.RequestException, ValueError) as e:
            last = f"{type(e).__name__}: {e}"
        time.sleep(5 * (attempt + 1))
    if "can't send messages to the bot" in last:
        last += (" — в секрете TELEGRAM_ADMIN_ID стоит ID самого бота. Нужен ТВОЙ ID: напиши @userinfobot, "
                 "он пришлёт число «Id» — его и впиши в секрет (ID бота — это цифры в начале токена до двоеточия)")
    elif "chat not found" in last or "bot was blocked" in last:
        last += " — открой своего бота в Telegram и нажми Start (или разблокируй), потом запусти снова"
    raise RuntimeError(redact(f"Telegram {method}: {last}"))


def send_video(path: Path, caption: str, cid: str = "") -> int:
    """Ролик в Telegram; под ним кнопки «✅ Выложено» / «👎 Не зашло» (их ловит scripts/feedback.py). → id сообщения."""
    p = probe(path)
    data = {"chat_id": os.environ["TELEGRAM_ADMIN_ID"], "caption": caption[:1024], "supports_streaming": "true",
            "width": p.width or W, "height": p.height or H, "duration": int(round(p.duration))}
    if cid:
        data["reply_markup"] = json.dumps({"inline_keyboard": [[
            {"text": "✅ Выложено", "callback_data": f"posted:{cid}"},
            {"text": "👎 Не зашло", "callback_data": f"bad:{cid}"}]]})
    return int(tg("sendVideo", data, video=path)["result"]["message_id"])


def send_document(path: Path, caption: str, reply_to: int = 0) -> None:
    data = {"chat_id": os.environ["TELEGRAM_ADMIN_ID"], "caption": caption[:1024]}
    if reply_to:
        data["reply_to_message_id"] = reply_to
    tg("sendDocument", data, video=path, field="document", mime="application/x-subrip")


def clip_id(src_id: str, start: float) -> str:
    """Короткий id ролика для кнопок Telegram (callback_data — не длиннее 64 байт)."""
    return f"{re.sub(r'[^A-Za-z0-9_-]', '', src_id)[:24]}_{int(start)}"


def make_srt(segs: list[dict], st: float, en: float, out: Path) -> Path | None:
    """Субтитры .srt с таймкодами ГОТОВОГО ролика (после середины — сдвиг на длину баннера-стоп-кадра).
    Открываются в любом редакторе (CapCut, Блокнот), можно править текст и время."""
    words = [w for s in segs for w in s.get("words") or [] if w[1] > st and w[0] < en and w[2]]
    if not words:
        return None
    dur = en - st
    shift_at, shift = dur + 1, 0.0
    banner = find_banner()
    if banner and BANNER_MODE == "freeze":
        shift_at = round(dur / 2, 3)
        shift = BANNER_PNG_SECONDS if banner.suffix == ".png" else probe(banner).duration

    def t_out(t: float) -> float:
        t = max(0.0, t - st)
        return t + shift if t >= shift_at else t

    def srt_time(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    cues, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= 6 or (len(cur) >= 2 and re.search(r"[.!?…]$", w[2])) or cur[-1][1] - cur[0][0] > 3.0:
            cues.append(cur)
            cur = []
    if cur:
        cues.append(cur)
    lines = []
    for i, c in enumerate(cues, 1):
        raw_a, raw_b = c[0][0] - st, min(c[-1][1] + 0.2, en) - st
        if raw_a < shift_at < raw_b:          # фраза идёт через стоп-кадр с баннером — обрываем на его начале
            raw_b = shift_at
        if i < len(cues):                     # строка кончается не позже начала следующей
            raw_b = min(raw_b, cues[i][0][0] - st)
        a = raw_a + (shift if raw_a >= shift_at else 0.0)
        b = raw_b + (shift if raw_b > shift_at else 0.0)
        if b <= a:
            b = a + 0.5
        text = " ".join(x[2] for x in c).strip()
        lines.append(f"{i}\n{srt_time(a)} --> {srt_time(b)}\n{text}\n")
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def notify(text: str) -> None:
    try:
        tg("sendMessage", {"chat_id": os.environ["TELEGRAM_ADMIN_ID"], "text": text[:4000]})
    except Exception as e:
        log(f"не отправилось сообщение: {e}")


# ───────────────────────────── главный сценарий ─────────────────────────────

class SkipVideo(Exception):
    """Видео не подходит целиком — запоминаем его и больше не берём."""


def make_clips(src: dict, source: Path, ai: AI, need: int, lo: float, hi: float, banner_position: str,
               send: bool, done: int, failed: list[str]) -> tuple[int, list[list[float]]]:
    """Один исходник → до `need` клипов. Возвращает (сколько сделано, какие отрезки взяты)."""
    dur_all = probe(source).duration
    segs, lang, prob = transcribe(source, TEMP / f"{re.sub(r'[^A-Za-z0-9_-]', '_', src['id'])[:40]}.words.json")
    talk = sum(s["end"] - s["start"] for s in segs) / max(dur_all, 1.0)
    if lang and lang not in SPEECH_LANGS and prob > 0.7 and talk > 0.4:
        # всё видео — сплошная речь не на русском: любой кусок будет с английским голосом, не тратим время
        raise SkipVideo(f"видео целиком на языке «{lang}» (речь {talk:.0%} времени)")
    if ai.ready():
        cands = scout(ai, source, segs, dur_all, lo, hi, need)
    else:  # без ИИ — просто куски по границам фраз (только для проверки монтажа)
        log("   ИИ нет — беру куски подряд, без отбора по сути (только для проверки картинки)")
        step = max(int(hi) + 10, int(dur_all / (need + 1)))
        cands = [{"start": float(t), "end": t + (lo + hi) / 2, "what": "", "score": 0}
                 for t in range(30, max(31, int(dur_all - hi)), step)][:need]
    log(f"   кандидатов: {len(cands)}")

    chosen: list[dict] = []
    webcam_seen: list[int] = []
    src["webcam_hits"] = webcam_seen        # main() запишет в state: канал с вебкой больше не берём
    for i, c in enumerate(cands[:need * 3]):
        if len(chosen) >= need:
            break
        st, en = snap(segs, c["start"], c["end"])
        if st < INTRO_SKIP:   # заставка канала (у Marmok и др.) — начинаем с первой фразы после неё
            st = next((x["start"] for x in segs if x["start"] >= INTRO_SKIP), INTRO_SKIP)
        en = min(en, st + hi + 5, dur_all - OUTRO_SKIP)
        if en - st < lo * 0.7:
            log(f"   {tc(c['start'])}: после отрезания заставки/концовки остаётся {max(0.0, en - st):.0f} с — мало")
            continue
        if any(st < x["end"] and x["start"] < en for x in chosen):
            continue
        try:
            ratio, lang = speech_language(source, st, en)
        except Exception as e:
            log(f"   {tc(st)}: не удалось проверить язык — {e}")
            ratio, lang = 0.0, ""
        if lang and lang not in SPEECH_LANGS and ratio > MAX_FOREIGN_SPEECH:
            log(f"   {tc(st)}: речь на языке «{lang}» ({ratio:.0%} времени) — пропуск")
            continue
        if not ai.ready():
            chosen.append({"start": st, "end": en, "title": FALLBACK_TITLE, "description": "", "feeling": ""})
            continue
        try:
            v = verdict(ai, source, segs, st, en, f"v{i}")
        except Exception as e:
            log(f"   {tc(st)}: ошибка проверки — {e}")
            continue
        if not v:
            log(f"   {tc(st)}: ИИ не ответил — пропуск")
            continue
        panel = [x for x in (v.get("panel") or []) if isinstance(x, dict)]
        if len(panel) >= 3:   # фокус-группа: средняя оценка и сколько досмотрели бы
            score = sum(num(x.get("score")) for x in panel) / len(panel)
            finished = sum(truthy(x.get("finish")) for x in panel)
            need_finish = min(MIN_FINISH, len(panel) - 1)
        else:                 # ответ без панели (запасная модель) — по общей оценке
            score, finished, need_finish = num(v.get("score")), (4 if truthy(v.get("would_finish")) else 0), 1
        panel_txt = " ".join(f"{str(x.get('who', '?'))[:1].upper()} {num(x.get('score')):.0f}"
                             f"{'✓' if truthy(x.get('finish')) else '✗'}" for x in panel)
        cam, cjk = truthy(v.get("webcam")), truthy(v.get("foreign_text"))
        cover = cover_boxes(v.get("cover")) if COVER_OVERLAYS else []
        # вебка в кадре — кусок не берём (размытие выглядит как «скопированное»; COVER_OVERLAYS=False)
        cam_bad = truthy(v.get("webcam_full")) or (cam and not cover)
        if cam:
            webcam_seen.append(1)
        why = [w for w, bad in (("не понравилось", not truthy(v.get("liked"))),
                                (f"досмотрели бы {finished} из {len(panel) or 4}", finished < need_finish),
                                ("непонятно / англ. речь / стрим", not truthy(v.get("clear"))),
                                ("вебка", cam_bad), ("иероглифы", cjk),
                                (f"оценка ниже {MIN_SCORE:g}", score < MIN_SCORE)) if bad]
        ok = not why
        log(f"   {tc(st)}–{tc(en)} «{str(c.get('what', ''))[:60]}» → {score:.1f}/10 [{panel_txt}] "
            f"{'✅' if ok else '❌ ' + ', '.join(why)}{f' (размыть: {len(cover)})' if cover else ''} "
            f"«{str(v.get('feeling', ''))[:110]}»")
        if cam and len(webcam_seen) >= 2:   # у видео вебка почти везде — не тратим лимит Gemini, берём следующее
            log("   вебка уже во втором куске — это видео дальше не смотрю")
            break
        if not ok:
            continue
        st2 = st + max(0.0, min(num(v.get("trim_start")), 15))
        en2 = en - max(0.0, min(num(v.get("trim_end")), 15))
        if num(v.get("trim_start")) > 0:   # после обрезки начинаем с ближайшей фразы ВПЕРЁД (не назад в заставку)
            st2 = next((x["start"] - 0.2 for x in segs if x["start"] >= st2 - 0.2 and x["start"] < en2), st2)
        if num(v.get("trim_end")) > 0:
            en2 = max([x["end"] + 0.4 for x in segs if st2 < x["end"] <= en2 + 0.2] or [en2])
        if en2 - st2 >= lo * 0.7:
            pa = num(v.get("punch_at"), -1)
            punch = st + pa - st2 if pa >= 0 else None     # в секундах от начала уже обрезанного ролика
            shift = st2 - st   # надписи — в секундах от начала уже обрезанного ролика
            callouts = [(num(x.get("at"), -1) - shift, str(x.get("text") or "")[:24])
                        for x in (v.get("callouts") or []) if isinstance(x, dict)][:2]
            chosen.append({"start": st2, "end": en2, "punch": punch, "cover": cover, "score": round(score, 1),
                           "panel": panel, "callouts": [x for x in callouts if 0.5 <= x[0] <= en2 - st2 - 1.5 and x[1]],
                           "what": str(c.get("what", ""))[:120], "kind": str(c.get("kind", ""))[:30], "title": str(v.get("title") or FALLBACK_TITLE),
                           "description": str(v.get("description") or ""), "feeling": str(v.get("feeling") or "")})

    if PAUSED:   # пауза (меняют баннер): не монтируем, а кладём «рецепт» ролика в очередь — смонтируем после «старт»
        for c in chosen:
            words = [w for s in segs for w in s.get("words") or [] if w[1] > c["start"] and w[0] < c["end"] and w[2]]
            src.setdefault("queued", []).append({
                **c, "cid": clip_id(src["id"], c["start"]), "words": words, "queued_at": time.strftime("%Y-%m-%d %H:%M"),
                "src": {k: src.get(k) or "" for k in ("id", "url", "title", "channel")}})
        log(f"   ⏸ пауза: {len(chosen)} ролик(ов) — в очередь (смонтирую после «старт»)")
        return len(chosen), [[round(c["start"], 1), round(c["end"], 1)] for c in chosen]

    made, used = 0, []
    for c in chosen:
        n = done + made + 1
        try:
            meta = produce(c, src, source, segs, n, banner_position, send)
            src.setdefault("clips_meta", {})[meta.pop("cid")] = meta
            made += 1
            used.append([round(c["start"], 1), round(c["end"], 1)])
        except Exception as e:
            failed.append(f"клип {n}: {redact(str(e))[:300]}")
            log(f"   ОШИБКА клипа {n}: {e}\n{traceback.format_exc(limit=2)}")
    return made, used


def produce(c: dict, src: dict, source: Path, segs: list[dict], n: int, banner_position: str, send: bool) -> dict:
    """Монтаж одного ролика + отправка (ролик с кнопками, следом субтитры .srt). → сведения для реестра роликов.
    segs — фразы Whisper (или [{"words": [...]}] для ролика из очереди)."""
    channel = src.get("channel") or ""
    dur = c["end"] - c["start"]
    log(f"Клип {n}: {tc(c['start'])}–{tc(c['end'])} ({dur:.0f} с), «{c['title'].replace('*', '')}»")
    subs = make_subs(segs, c["start"], c["end"], font_path(), TEMP / f"clip{n}.ass") if SUBTITLES else None
    credit = f"автор: {channel}" if channel and CREDIT_ON_VIDEO else ""
    out = render(source, c["start"], dur, c["title"], OUTPUT / f"cs2_clip_{n:02d}.mp4", banner_position,
                 subs, credit, c.get("punch"), c.get("cover"), [tuple(x) for x in c.get("callouts") or []])
    desc = c.get("description") or ""
    if "#cs2" not in desc:
        desc = f"{desc}\n\n{HASHTAGS}".strip()
    author = f"\n\nавтор: {channel}" if channel and CREDIT_IN_CAPTION else ""
    caption = f"{c['title'].replace('*', '')}\n\n{desc}{author}"   # звёздочки — только для цвета на видео
    note = f"\n\n🔗 исходник: {src['url']}"   # только для тебя, в пост не копировать
    note += f"\n\n💬 ИИ как зритель: {c['feeling']}" if c.get("feeling") else ""
    panel = " · ".join(f"{str(x.get('who', ''))[:12]} {num(x.get('score')):.0f}" for x in c.get("panel") or [])
    if panel:
        note += f"\n👥 фокус-группа: {panel}"
    (OUTPUT / f"cs2_clip_{n:02d}.txt").write_text(caption + note + "\n", encoding="utf-8")
    cid = c.get("cid") or clip_id(src["id"], c["start"])
    srt = make_srt(segs, c["start"], c["end"], OUTPUT / f"cs2_clip_{n:02d}.srt")
    msg_id = 0
    if send:
        msg_id = send_video(out, caption + note, cid)   # «исходник», «ИИ», «фокус-группа» — только для тебя
        log("   отправлен в Telegram")
        if srt:
            try:
                send_document(srt, "Субтитры к ролику выше: таймкоды уже с учётом баннера. "
                                   "Можно поправить и загрузить в CapCut.", msg_id)
            except Exception as e:
                log(f"   субтитры не отправились: {e}")
    return {"cid": cid, "title": c["title"].replace("*", ""), "src": src["url"], "channel": channel,
            "start": round(c["start"], 1), "dur": round(dur, 1), "score": c.get("score"),
            "kind": c.get("kind", ""), "what": c.get("what", ""), "feeling": (c.get("feeling") or "")[:200],
            "msg_id": msg_id, "date": time.strftime("%Y-%m-%d %H:%M")}


def drain_queue(state: dict, count: int, banner_position: str, send: bool, failed: list[str]) -> int:
    """После паузы: монтирует и отправляет ролики из очереди (лучшие по оценке), каждое видео качает один раз."""
    queue = sorted(state.get("queue") or [], key=lambda q: num(q.get("score")), reverse=True)
    if not queue:
        return 0
    log(f"Очередь: {len(queue)} ролик(ов) — сначала монтирую из неё (с текущим баннером)")
    done, cache = 0, {}
    while queue and done < count and time.time() - T0 < TIME_BUDGET:
        item = queue.pop(0)
        src = dict(item.get("src") or {})
        try:
            if src.get("id") not in cache:
                cache.clear()
                cache[src.get("id")] = download(src["url"])[0]
            meta = produce(item, src, cache[src.get("id")], [{"words": item.get("words") or []}], done + 1,
                           banner_position, send)
            state.setdefault("clips", {})[meta.pop("cid")] = meta
            done += 1
        except Exception as e:
            failed.append(f"из очереди «{str(item.get('title', ''))[:40]}»: {redact(str(e))[:200]}")
            log(f"   ОШИБКА ролика из очереди: {e}")
        state["queue"] = queue
        save_state(state)
    return done


def run_now_count() -> int:
    """Служебный запуск (push файла .github/run-now): число роликов можно указать в нём строкой «count=2»."""
    f = ROOT / ".github" / "run-now"
    if os.getenv("GITHUB_EVENT_NAME") == "push" and f.exists():
        m = re.search(r"count=(\d+)", f.read_text(encoding="utf-8", errors="replace"))
        return int(m.group(1)) if m else 0
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="CS2-ролики с сутью из русских видео (Creative Commons) → Telegram")
    ap.add_argument("--url", default=os.getenv("VIDEO_URL", ""), help="ссылка; пусто — бот сам найдёт видео")
    ap.add_argument("--file", help="локальный файл вместо ссылки (для проверки)")
    ap.add_argument("--count", type=int, default=int(os.getenv("CLIPS_COUNT") or run_now_count() or 3))
    ap.add_argument("--duration", type=float, default=float(os.getenv("CLIP_DURATION") or 60),
                    help="максимальная длина клипа, с (30–90); минимальная — половина")
    ap.add_argument("--banner-position", choices=["center", "bottom", "top"],
                    default=os.getenv("BANNER_POSITION") or "center")
    ap.add_argument("--no-send", action="store_true", help="только смонтировать в output/, не слать в Telegram")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    load_dotenv(ROOT / ".env")
    hi = min(90.0, max(30.0, a.duration))
    lo = max(20.0, hi / 2)
    count = max(1, min(10, a.count))
    send = not a.no_send
    in_ci = bool(os.getenv("GITHUB_ACTIONS"))
    if send and not (os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_ADMIN_ID")):
        if in_ci:   # в GitHub без Telegram ролики никто не увидит — сразу понятная ошибка
            log("ОШИБКА: нет секрета TELEGRAM_BOT_TOKEN или TELEGRAM_ADMIN_ID (Settings → Secrets → Actions)")
            return 2
        log("Нет TELEGRAM_BOT_TOKEN / TELEGRAM_ADMIN_ID — клипы будут только в output/")
        send = False
    TEMP.mkdir(exist_ok=True)
    OUTPUT.mkdir(exist_ok=True)
    state = load_state()
    global TASTE   # правила «что заходит», выученные по статистике TikTok (scripts/feedback.py)
    TASTE = "\n".join(f"- {r}" for r in (state.get("taste") or {}).get("rules") or [])
    if TASTE:
        log(f"Учитываю выученные правила: {len((state.get('taste') or {}).get('rules') or [])}")
    global PAUSED   # пауза: ролики готовятся в очередь, но не монтируются и не отправляются (команды «пауза»/«старт»)
    PAUSED = bool(state.get("paused"))
    done, failed = 0, []
    if PAUSED:
        log(f"⏸ ПАУЗА: ролики только готовлю в очередь (сейчас в ней {len(state.get('queue') or [])})")
    elif state.get("queue") and not (a.file or a.url.strip()):
        done = drain_queue(state, count, a.banner_position, send, failed)
        if done >= count:
            log(f"Итог: готово {done} из {count} (из очереди, в ней осталось {len(state.get('queue') or [])})")
            return 0

    if a.file:
        sources = [{"id": Path(a.file).name, "url": str(Path(a.file).resolve()), "title": Path(a.file).name}]
    elif a.url.strip():
        u = a.url.strip()
        yt = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", u)
        sources = [{"id": yt.group(1) if yt else u, "url": u, "title": u}]
    else:
        log("Ищу на YouTube видео про CS2…")
        try:
            sources = search_videos(state)
        except Exception as e:
            log(f"ОШИБКА поиска: {e}")
            if send:
                notify(f"❌ Не получилось найти видео: {redact(str(e))[:500]}")
            return 1
        if not sources:
            if send:
                notify("🤷 Не нашёл новых подходящих видео про CS2. Дай ссылку вручную или попробуй позже.")
            log("Новых подходящих видео не нашлось")
            return 1
        for s in sources:
            log(f"   найдено: {s['title'][:70]} ({s['channel']}, {s['views']:,} просм.)")

    if not find_banner() and not PAUSED:
        msg ="баннера нет: положи assets/banner.mp4 или assets/banner.png в репозиторий — ролики пока без баннера"
        log(f"ВНИМАНИЕ: {msg}")
        if send:
            notify(f"⚠️ {msg}")

    ai = AI()
    if not ai.ready():
        if in_ci or send:   # без ИИ куски берутся подряд — такое слать не нужно
            msg = "нет секрета GEMINI_API_KEY (Settings → Secrets → Actions) — без ИИ ролики не отбираются"
            log(f"ОШИБКА: {msg}")
            if send:
                notify(f"❌ {msg}")
            return 2
        log("Нет GEMINI_API_KEY / OPENROUTER_API_KEY — отбора по сути не будет (только проверка монтажа)")

    for s in sources:
        if done >= count:
            break
        if time.time() - T0 > TIME_BUDGET:
            log("Время запуска на исходе — новые видео не начинаю")
            break
        log(f"Видео: {s['title'][:80]}")
        answers_before = ai.answers
        try:
            source, info = (Path(s["url"]), {}) if a.file else download(s["url"])
            s["channel"] = s.get("channel") or info.get("channel") or info.get("uploader") or ""
            log(f"   {probe(source).duration / 60:.1f} мин, автор: {s['channel'] or '—'}")
            made, used = make_clips(s, source, ai, min(count - done, MAX_PER_VIDEO), lo, hi, a.banner_position,
                                    send, done, failed)
            done += made
        except SkipVideo as e:
            log(f"   пропуск: {e}")
            if not a.file:
                state["videos"][s["id"]] = {"title": s["title"][:120], "skip": str(e)[:100],
                                            "date": time.strftime("%Y-%m-%d")}
                save_state(state)
            continue
        except Exception as e:      # сбой мог быть случайным — видео не запоминаем, возьмём в другой раз
            failed.append(f"{s['title'][:60]}: {redact(str(e))[:300]}")
            log(f"   ОШИБКА видео: {e}")
            if YT_BLOCK_HINT in str(e):   # YouTube не пускает — остальные видео тоже не скачаются
                break
            continue
        if ai.ready() and ai.answers == answers_before:   # ИИ ни разу не ответил — видео не «сжигаем»
            failed.append(f"{s['title'][:60]}: ИИ не ответил ({'; '.join(ai.errors[-2:])[:300]})")
            continue
        if s.get("clips_meta"):   # ролики — для кнопок «Выложено» и самообучения
            state.setdefault("clips", {}).update(s["clips_meta"])
        if s.get("queued"):       # пауза: рецепты роликов — в очередь (без повторов, лучшие QUEUE_MAX)
            have = {q.get("cid") for q in state.get("queue") or []}
            queue = (state.get("queue") or []) + [q for q in s["queued"] if q["cid"] not in have]
            state["queue"] = sorted(queue, key=lambda q: num(q.get("score")), reverse=True)[:QUEUE_MAX]
        if not a.file:
            state["videos"][s["id"]] = {"title": s["title"][:120], "clips": made, "parts": used,
                                        "date": time.strftime("%Y-%m-%d")}
            if s.get("webcam_hits") and s.get("channel"):   # у канала вебка — запоминаем, со временем не берём
                cams = state.setdefault("webcam_channels", {})
                cams[s["channel"]] = cams.get(s["channel"], 0) + 1
                log(f"   у канала «{s['channel']}» вебка (раз: {cams[s['channel']]})")
            save_state(state)

    if PAUSED:
        q = len(state.get("queue") or [])
        log(f"Итог (пауза): в очередь {done}, всего в очереди {q}")
        if send and done:
            notify(f"⏸ Пауза: подготовил {done} ролик(ов) в очередь, всего ждёт {q}. Смонтирую с новым баннером, "
                   "когда напишешь «старт».")
        return 0
    log(f"Итог: готово {done} из {count}" + (f", ошибок: {len(failed)}" if failed else ""))
    if send and (failed or done < count):
        notify(f"⚠️ Готово {done} из {count}." + ("\nНе получилось:\n" + "\n".join(failed) if failed else "")
               + ("\nОстальное ИИ-зрителю не зашло (оценка ниже 7, непонятно или скучно)." if done < count else ""))
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
