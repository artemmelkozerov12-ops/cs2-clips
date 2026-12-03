"""CS2-хайлайты: видео с геймплеем → вертикальные клипы 1080×1920 с хуком и баннером → Telegram.

Шаги:
1. download()      — качаем исходник в temp/source.mp4: YouTube/соцсети — yt-dlp, Google Drive — gdown,
                     прямая ссылка на .mp4 — requests.
2. find_peaks()    — вынимаем звук (ffmpeg → numpy), считаем RMS-громкость с шагом 0,5 с и ищем всплески:
                     выстрелы, взрывы, клатчи, крики в войсе. Нейросетей нет — быстро даже на CPU.
3. AI.judge()      — бесплатная Gemini СМОТРИТ ~40 с видео вокруг громкого места: есть ли суть (фраг, клатч,
                     эйс + развязка), оценка 1–10, точные границы клипа, хук капсом, описание, нет ли вебки.
                     Без Gemini — кадры в OpenRouter :free (только заголовок) или заголовок по умолчанию.
4. render()        — монтаж: размытый фон + геймплей 16:9 по центру + заголовок сверху + баннер на
                     стоп-кадре посередине ролика + loudnorm + libx264, файл гарантированно < 50 МБ.
5. send_video()    — отправка в личку Telegram (sendVideo на TELEGRAM_ADMIN_ID).
Ошибка одного клипа (монтаж или отправка) не роняет скрипт — он сообщает о ней и идёт дальше.

Запуск локально:
    python scripts/process_cs2.py --url <ссылка> [--count 5] [--duration 15] [--banner-position bottom]
    python scripts/process_cs2.py --file match.mp4 --no-send       (только смонтировать в output/)
В GitHub Actions всё то же самое приходит через переменные окружения (см. .github/workflows/cs2_pipeline.yml).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import requests
from scipy.ndimage import median_filter, uniform_filter1d

ROOT = Path(__file__).resolve().parent.parent     # корень репозитория
TEMP = ROOT / "temp"                              # исходник и служебные файлы (не в git)
OUTPUT = ROOT / "output"                          # готовые клипы (не в git; в Actions — артефакт на 3 дня)
ASSETS = ROOT / "assets"

# ───────── настройки (основные приходят из кнопки запуска, остальные — здесь) ─────────
W, H, FPS = 1080, 1920, 60          # вертикаль 9:16; 60 к/с — стрельба в CS2 плавная
FG_W, FG_H = 1080, 608              # геймплей 16:9 по ширине экрана: видно всё — прицел, киллфид, радар
BLUR = "20:5"                       # boxblur фона
DARKEN = -0.15                      # затемнение фона (eq brightness)
PRE_PEAK = 3.5                      # хук: клип начинается за 3,5 с до пика — зритель сразу в экшене
MIN_GAP = 20                        # между клипами минимум 20 с (клипы не пересекаются)
SKIP_EDGES = 10                     # первые/последние 10 с видео не берём (заставка, титры)
TITLE_Y, TITLE_SIZE, TITLE_MIN_SIZE = 260, 76, 48   # заголовок: верхняя безопасная зона
TITLE_MAX_W, TITLE_MAX_LINES, TITLE_GAP = 960, 3, 18
BANNER_W, BANNER_BOTTOM_Y = 900, 1420               # баннер: ширина и место внизу (над кнопками TikTok/Shorts)
BANNER_MODE = "freeze"              # freeze — стоп-кадр посередине ролика, на нём баннер (mp4 — со своим звуком);
                                    # overlay — баннер поверх всего клипа, mp4 зацикливается (-stream_loop -1)
BANNER_PNG_SECONDS = 3.0            # сколько длится стоп-кадр с картинкой banner.png
BANNER_CHROMA = ""                  # убрать зелёный фон у banner.mp4: "0x00FF00:0.30:0.10"; пусто — не убирать
LOUDNORM = "I=-14:TP=-1.5:LRA=11"
CRF, PRESET, AUDIO_BR = 23, "fast", 128   # libx264 / aac 128k
MAX_MB = 45                         # потолок битрейта считаем под 45 МБ (лимит Telegram Bot API — 50 МБ)
HASHTAGS = "#cs2 #кс2 #cs2clips #counterstrike2 #cs2highlights"
FALLBACK_TITLE = "СМОТРИ ДО КОНЦА"  # если ИИ недоступен
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"


# ───────────────────────────── общее ─────────────────────────────

def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), redact(str(msg)), flush=True)


def redact(text: str) -> str:
    """Вырезает секреты из текста (адрес Telegram с токеном может попасть в текст ошибки)."""
    for name in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "GEMINI_API_KEY_2", "OPENROUTER_API_KEY"):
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
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID", "GEMINI_API_KEY", "GEMINI_API_KEY_2", "OPENROUTER_API_KEY"):
        if os.getenv(k):
            os.environ[k] = os.environ[k].strip()


def ffmpeg_exe() -> str:
    """Системный ffmpeg (в Actions ставится через apt); локально на Windows — из пакета imageio-ffmpeg, если есть."""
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
        err = p.stderr.decode("utf-8", "replace").strip()[-1200:]
        raise RuntimeError(f"ffmpeg ({what}) упал: {err}")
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


# ───────────────────────────── 0. автопоиск видео ─────────────────────────────
# Когда ссылку не дали, бот сам ищет на YouTube хайлайты про-игроков и Faceit. Стримеры не нужны:
# видео с «stream / voice / handcam / reaction…» в названии отбрасываем сразу, а в каждом клипе дальше
# проверяем кадры (Gemini): нет вебки, рук, чата стрима. Голос кастеров турнира разрешён (решение пользователя),
# детектор речи только пишет долю речи в журнал; включить строгий режим «совсем без голоса» — ALLOW_VOICE = False.

SEARCH_QUERIES = [
    "cs2 pro highlights", "cs2 pov demo highlights", "faceit cs2 highlights", "cs2 major best moments",
    "s1mple cs2 highlights", "donk cs2 highlights", "zywoo cs2 highlights", "m0nesy cs2 highlights",
    "niko cs2 highlights", "ropz cs2 highlights", "cs2 ace pro", "cs2 clutch pro", "cs2 awp highlights pro",
    "cs2 insane moments pro", "faceit level 10 cs2 pov",
    "hltv cs2 highlights", "iem cs2 highlights", "blast premier cs2 highlights", "pgl major cs2 highlights",
    "cs2 major playoffs highlights", "esl pro league cs2 highlights", "cs2 best plays tournament",
]
BAD_WORDS = ["stream", "стрим", "voice", "голос", "handcam", "facecam", "webcam", "вебк", "reaction", "реакц",
             "react", "twitch", "kick", "podcast", "interview", "интервью", "irl", "vlog", "tutorial", "guide",
             "гайд", "обучен", "how to", "subs", "comms", "войс", "review", "обзор", "news", "новост", "live"]
VIDEO_MIN, VIDEO_MAX = 120, 50 * 60     # 2–50 минут: короче — мало моментов, длиннее — долго качать
ALLOW_VOICE = True                      # голос в клипе можно (кастеры турнира). False — строго без голоса:
MAX_SPEECH = 0.15                       # тогда клип, где речь дольше 15 % времени, не берётся
STATE = ROOT / "state.json"             # какие видео и моменты уже использованы (коммитится из Actions)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"videos": {}}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def ytdlp_cookies() -> dict:
    """YouTube иногда не пускает серверы GitHub («подтвердите, что вы не бот»). Тогда можно добавить секрет
    YT_COOKIES — содержимое cookies.txt из браузера (расширение «Get cookies.txt LOCALLY»). Необязательно."""
    c = os.getenv("YT_COOKIES", "").strip()
    if not c:
        return {}
    f = TEMP / "cookies.txt"
    TEMP.mkdir(exist_ok=True)
    f.write_text(c + "\n", encoding="utf-8")
    return {"cookiefile": str(f)}


def search_videos(state: dict, limit: int = 3) -> list[dict]:
    """Ищет на YouTube подходящие видео, которых ещё не было. Чем больше просмотров — тем выше в списке,
    но запросы перемешиваются, чтобы каждый запуск приносил разное."""
    import random
    import yt_dlp
    queries = random.sample(SEARCH_QUERIES, k=min(5, len(SEARCH_QUERIES)))
    found: dict[str, dict] = {}
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, **ytdlp_cookies()}) as y:
        for q in queries:
            try:
                res = y.extract_info(f"ytsearch15:{q}", download=False)
            except Exception as e:
                log(f"   поиск «{q}» не удался: {type(e).__name__}")
                continue
            for e in res.get("entries") or []:
                vid, title = e.get("id"), (e.get("title") or "")
                dur = int(e.get("duration") or 0)
                low = f"{title} {e.get('channel') or ''}".lower()
                if not vid or vid in state["videos"] or vid in found:
                    continue
                if not VIDEO_MIN <= dur <= VIDEO_MAX or any(w in low for w in BAD_WORDS):
                    continue
                found[vid] = {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "title": title,
                              "channel": e.get("channel") or "", "views": int(e.get("view_count") or 0)}
    best = sorted(found.values(), key=lambda v: v["views"], reverse=True)[:limit * 3]
    random.shuffle(best)
    return best[:limit]


def speech_ratio(source: Path, start: float, dur: float) -> float:
    """Доля времени клипа, где звучит речь (детектор Silero VAD из faster-whisper, работает на CPU за секунды).
    Выстрелы и шаги речью не считаются; комментатор, стример или войс — считаются."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    p = run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
                    "-f", "s16le", "-"], "звук клипа")
    audio = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    if len(audio) == 0:
        return 0.0
    opts = VadOptions(threshold=0.6, min_speech_duration_ms=300, min_silence_duration_ms=300)
    speech = sum(s["end"] - s["start"] for s in get_speech_timestamps(audio, vad_options=opts))
    return speech / len(audio)


# ───────────────────────────── 1. скачивание ─────────────────────────────

def download(url: str) -> Path:
    """Качает исходник в temp/source.mp4 и возвращает путь."""
    TEMP.mkdir(exist_ok=True)
    out = TEMP / "source.mp4"
    out.unlink(missing_ok=True)
    if "drive.google.com" in url or "docs.google.com" in url:
        import gdown
        log("Google Drive → gdown")
        if not gdown.download(url, str(out), quiet=True, fuzzy=True):
            raise RuntimeError("gdown не скачал файл — проверь, что доступ «всем, у кого есть ссылка»")
    elif re.search(r"\.(mp4|mov|mkv|webm)(\?|$)", url, re.I):
        log("Прямая ссылка → requests")
        with requests.get(url, stream=True, timeout=60, headers={"User-Agent": UA}) as r:
            r.raise_for_status()
            with open(out, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    f.write(chunk)
    else:
        import yt_dlp
        log("YouTube / Twitch / Kick / соцсети → yt-dlp")
        opts = {"format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
                "outtmpl": str(TEMP / "source.%(ext)s"), "merge_output_format": "mp4",
                "noplaylist": True, "quiet": True, "no_warnings": True, "noprogress": True, "ffmpeg_location": ffmpeg_exe(),
                **ytdlp_cookies()}
        with yt_dlp.YoutubeDL(opts) as y:
            y.download([url])
        got = next((p for p in TEMP.glob("source.*") if p.suffix != ".part"), None)
        if not got:
            raise RuntimeError("yt-dlp ничего не скачал")
        if got != out:
            got.replace(out)
    if not out.exists() or out.stat().st_size < 100_000:
        raise RuntimeError("скачанный файл пустой или слишком маленький — это точно ссылка на видео?")
    return out


# ───────────────────────────── 2. поиск хайлайтов ─────────────────────────────

def find_peaks(source: Path, count: int, clip_len: float) -> list[tuple[float, float]]:
    """Звук → моно 8 кГц → RMS каждые 0,5 с (в дБ) → «всплеск» = громкость минус обычный фон вокруг (медиана
    за 60 с). Так в перестрелке выделяются самые жаркие секунды, а не весь раунд подряд.
    Возвращает [(секунда пика, сила всплеска в дБ)] — по порядку в видео."""
    sr, step = 8000, 0.5
    p = run_ffmpeg(["-i", str(source), "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"], "звук")
    audio = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    win = int(sr * step)
    n = len(audio) // win
    if n < 10:
        raise RuntimeError("в видео нет звука или оно слишком короткое")
    rms = np.sqrt(np.mean(audio[:n * win].reshape(n, win) ** 2, axis=1))
    db = 20 * np.log10(rms + 1e-6)
    smooth = uniform_filter1d(db, size=3)                   # сглаживаем за 1,5 с
    background = median_filter(db, size=int(60 / step))     # обычная громкость вокруг
    score = smooth - background + 0.25 * (smooth - np.median(db))   # всплеск + немного абсолютной громкости

    duration = n * step
    lo = SKIP_EDGES + PRE_PEAK
    hi = duration - SKIP_EDGES - (clip_len - PRE_PEAK)
    picked: list[tuple[float, float]] = []
    for i in np.argsort(score)[::-1]:                       # от самого сильного всплеска
        t = float(i * step)
        if not lo <= t <= hi:
            continue
        # клипы [t-3.5; t-3.5+длина] не пересекаются и стоят не ближе 20 с друг к другу
        if all(abs(t - q) >= clip_len + MIN_GAP for q, _ in picked):
            picked.append((t, round(float(score[i]), 1)))
        if len(picked) >= count:
            break
    return sorted(picked)


# ───────────────────────────── 3. ИИ (бесплатно): заголовок, описание, проверка вебки ─────────────────────────────
# Как в боте Колотая: бесплатная Gemini (Google AI Studio), модели перебираются по списку — перегружена одна,
# отвечает следующая. Запасной вариант — бесплатные модели OpenRouter (ID с «:free», понимают картинки):
# их список меняется, поэтому бот каждый раз сам берёт актуальный из каталога OpenRouter.

GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.7-flash", "gemini-flash-lite-latest",
                 "gemini-3.5-flash-lite"]

SYSTEM = """Ты — монтажёр вирусных CS2-клипов для TikTok, YouTube Shorts и Reels. Тебе показывают 3 кадра
из 10–22-секундного хайлайта (начало, пик, конец) и громкость пика. Придумай:
- title: хук-заголовок на русском, 3–5 слов, ЗАГЛАВНЫМИ буквами, живой геймерский сленг CS2.
  Примеры: «КАК ОН ЭТО ВЫТАЩИЛ?!», «1 В 5 НА ПОСЛЕДНЕЙ СЕКУНДЕ», «КОГДА ТИММЕЙТ ЗАТУПИЛ».
  Без эмодзи и кавычек. Не выдумывай того, чего не видно на кадрах (если не уверен — общий интригующий хук).
- description: 1–2 коротких живых предложения для поста + в конце хэштеги:
  #cs2 #кс2 #cs2clips #counterstrike2 #cs2highlights и 1–3 по ситуации (#clutch #ace #awp и т.п.).
- clean_gameplay: true ТОЛЬКО если на всех кадрах сам игровой экран CS2 (матч, POV, демка, хайлайт турнира)
  БЕЗ вебки/лица/рук игрока, не снятый камерой монитор с клавиатурой, без оверлеев стрима (чат, донаты,
  алерты), не меню и не видео-реакция.
  Иначе false.
- reason: коротко, почему clean_gameplay такой."""

SCHEMA = {"type": "object", "required": ["title", "description", "clean_gameplay", "reason"],
          "properties": {"title": {"type": "string"}, "description": {"type": "string"},
                         "clean_gameplay": {"type": "boolean"}, "reason": {"type": "string"}}}


# Gemini смотрит КУСОК ВИДЕО со звуком (~40 с вокруг громкого места) и решает, есть ли в нём суть.
JUDGE = """Ты — монтажёр вирусных CS2-клипов для TikTok и Reels. Тебе показали кусок видео (со звуком) вокруг
громкого момента. Громко — ещё не значит интересно. Найди в нём ОДИН законченный хайлайт с сутью:
фраг/мультикилл/эйс, клатч, безумный флик или прострел, ваншот с AWP, нож, смешной фейл — с понятной развязкой
(игрок убит, раунд выигран/проигран, реакция кастеров или киллфид это подтверждает).
- what: одно предложение — что конкретно происходит (кто, кого, чем, чем закончилось). Нет сути — так и напиши.
- has_payoff: true, только если в куске есть экшен И его развязка. Беготня, закупка, пауза, повтор без
  экшена, заставка, меню, таблица счёта — false.
- score: 1–10 строго. 9–10 — эйс, клатч 1vX, невероятный выстрел; 7–8 — хороший мультикилл или красивый фраг;
  ≤6 — обычная перестрелка или ничего.
- start, end: секунды ОТ НАЧАЛА ЭТОГО КУСКА. Клип {min_len:.0f}–{max_len:.0f} с (лучше около {target:.0f} с).
  start — максимум за 2–3 с до начала экшена (зритель сразу в деле, без беготни), end — через 1–2 с после
  развязки (последний фраг / победа раунда). Не обрывай на середине действия.
- clean_gameplay: true, только если это игровой экран CS2 (матч, POV, демка, трансляция турнира) БЕЗ вебки,
  лица, рук игрока, снятого камерой монитора, чата и алертов стрима. Голос кастеров, маленькое окошко камеры
  про-игрока, кадры зала и повтор в ТРАНСЛЯЦИИ ТУРНИРА — нормально (это не стример).
  Если в куске много кадров зала/игроков без игры — start/end ставь на сам геймплей.
- reason: коротко, почему такие оценки.
- title: хук на русском, 3–5 слов, ЗАГЛАВНЫМИ, живой сленг CS2, ПРО ТО, ЧТО ПРОИЗОШЛО
  («1 В 4 С ДИГЛА», «ЭЙС ЗА 5 СЕКУНД», «AWP ЧЕРЕЗ ДЫМ»). Без эмодзи и кавычек.
- description: 1–2 живых предложения для поста + хэштеги #cs2 #кс2 #cs2clips #counterstrike2 #cs2highlights
  и 1–3 по ситуации (#clutch #ace #awp…)."""

JUDGE_SCHEMA = {"type": "object",
                "required": ["what", "has_payoff", "score", "start", "end", "clean_gameplay", "reason",
                             "title", "description"],
                "properties": {"what": {"type": "string"}, "has_payoff": {"type": "boolean"},
                               "score": {"type": "integer"}, "start": {"type": "number"}, "end": {"type": "number"},
                               "clean_gameplay": {"type": "boolean"}, "reason": {"type": "string"},
                               "title": {"type": "string"}, "description": {"type": "string"}}}
WINDOW_BEFORE, WINDOW_AFTER = 22, 18    # какой кусок вокруг громкого места показываем Gemini
MIN_SCORE = 7                           # клипы с оценкой ниже — не делаем


def proxy(source: Path, start: float, dur: float, out: Path) -> Path:
    """Лёгкая копия куска для Gemini: 360p, 10 к/с, звук моно — ~1–2 МБ на 40 с."""
    run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source), "-vf", "scale=-2:360,fps=10",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-c:a", "aac", "-b:a", "48k", "-ac", "1",
                str(out)], "превью для Gemini")
    return out


def frames(source: Path, times: list[float], tag: str) -> list[Path]:
    """Кадры 640 px шириной в JPEG — ИИ смотрит на них, чтобы заголовок был про то, что на экране."""
    out = []
    for k, t in enumerate(times):
        f = TEMP / f"{tag}_f{k}.jpg"
        run_ffmpeg(["-ss", f"{t:.2f}", "-i", str(source), "-frames:v", "1", "-vf", "scale=640:-2",
                    "-q:v", "4", str(f)], "кадр")
        out.append(f)
    return out


class AI:
    """Gemini (1–2 бесплатных ключа) → запасной OpenRouter :free. Уставшая модель (лимит, ошибка) в этом
    запуске больше не дёргается. Ответ — JSON по SCHEMA; None — если не ответил никто."""

    def __init__(self):
        self.gemini = []
        keys = [k for k in (os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_2")) if k]
        if keys:
            from google import genai
            from google.genai import types
            self.types = types
            self.gemini = [genai.Client(api_key=k, http_options=types.HttpOptions(timeout=90_000)) for k in keys]
        self.or_key = os.getenv("OPENROUTER_API_KEY", "")
        self.or_models: list[str] | None = None
        self.dead: set[str] = set()

    def ready(self) -> bool:
        return bool(self.gemini or self.or_key)

    def ask(self, images: list[Path], power: float) -> dict | None:
        prompt = f"Всплеск громкости на пике: +{power} дБ. Придумай заголовок и описание, оцени кадры."
        return self._gemini(images, prompt) or self._openrouter(images, prompt)

    def _gemini(self, images: list[Path], prompt: str) -> dict | None:
        if not self.gemini:
            return None
        t = self.types
        parts = [t.Part.from_bytes(data=p.read_bytes(), mime_type="image/jpeg") for p in images] + [prompt]
        conf = t.GenerateContentConfig(system_instruction=SYSTEM, temperature=0.6,
                                       response_mime_type="application/json", response_schema=SCHEMA)
        for m in GEMINI_MODELS:                       # сначала лучшая модель на всех ключах, потом следующая
            for ci, client in enumerate(self.gemini):
                key = f"g{ci}:{m}"
                if key in self.dead:
                    continue
                try:
                    r = client.models.generate_content(model=m, contents=parts, config=conf)
                    d = json.loads(r.text or "")
                    d["model"] = m
                    return d
                except Exception as e:            # лимит, перегрузка, нет модели, кривой JSON
                    self._fail(key, m, ci, e)
        return None

    def _fail(self, key: str, m: str, ci: int, e: Exception) -> None:
        """Лимит/нет модели (4xx) — модель отдыхает до конца запуска; перегрузка (5xx) — пропускаем только этот раз."""
        code = getattr(e, "code", 0) or 0
        if not (isinstance(code, int) and code >= 500):
            self.dead.add(key)
        log(f"   Gemini {m} (ключ {ci + 1}): {type(e).__name__} {code or ''} — дальше")

    def judge(self, clip: Path, min_len: float, max_len: float, target: float) -> dict | None:
        """Gemini смотрит кусок видео со звуком → суть, оценка, точные start/end. Только Gemini (OpenRouter :free
        видео не принимает). None — если Gemini недоступна."""
        if not self.gemini:
            return None
        t = self.types
        conf = t.GenerateContentConfig(
            system_instruction=JUDGE.format(min_len=min_len, max_len=max_len, target=target), temperature=0.3,
            response_mime_type="application/json", response_schema=JUDGE_SCHEMA)
        parts = [t.Part.from_bytes(data=clip.read_bytes(), mime_type="video/mp4"), "Разбери этот кусок."]
        for m in GEMINI_MODELS:
            for ci, client in enumerate(self.gemini):
                key = f"g{ci}:{m}"
                if key in self.dead:
                    continue
                try:
                    r = client.models.generate_content(model=m, contents=parts, config=conf)
                    d = json.loads(r.text or "")
                    d["model"] = m
                    return d
                except Exception as e:
                    self._fail(key, m, ci, e)
        return None

    def _openrouter(self, images: list[Path], prompt: str) -> dict | None:
        if not self.or_key:
            return None
        if self.or_models is None:                    # актуальные бесплатные модели с картинками
            try:
                data = requests.get("https://openrouter.ai/api/v1/models", timeout=30).json()["data"]
                self.or_models = [m["id"] for m in data if m["id"].endswith(":free")
                                  and "image" in ((m.get("architecture") or {}).get("input_modalities") or [])]
                log(f"   OpenRouter: бесплатных моделей с картинками — {len(self.or_models)}")
            except (requests.RequestException, ValueError, KeyError):
                self.or_models = []
        content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,"
                                                      + base64.standard_b64encode(p.read_bytes()).decode()}}
                   for p in images]
        content.append({"type": "text", "text": prompt + "\nОтветь ТОЛЬКО JSON-объектом с полями "
                        "title, description, clean_gameplay (true/false), reason."})
        for m in self.or_models:
            if m in self.dead:
                continue
            try:
                r = requests.post("https://openrouter.ai/api/v1/chat/completions", timeout=120,
                                  headers={"Authorization": f"Bearer {self.or_key}"},
                                  json={"model": m, "messages": [{"role": "system", "content": SYSTEM},
                                                                 {"role": "user", "content": content}]})
                text = r.json()["choices"][0]["message"]["content"] or ""
                d = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
                if not isinstance(d.get("title"), str):
                    raise ValueError("нет title")
                d["model"] = m
                return d
            except Exception as e:
                self.dead.add(m)
                log(f"   OpenRouter {m}: {type(e).__name__} — дальше")
        return None


# ───────────────────────────── 4. монтаж ─────────────────────────────

ALLOWED = re.compile(r"[^0-9A-Za-zА-Яа-яЁё .,!?:;\"'«»()\-–—%+#&/]")


def font_path() -> str:
    """Шрифт заголовка: assets/font.ttf (Montserrat Bold качается в workflow); запасной — DejaVu Sans Bold."""
    if (ASSETS / "font.ttf").exists():
        return "assets/font.ttf"
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"):
        if Path(f).exists():
            return f
    raise RuntimeError("нет шрифта с кириллицей: положи assets/font.ttf")


def wrap_title(text: str, font: str) -> tuple[list[str], int]:
    """Перенос по словам: каждая строка уже TITLE_MAX_W px (меряем настоящим шрифтом через Pillow).
    Не влезает в 3 строки — уменьшаем шрифт; совсем не влезает — обрезаем с «…»."""
    from PIL import ImageFont
    text = re.sub(r"\s+", " ", ALLOWED.sub("", text)).strip().upper()
    if not text:
        return [], TITLE_SIZE
    size = TITLE_SIZE
    while True:
        f = ImageFont.truetype(str(ROOT / font) if not font.startswith("/") else font, size)
        lines: list[str] = []
        for word in text.split(" "):
            if lines and f.getlength(f"{lines[-1]} {word}") <= TITLE_MAX_W:
                lines[-1] += f" {word}"
            else:
                while f.getlength(word) > TITLE_MAX_W and len(word) > 1:
                    word = word[:-1]
                lines.append(word)
        if len(lines) <= TITLE_MAX_LINES or size <= TITLE_MIN_SIZE:
            break
        size -= 4
    if len(lines) > TITLE_MAX_LINES:
        lines = lines[:TITLE_MAX_LINES]
        while lines[-1] and f.getlength(lines[-1] + "…") > TITLE_MAX_W:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines, size


def find_banner() -> Path | None:
    for name in ("banner.mp4", "banner.png"):
        if (ASSETS / name).exists():
            return ASSETS / name
    return None


def render(source: Path, start: float, dur: float, title: str, out: Path, banner_position: str,
           crf: int = CRF) -> Path:
    """Монтаж одного клипа одной командой ffmpeg. Схема filter_complex:
    кусок → [фон: растянуть на 1080×1920 + кроп + boxblur + затемнение] + [геймплей 1080×608 по центру]
    → заголовок (drawtext по строкам) → баннер (стоп-кадр посередине или поверх всего) → loudnorm → x264/aac."""
    src = probe(source)
    font = font_path()
    inputs = ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source)]
    fc = [f"[0:v]fps={FPS},split=2[s1][s2]",
          f"[s1]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur={BLUR},"
          f"eq=brightness={DARKEN}[bg]",
          f"[s2]scale={FG_W}:{FG_H}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1[fg]",
          "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]"]

    # заголовок: каждая строка — свой drawtext по центру; текст из файла — не надо экранировать «?!:»
    lines, size = wrap_title(title, font)
    line_h = size + TITLE_GAP + 24
    draws = []
    for i, line in enumerate(lines):
        tf = TEMP / f"{out.stem}_t{i}.txt"
        tf.write_text(line, encoding="utf-8")
        draws.append(f"drawtext=fontfile={font}:textfile={tf.relative_to(ROOT).as_posix()}:fontsize={size}:"
                     f"fontcolor=white:borderw=6:bordercolor=black:box=1:boxcolor=black@0.45:boxborderw=12:"
                     f"x=(w-text_w)/2:y={TITLE_Y + i * line_h}")
    fc.append("[base]" + (",".join(draws) if draws else "null") + "[titled]")
    title_bottom = TITLE_Y + len(lines) * line_h

    fc.append("[0:a]aformat=sample_rates=48000:channel_layouts=stereo[a0]" if src.has_audio
              else f"anullsrc=r=48000:cl=stereo,atrim=0:{dur:.3f}[a0]")

    banner = find_banner()
    total = dur
    if banner:
        b = probe(banner)
        bh = int(BANNER_W * b.height / b.width) if b.width else 300
        fg_top = (H - FG_H) // 2
        if banner_position == "top":    # над геймплеем, но не на заголовке
            y = str(max(title_bottom + 10, fg_top - 16 - bh))
        else:                           # bottom: y=1420, высокий баннер прижимаем к низу экрана
            y = str(min(BANNER_BOTTOM_Y, H - bh))
        scale = f"scale={BANNER_W}:-2" + (f",chromakey={BANNER_CHROMA}" if BANNER_CHROMA else "") + ",format=rgba"
        is_png = banner.suffix == ".png"
        if BANNER_MODE == "freeze":
            bd = BANNER_PNG_SECONDS if is_png else b.duration
            mid = round(min((dur + bd) / 2, dur - 1.0), 3)   # середина ИТОГОВОГО ролика (клип + баннер)
            total = dur + bd
            inputs += (["-loop", "1", "-framerate", str(FPS), "-t", f"{bd:.3f}", "-i", str(banner)] if is_png
                       else ["-i", str(banner)])
            fc += ["[titled]split=2[v1][v2]",
                   f"[v1]trim=0:{mid},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={bd:.3f}[va]",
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
        else:  # overlay: баннер весь клип, mp4 крутится по кругу на длину клипа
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
    if mb > 49 and crf < 35:                         # подстраховка: всё равно больше 50 МБ — жмём сильнее
        log(f"   {mb:.1f} МБ — больше лимита Telegram, пережимаю")
        return render(source, start, dur, title, out, banner_position, crf + 5)
    log(f"   готово: {out.name} — {probe(out).duration:.1f} с, {mb:.1f} МБ"
        + (f", баннер {banner.name}" if banner else ", без баннера"))
    return out


# ───────────────────────────── 5. Telegram ─────────────────────────────

def tg(method: str, data: dict, video: Path | None = None) -> dict:
    """Запрос к Telegram Bot API, 3 попытки; на 429 ждём столько, сколько просит Telegram."""
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"
    last = ""
    for attempt in range(3):
        try:
            if video:
                with open(video, "rb") as f:
                    r = requests.post(url, data=data, files={"video": (video.name, f, "video/mp4")}, timeout=600)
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
    raise RuntimeError(redact(f"Telegram {method}: {last}"))


def send_video(path: Path, caption: str) -> None:
    p = probe(path)
    tg("sendVideo", {"chat_id": os.environ["TELEGRAM_ADMIN_ID"], "caption": caption[:1024],
                     "supports_streaming": "true", "width": p.width or W, "height": p.height or H,
                     "duration": int(round(p.duration))}, video=path)


def notify(text: str) -> None:
    """Служебное сообщение в личку; если и оно не ушло — только в журнал."""
    try:
        tg("sendMessage", {"chat_id": os.environ["TELEGRAM_ADMIN_ID"], "text": text[:4000]})
    except Exception as e:
        log(f"не отправилось сообщение: {e}")


# ───────────────────────────── главный сценарий ─────────────────────────────

def ask_ai_logged(ai: "AI", imgs: list[Path], power: float) -> dict | None:
    d = ai.ask(imgs, power)
    if d:
        log(f"   ИИ ({d.get('model')}): чистый геймплей={d.get('clean_gameplay')} — {d.get('reason', '')[:80]}")
    else:
        log("   ИИ не ответил — заголовок по умолчанию")
    return d


def make_clips(source: Path, src_url: str, need: int, clip_len: float, ai: "AI", banner_position: str,
               send: bool, done: int, failed: list[str]) -> tuple[int, list[float]]:
    """Нарезает из одного исходника до `need` клипов. Возвращает (сколько сделано, какие пики).
    С Gemini: она смотрит ~40 с вокруг каждого громкого места и выбирает законченный хайлайт с сутью
    (оценка ≥ MIN_SCORE, есть развязка, чистый геймплей) и точные границы; в работу идут лучшие по оценке.
    Без Gemini: громкое место −3,5 с … +остаток, заголовок по кадрам (OpenRouter) или по умолчанию."""
    dur_all = probe(source).duration
    peaks = find_peaks(source, need * 3, clip_len)          # с запасом: часть моментов отсеется
    log("Кандидаты: " + ", ".join(f"{tc(t)} (+{p} дБ)" for t, p in peaks))
    min_len, max_len = 10.0, 22.0
    plans: list[dict] = []          # {start, dur, peak, score, title, desc}
    for k, (peak, power) in enumerate(sorted(peaks, key=lambda x: x[1], reverse=True)):
        try:
            if ai.gemini:
                ws = max(0.0, peak - WINDOW_BEFORE)
                wl = min(dur_all, peak + WINDOW_AFTER) - ws
                v = ai.judge(proxy(source, ws, wl, TEMP / f"p{k}.mp4"), min_len, max_len, clip_len)
                if not v:
                    log(f"   {tc(peak)}: Gemini не ответила — пропуск")
                    continue
                log(f"   {tc(peak)}: {v['score']}/10, суть={v['has_payoff']}, чисто={v['clean_gameplay']} — "
                    f"{v['what'][:90]}")
                if not (v["has_payoff"] and v["clean_gameplay"] and v["score"] >= MIN_SCORE):
                    continue
                st = ws + max(0.0, min(float(v["start"]), wl - min_len))
                en = ws + min(float(v["end"]), wl)
                d = min(max_len, max(min_len, en - st))
                st = min(st, max(0.0, dur_all - d))
                plans.append({"start": st, "dur": d, "peak": peak, "score": v["score"],
                              "title": v["title"], "desc": v["description"]})
            else:
                st = max(0.0, peak - PRE_PEAK)
                text = None
                if ai.ready():
                    imgs = frames(source, [st + 0.5, peak, st + clip_len - 1.0], f"c{k}_{int(peak)}")
                    text = ask_ai_logged(ai, imgs, power)
                    if text and not text.get("clean_gameplay", True):
                        log(f"   {tc(peak)}: не чистый геймплей ({text.get('reason', '')}) — пропуск")
                        continue
                plans.append({"start": st, "dur": clip_len, "peak": peak, "score": power,
                              "title": (text or {}).get("title"), "desc": (text or {}).get("description")})
            if not ALLOW_VOICE:
                sr = speech_ratio(source, plans[-1]["start"], plans[-1]["dur"])
                if sr > MAX_SPEECH:
                    log(f"   {tc(peak)}: слышно голос ({sr:.0%} времени) — пропуск")
                    plans.pop()
        except Exception as e:
            log(f"   {tc(peak)}: ошибка разбора — {e}")
        if not ai.gemini and len(plans) >= need:      # без Gemini оценивать нечего — берём первые
            break

    # лучшие по оценке, без пересечений по времени
    chosen: list[dict] = []
    for p in sorted(plans, key=lambda x: x["score"], reverse=True):
        if all(p["start"] + p["dur"] <= c["start"] or c["start"] + c["dur"] <= p["start"] for c in chosen):
            chosen.append(p)
        if len(chosen) >= need:
            break
    if ai.gemini:
        log(f"Годных моментов: {len(plans)}, берём {len(chosen)}")

    made, used = 0, []
    for p in chosen:
        n = done + made + 1
        try:
            title = p["title"] or FALLBACK_TITLE
            desc = p["desc"] or ""
            if "#cs2" not in desc:
                desc = f"{desc}\n\n{HASHTAGS}".strip()
            log(f"Клип {n}: {tc(p['start'])}–{tc(p['start'] + p['dur'])} ({p['dur']:.0f} с), «{title}»")
            out = render(source, p["start"], p["dur"], title, OUTPUT / f"cs2_clip_{n:02d}.mp4", banner_position)
            caption = f"{title}\n\n{desc}"
            (OUTPUT / f"cs2_clip_{n:02d}.txt").write_text(f"{caption}\n\nисходник: {src_url}\n", encoding="utf-8")
            if send:
                # последняя строка — только для тебя (откуда момент); в пост её копировать не нужно
                send_video(out, f"{caption}\n\n🔗 исходник: {src_url}")
                log("   отправлен в Telegram")
            made += 1
            used.append(p["peak"])
        except Exception as e:
            failed.append(f"клип {n} ({tc(p['start'])}): {redact(str(e))[:300]}")
            log(f"   ОШИБКА клипа {n}: {e}\n{traceback.format_exc(limit=2)}")
    return made, used


def main() -> int:
    ap = argparse.ArgumentParser(description="CS2-хайлайты → вертикальные клипы → Telegram")
    ap.add_argument("--url", default=os.getenv("VIDEO_URL", ""),
                    help="ссылка: YouTube, Google Drive, прямой .mp4. Пусто — бот сам ищет видео на YouTube")
    ap.add_argument("--file", help="локальный файл вместо ссылки (для проверки)")
    ap.add_argument("--count", type=int, default=int(os.getenv("CLIPS_COUNT") or 5))
    ap.add_argument("--duration", type=float, default=float(os.getenv("CLIP_DURATION") or 15))
    ap.add_argument("--banner-position", choices=["bottom", "top"], default=os.getenv("BANNER_POSITION") or "bottom")
    ap.add_argument("--no-send", action="store_true", help="только смонтировать в output/, не слать в Telegram")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")   # русский журнал без «кракозябр» в консоли Windows
    except (AttributeError, ValueError):
        pass

    load_dotenv(ROOT / ".env")
    clip_len = min(22.0, max(10.0, a.duration))     # ТЗ: 10–22 с
    count = max(1, min(20, a.count))
    send = not a.no_send
    if send and not (os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_ADMIN_ID")):
        log("Нет TELEGRAM_BOT_TOKEN / TELEGRAM_ADMIN_ID — клипы будут только в output/")
        send = False
    TEMP.mkdir(exist_ok=True)
    OUTPUT.mkdir(exist_ok=True)
    state = load_state()

    # откуда брать видео: файл → ссылка → автопоиск на YouTube (до 3 видео за запуск, пока не наберём count)
    if a.file:
        sources = [{"id": Path(a.file).name, "url": str(Path(a.file).resolve()), "title": Path(a.file).name}]
    elif a.url.strip():
        u = a.url.strip()
        yt = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", u)   # YouTube — запоминаем по ID ролика,
        sources = [{"id": yt.group(1) if yt else u, "url": u, "title": u}]   # как и в автопоиске
    else:
        log("Ссылки нет — ищу хайлайты про-игроков и Faceit на YouTube…")
        sources = search_videos(state)
        if not sources:
            log("Новых подходящих видео не нашлось")
            if send:
                notify("🤷 Не нашёл новых CS2-хайлайтов без стримеров. Дай ссылку вручную или попробуй позже.")
            return 1
        for s in sources:
            log(f"   найдено: {s['title'][:70]} ({s['channel']}, {s['views']:,} просм.)")

    ai = AI()
    if not ai.ready():
        log(f"Нет GEMINI_API_KEY / OPENROUTER_API_KEY — заголовок «{FALLBACK_TITLE}», вебку проверить нечем")

    done, failed = 0, []
    for s in sources:
        if done >= count:
            break
        log(f"Видео: {s['title'][:80]}")
        try:
            source = Path(s["url"]) if a.file else download(s["url"])
            log(f"   {probe(source).duration / 60:.1f} мин")
            made, used = make_clips(source, s["url"], count - done, clip_len, ai, a.banner_position,
                                    send, done, failed)
            done += made
        except Exception as e:      # видео не скачалось / без звука — берём следующее (и не запоминаем его:
            failed.append(f"{s['title'][:60]}: {redact(str(e))[:300]}")   # сбой мог быть случайным)
            log(f"   ОШИБКА видео: {e}")
            continue
        if not a.file:              # запоминаем, чтобы в следующий раз не брать то же видео
            state["videos"][s["id"]] = {"title": s["title"][:120], "clips": made, "peaks": used,
                                        "date": time.strftime("%Y-%m-%d")}
            save_state(state)

    log(f"Итог: готово {done} из {count}" + (f", ошибок: {len(failed)}" if failed else ""))
    if send and (failed or done < count):
        notify(f"⚠️ Готово {done} из {count}." + ("\nНе получилось:\n" + "\n".join(failed) if failed else "")
               + ("\nОстальные моменты отсеяны: без сути (оценка ниже 7), вебка, руки или чат стрима." if done < count else ""))
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
