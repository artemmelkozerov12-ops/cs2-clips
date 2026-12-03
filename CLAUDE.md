# CLAUDE.md — Game Clips Bot

## Что это
Отдельный бот (не бот Калатая): ссылка на запись стрима с геймплеем → громкие моменты → вертикальные клипы
1080×1920 → Telegram (sendVideo на TELEGRAM_ADMIN_ID) с заголовком и хэштегами. Запуск — кнопкой
Run workflow в GitHub Actions (ссылка вводится в форме). Шпаргалка для пользователя — README.md.

## Пользователь
- Учится программировать. Всё, что он видит, — по-русски; объяснять каждый шаг; показывать результат кадрами/видео.

## Решения пользователя (03.12.2026)
- ТЗ: размытый фон (boxblur=20:5 + затемнение), геймплей 16:9 по ширине 1080×608, заголовок drawtext
  `assets/font.ttf` y=260 с переносом, баннер 900 px на y=1420 (bottom), loudnorm I=-14:TP=-1.5:LRA=11,
  libx264 fast crf 23 yuv420p, aac 128k, файл < 50 МБ, ошибка одного клипа не роняет скрипт.
- Баннер — **как у Калатая: стоп-кадр посередине ролика** (`banner.mode: freeze`); режим из ТЗ «поверх всего
  клипа, mp4 по кругу -stream_loop -1» оставлен как `overlay`.
- Отдельный бот, получатель — TELEGRAM_ADMIN_ID. Секреты: TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_ID, GEMINI_API_KEY.
- Начала ТЗ (источник видео, выбор моментов) у пользователя не было — решено: ссылка в форме запуска,
  моменты — всплески громкости, заголовок/хэштеги/оценка — Gemini (без ключа — из config).

## Файлы
- `clipper.py` — весь конвейер: resolve (yt-dlp; Kick — запасной путь через og:video) → loudness (RMS по секундам
  с самого лёгкого качества) → peaks (всплеск = сглаженная громкость − медиана за 60 с) → cut (точный рез,
  ultrafast) → Brain.judge (Gemini по 360p-превью) → render (один filter_complex) → send_video.
- `config.yaml` — все настройки и подсказка Gemini. `.github/workflows/clips.yml` — workflow_dispatch (url, count),
  клипы ещё и артефактом на 3 дня.
- `assets/font.ttf` (Russo One, OFL), `assets/banner.mp4|png` — кладёт пользователь.

## Запуск
- Локально: `.venv\Scripts\python clipper.py --file <видео> --count 1 --no-send` → `out/`.
- Python 3.10 локально (yt-dlp предупреждает об устаревании — в Actions 3.12), ffmpeg из imageio-ffmpeg.

## Правила
- Секреты только из env/Secrets, не печатать (`redact`). ffmpeg запускается из корня проекта, пути в фильтрах
  относительные (кириллица и «C:» в drawtext ломают разбор). Текст заголовка — через textfile.
- `work/`, `out/`, `.env`, `.venv` — не в git.
