"""Бот геймплей-клипов: запись стрима → громкие моменты → вертикальные клипы 1080×1920 → Telegram.

Как работает (по шагам):
1. `resolve()`      — по ссылке (Kick, Twitch, YouTube, .m3u8, .mp4) или файлу узнаём адрес видео и длину (yt-dlp).
2. `loudness()`     — громкость всей записи по секундам (берём самое лёгкое качество, это быстро).
3. `peaks()`        — секунды, где громкость резко выше обычной для этого места: выстрелы, крики, смех.
4. `cut()`          — каждый момент вырезаем в хорошем качестве (≈30 с).
5. `Brain.judge()`  — Gemini смотрит кусок и пишет заголовок, хэштеги и оценку (без ключа — заголовок из config).
6. `render()`       — монтаж: размытый фон + геймплей 16:9 по центру + заголовок сверху + баннер (стоп-кадр
                      посередине ролика, как у бота Калатая) + нормализация громкости + сжатие под лимит Telegram.
7. `send_video()`   — отправка в Telegram (sendVideo) на TELEGRAM_ADMIN_ID с заголовком и хэштегами.
Ошибка на одном клипе не роняет скрипт: он пишет её в журнал и в Telegram и идёт к следующему.

Запуск:  python clipper.py --url <ссылка>            (или --file video.mp4; --count 3; --no-send — без отправки)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"          # временные куски (не в git)
OUT = ROOT / "out"            # готовые клипы (не в git; в Actions их можно скачать как артефакт)
FONT = "assets/font.ttf"      # путь ОТНОСИТЕЛЬНО ROOT: ffmpeg запускаем из ROOT, так в фильтрах нет «C:» и кириллицы
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130 Safari/537.36")


# ───────────────────────────── общее ─────────────────────────────

def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), redact(msg), flush=True)


def redact(text: str) -> str:
    """Вырезает секреты из текста (на случай, если адрес с токеном попал в текст ошибки)."""
    for name in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY"):
        v = os.getenv(name)
        if v and len(v) > 6:
            text = text.replace(v, f"<{name}>")
    return text


def load_dotenv(path: Path) -> None:
    """Локально секреты лежат в .env (в Actions — в Secrets). Пробелы и переносы строк по краям обрезаем:
    лишний перенос в конце токена ломает адрес Telegram (так уже было в боте Калатая)."""
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_ID", "GEMINI_API_KEY"):
        if os.getenv(k):
            os.environ[k] = os.environ[k].strip()


def ffmpeg_exe() -> str:
    """Системный ffmpeg (в Actions), иначе — из пакета imageio-ffmpeg (локально на Windows)."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def run_ffmpeg(args: list[str], what: str) -> str:
    """Запуск ffmpeg из папки проекта. Возвращает stderr (там журнал ffmpeg). Ошибка → RuntimeError с хвостом."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-y", *args], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg ({what}) упал: {p.stderr.strip()[-1200:]}")
    return p.stderr


@dataclass
class Probe:
    duration: float
    has_audio: bool
    width: int = 0
    height: int = 0


def probe(path: str | Path) -> Probe:
    """Длина, наличие звука и размер кадра — из вывода `ffmpeg -i` (ffprobe в imageio-ffmpeg нет)."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", p.stderr)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0
    wh = re.search(r"Video:.*?, (\d{2,5})x(\d{2,5})", p.stderr)
    return Probe(dur, "Audio:" in p.stderr, int(wh.group(1)) if wh else 0, int(wh.group(2)) if wh else 0)


# ───────────────────────────── 1. источник ─────────────────────────────

@dataclass
class Source:
    name: str                      # название записи (для журнала)
    duration: float
    video: str                     # адрес/путь видео в хорошем качестве (до 1080p)
    audio: str | None = None       # отдельная дорожка звука (YouTube отдаёт видео и звук раздельно)
    low: str = ""                  # самое лёгкое качество — для замера громкости
    headers: dict = field(default_factory=dict)

    def inputs(self, start: float | None = None, low: bool = False) -> list[str]:
        """Аргументы ffmpeg для входа (с заголовками HTTP и перемоткой на start)."""
        out: list[str] = []
        urls = [self.low or self.video] if low else [self.video] + ([self.audio] if self.audio else [])
        for u in urls:
            if u.startswith("http"):
                if self.headers:
                    out += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in self.headers.items())]
                out += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
            if start is not None:
                out += ["-ss", f"{start:.3f}"]
            out += ["-i", u]
        return out


def _kick_page(url: str) -> str | None:
    """Запасной путь для Kick: адрес HLS записи из метатега og:video на странице записи."""
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=30, follow_redirects=True)
        m = re.search(r'og:video" content="([^"]+?\.m3u8)', r.text) or \
            re.search(r'recording_url\\*":\\*"([^"\\]+?\.m3u8)', r.text)
        return m.group(1) if m else None
    except httpx.HTTPError:
        return None


def resolve(url: str) -> Source:
    """Ссылка или файл → Source. Ссылки разбирает yt-dlp (понимает Kick, Twitch, YouTube и прямые .m3u8/.mp4)."""
    if Path(url).exists():
        p = probe(url)
        return Source(Path(url).name, p.duration, str(Path(url).resolve()))

    import yt_dlp

    def info(fmt: str) -> dict:
        with yt_dlp.YoutubeDL({"format": fmt, "quiet": True, "no_warnings": True, "noplaylist": True}) as y:
            return y.extract_info(url, download=False)

    try:
        best = info("bv*[height<=1080]+ba/b[height<=1080]/b")
    except Exception as e:  # yt-dlp не понял ссылку — для Kick пробуем страницу записи
        m3u8 = _kick_page(url) if "kick.com" in url else None
        if not m3u8:
            raise RuntimeError(f"не получилось открыть видео по ссылке: {e}") from e
        log("yt-dlp не открыл запись Kick — беру адрес со страницы записи")
        url = m3u8
        best = info("b[height<=1080]/b")
    try:
        low = info("worstaudio/worst")
        low_url = low.get("url") or ""
    except Exception:
        low_url = ""
    if not best.get("url") and not best.get("requested_formats"):
        raise RuntimeError("по ссылке не одно видео, а список (канал/плейлист) — нужна ссылка на конкретную запись")
    if best.get("requested_formats"):          # видео и звук раздельно
        v, a = best["requested_formats"][0], best["requested_formats"][1]
        video, audio, headers = v["url"], a["url"], v.get("http_headers") or {}
    else:
        video, audio, headers = best["url"], None, best.get("http_headers") or {}
    dur = float(best.get("duration") or 0)
    src = Source(best.get("title") or url, dur, video, audio, low_url, headers)
    if not src.duration:
        src.duration = probe(video).duration
    return src


# ───────────────────────────── 2–3. громкие моменты ─────────────────────────────

def loudness(src: Source) -> list[float]:
    """Громкость (RMS, дБ) каждой секунды записи. Звук пережимаем в 8 кГц и режем на блоки по 8000 отсчётов = 1 с."""
    log(f"Замер громкости всей записи ({src.duration / 60:.0f} мин)…")
    err = run_ffmpeg([*src.inputs(low=True), "-vn", "-af",
                      "aresample=8000,asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,"
                      "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level",
                      "-f", "null", "-"], "громкость")
    levels = []
    for m in re.finditer(r"lavfi\.astats\.Overall\.RMS_level=(-?[\d.]+|-?inf)", err):
        v = m.group(1)
        levels.append(-90.0 if "inf" in v else max(-90.0, float(v)))
    log(f"   секунд со звуком: {len(levels)}")
    return levels


def peaks(levels: list[float], cfg: dict, duration: float) -> list[tuple[float, float]]:
    """Самые «выделяющиеся» секунды: громкость (сглаженная за 3 с) минус обычная громкость вокруг (медиана за 60 с).
    Так в игре, где постоянно стреляют, выбираются не все подряд секунды, а реальные всплески.
    Возвращает [(секунда пика, сила всплеска)] — по убыванию силы, не ближе min_gap друг к другу."""
    c = cfg["clips"]
    n = len(levels)
    if n == 0:
        return []
    smooth = [sum(levels[max(0, i - 1):i + 2]) / len(levels[max(0, i - 1):i + 2]) for i in range(n)]
    step = 5                                    # медиану считаем раз в 5 с — быстро и для длинных записей
    base = {}
    for i in range(0, n, step):
        base[i] = statistics.median(levels[max(0, i - 30):i + 30])
    score = [smooth[i] - base[i - i % step] for i in range(n)]
    lo = c["skip_start"] + c["before"]
    hi = min(n, duration or n) - c["skip_end"] - c["after"]
    order = sorted(range(int(lo), int(max(lo, hi))), key=lambda i: score[i], reverse=True)
    picked: list[tuple[float, float]] = []
    for i in order:
        if all(abs(i - p) >= c["min_gap"] for p, _ in picked):
            picked.append((float(i), round(score[i], 1)))
        if len(picked) >= c["candidates"]:
            break
    return picked


def cut(src: Source, start: float, dur: float, out: Path) -> Path:
    """Вырезает кусок в хорошем качестве. Перекодируем (ultrafast) — так рез точный по кадру, а не по ключевому кадру."""
    maps = ["-map", "0:v:0", "-map", "1:a:0"] if src.audio else ["-map", "0:v:0", "-map", "0:a:0?"]
    run_ffmpeg([*src.inputs(start), "-t", f"{dur:.3f}", *maps, "-c:v", "libx264", "-preset", "ultrafast",
                "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(out)], "вырезать кусок")
    return out


def proxy(src: Path, out: Path) -> Path:
    """Лёгкая копия куска для Gemini (360p, 10 к/с, ~1 МБ)."""
    run_ffmpeg(["-i", str(src), "-vf", "scale=-2:360,fps=10", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "32", "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(out)], "превью для Gemini")
    return out


# ───────────────────────────── 5. Gemini ─────────────────────────────

class Brain:
    """Gemini смотрит кусок и отвечает JSON: заголовок, хэштеги, оценка. Модели перебираются по списку из config."""

    SCHEMA = {"type": "object", "properties": {
        "title": {"type": "string"}, "hashtags": {"type": "array", "items": {"type": "string"}},
        "score": {"type": "integer"}, "why": {"type": "string"}},
        "required": ["title", "hashtags", "score", "why"]}

    def __init__(self, cfg: dict):
        from google import genai
        from google.genai import types
        self.cfg, self.types = cfg, types
        t = int(cfg["gemini"]["timeout"] * 1000)
        self.client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=t))
        self.dead: set[str] = set()     # модели, которые в этом запуске уже отказали (лимит, нет доступа)

    def judge(self, video: Path) -> dict | None:
        g = self.cfg["gemini"]
        system = g["prompt"] + (f"\nО стриме: {g['hint']}" if g.get("hint") else "")
        part = self.types.Part.from_bytes(data=video.read_bytes(), mime_type="video/mp4")
        conf = self.types.GenerateContentConfig(system_instruction=system, temperature=0.4,
                                                response_mime_type="application/json", response_schema=self.SCHEMA)
        for m in g["models"]:
            if m in self.dead:
                continue
            try:
                r = self.client.models.generate_content(model=m, contents=[part, "Оцени этот кусок."], config=conf)
                d = json.loads(r.text or "")
                d["model"] = m
                return d
            except Exception as e:  # лимит, перегрузка, таймаут, кривой JSON — пробуем следующую модель
                code = getattr(e, "code", "")
                log(f"   Gemini {m}: {type(e).__name__} {code} — следующая модель")
                if code in (400, 403, 404, 429):
                    self.dead.add(m)
        return None


# ───────────────────────────── 6. монтаж ─────────────────────────────

ALLOWED = re.compile(r"[^0-9A-Za-zА-Яа-яЁёЇїІіЄєҐґ .,!?:;\"'«»()\-–—%+#&/]")


def wrap_title(text: str, cfg: dict) -> tuple[list[str], int]:
    """Перенос заголовка по словам так, чтобы каждая строка была уже max_width пикселей (меряем шрифтом через Pillow).
    Не влезает в max_lines строк — уменьшаем шрифт; совсем не влезает — обрезаем с «…»."""
    from PIL import ImageFont
    t = cfg["title"]
    text = re.sub(r"\s+", " ", ALLOWED.sub("", text)).strip()   # эмодзи и редких символов в шрифте нет
    if not text:
        return [], t["font_size"]
    size = t["font_size"]
    while True:
        font = ImageFont.truetype(str(ROOT / FONT), size)
        lines: list[str] = []
        for word in text.split(" "):
            if lines and font.getlength(f"{lines[-1]} {word}") <= t["max_width"]:
                lines[-1] += f" {word}"
            else:
                while font.getlength(word) > t["max_width"] and len(word) > 1:   # одно слово шире экрана
                    word = word[:-1]
                lines.append(word)
        if len(lines) <= t["max_lines"] or size <= t["min_font_size"]:
            break
        size -= 4
    if len(lines) > t["max_lines"]:
        lines = lines[:t["max_lines"]]
        while lines[-1] and font.getlength(lines[-1] + "…") > t["max_width"]:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines, size


def find_banner() -> Path | None:
    for name in ("banner.mp4", "banner.png"):
        if (ROOT / "assets" / name).exists():
            return ROOT / "assets" / name
    return None


def render(clip: Path, title: str, out: Path, cfg: dict, crf: int | None = None) -> Path:
    """Монтаж одного клипа одной командой ffmpeg (filter_complex). Схема:
    фон (растянут + кроп + boxblur + затемнение) → геймплей 1080×608 по центру → заголовок (drawtext по строкам)
    → баннер: freeze — стоп-кадр посередине и баннер на нём (как у Калатая), overlay — баннер поверх всего
    → звук: loudnorm → libx264 / aac 128k, битрейт ограничен так, чтобы файл влез в лимит Telegram."""
    L, T, B, V = cfg["layout"], cfg["title"], cfg["banner"], cfg["video"]
    W, H, fps = L["width"], L["height"], L["fps"]
    info = probe(clip)
    d = info.duration
    inputs = ["-i", str(clip)]
    fc = [f"[0:v]fps={fps},split=2[s1][s2]",
          f"[s1]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
          f"boxblur={L['blur']},eq=brightness={L['darken']}[bg]",
          f"[s2]scale={L['fg_width']}:{L['fg_height']}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
          f"setsar=1[fg]",
          "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]"]

    # заголовок: каждая строка — отдельный drawtext по центру; текст — из файла (не нужно экранировать кавычки)
    lines, size = wrap_title(title, cfg)
    draws = []
    for i, line in enumerate(lines):
        tf = WORK / f"{out.stem}_t{i}.txt"
        tf.write_text(line, encoding="utf-8")
        rel = tf.relative_to(ROOT).as_posix()
        box = f":box=1:boxcolor=black@{T['box_opacity']}:boxborderw=12" if T["box_opacity"] > 0 else ""
        y = T["y"] + i * (size + T["line_gap"] + (24 if box else 0))
        draws.append(f"drawtext=fontfile={FONT}:textfile={rel}:fontsize={size}:fontcolor=white:"
                     f"borderw={T['border']}:bordercolor=black{box}:x=(w-text_w)/2:y={y}")
    fc.append("[base]" + (",".join(draws) if draws else "null") + "[titled]")

    # звук ролика (если в записи звука нет — тишина)
    if info.has_audio:
        fc.append("[0:a]aformat=sample_rates=48000:channel_layouts=stereo[a0]")
    else:
        fc.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{d:.3f}[a0]")

    banner = find_banner()
    total = d
    if banner and B["mode"] == "freeze":
        is_png = banner.suffix == ".png"
        bp = None if is_png else probe(banner)
        bd = float(B["png_seconds"]) if is_png else bp.duration
        # стоп-кадр ровно на половине ИТОГОВОГО ролика (видео + баннер), но не позже чем за 1 с до конца видео
        mid = round(min((d + bd) / 2, d - 1.0), 3)
        total = d + bd
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{bd:.3f}", "-i", str(banner)] if is_png \
            else ["-i", str(banner)]
        fc += ["[titled]split=2[v1][v2]",
               f"[v1]trim=0:{mid},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={bd:.3f}[va]",
               f"[v2]trim=start={mid},setpts=PTS-STARTPTS[vb]",
               f"[1:v]fps={fps},{_banner_scale(B)},setpts=PTS-STARTPTS+{mid}/TB[bn]",
               f"[va][bn]overlay=x=(W-w)/2:y='{_banner_y(B)}':enable='between(t,{mid},{mid + bd:.3f})':"
               f"eof_action=pass[vab]",
               "[vab][vb]concat=n=2:v=1:a=0,format=yuv420p[vout]",
               "[a0]asplit=2[x1][x2]",
               f"[x1]atrim=0:{mid},asetpts=PTS-STARTPTS[aa]",
               f"[x2]atrim=start={mid},asetpts=PTS-STARTPTS[ab]"]
        if bp and bp.has_audio:   # звук баннера; короче стоп-кадра — добиваем тишиной
            fc.append(f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,apad,atrim=0:{bd:.3f},"
                      f"asetpts=PTS-STARTPTS[ba]")
        else:
            fc.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{bd:.3f}[ba]")
        fc.append("[aa][ba][ab]concat=n=3:v=0:a=1[am]")
    elif banner:  # overlay: баннер весь клип; mp4 зацикливается на длину клипа
        inputs += ["-loop", "1", "-framerate", str(fps), "-i", str(banner)] if banner.suffix == ".png" \
            else ["-stream_loop", "-1", "-i", str(banner)]
        fc += [f"[1:v]fps={fps},{_banner_scale(B)}[bn]",
               f"[titled][bn]overlay=x=(W-w)/2:y='{_banner_y(B)}':shortest=1,format=yuv420p[vout]",
               "[a0]anull[am]"]
    else:
        fc += ["[titled]format=yuv420p[vout]", "[a0]anull[am]"]
    fc.append(f"[am]loudnorm={cfg['audio']['loudnorm']},aresample=48000[aout]")

    # потолок битрейта видео: (лимит МБ × 8 бит) / длительность − звук
    abr = int(str(V["audio_bitrate"]).rstrip("k"))
    vk = max(800, int(float(V["max_mb"]) * 8 * 1024 / total - abr - 40))
    run_ffmpeg([*inputs, "-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", V["preset"], "-crf", str(crf or V["crf"]), "-pix_fmt", "yuv420p",
                "-maxrate", f"{vk}k", "-bufsize", f"{vk * 2}k", "-r", str(fps),
                "-c:a", "aac", "-b:a", str(V["audio_bitrate"]), "-t", f"{total:.3f}",
                "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "монтаж")
    mb = out.stat().st_size / 1024 / 1024
    if mb > 49 and (crf or V["crf"]) < 35:      # на всякий случай: не влезли в 50 МБ — пережимаем сильнее
        log(f"   {out.name}: {mb:.1f} МБ — больше лимита Telegram, пережимаю")
        return render(clip, title, out, cfg, (crf or V["crf"]) + 5)
    log(f"   готово: {out.name} — {probe(out).duration:.1f} с, {mb:.1f} МБ"
        + (f", баннер {banner.name} ({B['mode']})" if banner else ", без баннера"))
    return out


def _banner_scale(B: dict) -> str:
    key = f",chromakey={B['chroma']}" if B.get("chroma") else ""
    return f"scale={int(B['width']) // 2 * 2}:-2{key},format=rgba"


def _banner_y(B: dict) -> str:
    # bottom: на y=1420 (ниже геймплея, выше кнопок TikTok/Shorts); если баннер высокий — прижимаем к низу экрана
    return f"min({B['bottom_y']},H-h)" if B["position"] == "bottom" else "(H-h)/2"


# ───────────────────────────── 7. Telegram ─────────────────────────────

def tg(method: str, **kw) -> dict:
    """Запрос к Telegram Bot API с 3 попытками (на 429 ждём, сколько сказал Telegram)."""
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"
    last = ""
    for attempt in range(3):
        try:
            files = kw.pop("_files", None)
            if files:
                with open(files, "rb") as f:
                    r = httpx.post(url, data=kw, files={"video": (Path(files).name, f, "video/mp4")}, timeout=600)
                kw["_files"] = files
            else:
                r = httpx.post(url, data=kw, timeout=60)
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
        except (httpx.HTTPError, ValueError) as e:
            last = f"{type(e).__name__}: {e}"
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(redact(f"Telegram {method}: {last}"))


def send_video(path: Path, caption: str) -> None:
    p = probe(path)
    tg("sendVideo", chat_id=os.environ["TELEGRAM_ADMIN_ID"], caption=caption[:1024], supports_streaming="true",
       width=str(p.width or 1080), height=str(p.height or 1920), duration=str(int(round(p.duration))),
       _files=str(path))


def notify(text: str) -> None:
    """Служебное сообщение в Telegram; если и оно не ушло — только в журнал (скрипт не падает)."""
    try:
        tg("sendMessage", chat_id=os.environ["TELEGRAM_ADMIN_ID"], text=text[:4000])
    except Exception as e:
        log(f"не отправилось сообщение: {e}")


# ───────────────────────────── главный цикл ─────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="Вертикальные геймплей-клипы из записи стрима → Telegram")
    ap.add_argument("--url", help="ссылка на запись (Kick, Twitch, YouTube, .m3u8, .mp4)")
    ap.add_argument("--file", help="локальный видеофайл вместо ссылки")
    ap.add_argument("--count", type=int, help="сколько клипов (по умолчанию из config.yaml)")
    ap.add_argument("--no-send", action="store_true", help="только смонтировать в out/, в Telegram не слать")
    a = ap.parse_args()
    try:  # русский текст в журнале без «кракозябр» в консоли Windows
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    if a.count:
        cfg["clips"]["count"] = a.count
    url = a.file or a.url or os.getenv("SOURCE_URL") or cfg["source"]["url"]
    if not url:
        log("Нет ссылки: укажи --url (или source.url в config.yaml)")
        return 2
    send = not a.no_send
    if send and not (os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_ADMIN_ID")):
        log("Нет TELEGRAM_BOT_TOKEN / TELEGRAM_ADMIN_ID — клипы будут только в out/")
        send = False
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)

    try:
        src = resolve(url)
        log(f"Запись: {src.name} ({src.duration / 60:.1f} мин)")
        found = peaks(loudness(src), cfg, src.duration)
    except Exception as e:  # без записи делать нечего — сообщаем и выходим
        log(f"ОШИБКА: {e}")
        if send:
            notify(f"❌ Не получилось разобрать запись:\n{url}\n{redact(str(e))[:500]}")
        return 1
    if not found:
        log("Громких моментов не нашлось")
        if send:
            notify(f"🤷 В записи не нашлось громких моментов:\n{url}")
        return 0
    log(f"Кандидатов: {len(found)} — " + ", ".join(f"{int(t) // 60}:{int(t) % 60:02d}" for t, _ in found))

    brain = None
    if os.getenv("GEMINI_API_KEY"):
        try:
            brain = Brain(cfg)
        except Exception as e:
            log(f"Gemini не запустилась ({type(e).__name__}) — заголовки из config")

    # 4–5. каждый кандидат: вырезать → Gemini → оценка
    c = cfg["clips"]
    judged = []
    for n, (t, power) in enumerate(found, 1):
        start = max(0.0, t - c["before"])
        tag = f"m{int(t)}"
        try:
            log(f"[{n}/{len(found)}] момент {int(t) // 60}:{int(t) % 60:02d} (всплеск +{power} дБ)")
            piece = cut(src, start, c["before"] + c["after"], WORK / f"{tag}.mp4")
            verdict = brain.judge(proxy(piece, WORK / f"{tag}_360.mp4")) if brain else None
            if verdict:
                log(f"   Gemini ({verdict['model']}): {verdict['score']}/10 «{verdict['title']}» — {verdict['why']}")
            else:
                verdict = {"title": cfg["telegram"]["default_title"], "hashtags": [], "score": 0, "why": ""}
            judged.append({"t": t, "power": power, "piece": piece, **verdict})
        except Exception as e:
            log(f"   пропуск: {e}")
    # лучшие по оценке Gemini (без Gemini — по силе всплеска); слабые отсекаем, если хватает сильных
    judged.sort(key=lambda j: (j["score"], j["power"]), reverse=True)
    good = [j for j in judged if j["score"] >= c["min_score"]] if brain else judged
    chosen = (good if len(good) >= c["count"] else judged)[:c["count"]]
    chosen.sort(key=lambda j: j["t"])           # по порядку в записи

    # 6–7. монтаж и отправка; ошибка одного клипа не останавливает остальные
    sent, failed = 0, []
    for n, j in enumerate(chosen, 1):
        tc = f"{int(j['t']) // 60}:{int(j['t']) % 60:02d}"
        try:
            log(f"Клип {n}/{len(chosen)} ({tc}): «{j['title']}»")
            out = render(j["piece"], j["title"], OUT / f"clip_{n:02d}_{int(j['t'])}.mp4", cfg)
            tags = " ".join(h if h.startswith("#") else f"#{h}" for h in j.get("hashtags") or []) \
                or cfg["telegram"]["hashtags"]
            if send:
                send_video(out, f"{j['title']}\n\n{tags}")
                log("   отправлен в Telegram")
            sent += 1
        except Exception as e:
            failed.append(f"{tc}: {redact(str(e))[:300]}")
            log(f"   ОШИБКА клипа {tc}: {e}\n{traceback.format_exc(limit=2)}")
    log(f"Итог: {sent} из {len(chosen)} клипов готово" + (f", ошибок: {len(failed)}" if failed else ""))
    if send and failed:
        notify(f"⚠️ Готово {sent} из {len(chosen)}. Не получилось:\n" + "\n".join(failed))
    return 0 if sent or not chosen else 1


if __name__ == "__main__":
    sys.exit(main())
