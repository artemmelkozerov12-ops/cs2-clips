# CLAUDE.md — CS2 Highlights

## Что это
Отдельный проект (к боту Колотая отношения не имеет): ссылка на видео с геймплеем CS2 → громкие моменты →
вертикальные клипы 1080×1920 с хуком и баннером → личка Telegram. Пользователь делает CS2-видео
(баннер — его рекламный, «руб-ап»). Запуск — кнопка Run workflow в GitHub Actions. Шпаргалка — README.md.

## Пользователь
- Учится программировать. Всё, что он видит, — по-русски; объяснять каждый шаг; показывать результат кадрами/видео.
- Не путать с ботом Колотая: никаких его видео, баннеров и настроек здесь (даже для тестов).

## ТЗ (03.12.2026) и правки пользователя
- Структура: `.github/workflows/cs2_pipeline.yml`, `scripts/process_cs2.py`, `assets/`, `requirements.txt`, README.
- Inputs: video_url, clips_count (5), clip_duration (15, 10–22), banner_position (bottom/top).
- Скачивание: yt-dlp / gdown (Drive) / requests (прямой mp4) → temp/source.mp4.
- Хайлайты: RMS с шагом 0,5 с (numpy/scipy), всплеск над медианой 60 с; клип = пик −3,5 с … +остаток;
  между клипами ≥ 20 с.
- Заголовок/описание/проверка вебки: **только бесплатные модели** (решение 03.12.2026, вместо Claude из ТЗ):
  класс `AI` — Gemini (GEMINI_API_KEY, _2; список GEMINI_MODELS как у бота Колотая, JSON-схема), запасной —
  OpenRouter `:free` с картинками (список берётся из каталога openrouter.ai/api/v1/models при запуске).
  **Отбор с сутью** (пользователь: «красиво, но нету сути», 03.12.2026): `AI.judge()` — Gemini смотрит 360p-кусок
  ~40 с (WINDOW_BEFORE/AFTER) вокруг громкого места → what, has_payoff, score, start/end, clean_gameplay, title;
  берём has_payoff и score ≥ MIN_SCORE (7), лучшие без пересечений. Без Gemini — старая схема (пик −3,5 с,
  заголовок по 3 кадрам через OpenRouter или по умолчанию). Gemini 5xx — пропуск раза, 4xx — модель отдыхает.
- Монтаж: размытый фон boxblur 20:5 + затемнение, геймплей 1080×608, drawtext y=260 с переносом, баннер 900 px,
  bottom y=1420, loudnorm I=-14:TP=-1.5:LRA=11, libx264 fast crf 23 yuv420p, aac 128k, < 50 МБ, 60 fps.
- **Правки пользователя:** баннер — стоп-кадр посередине ролика (`BANNER_MODE = "freeze"`; режим ТЗ «поверх
  всего клипа, mp4 по кругу» = `overlay`); получатель — `TELEGRAM_ADMIN_ID` (в ТЗ был TELEGRAM_CHAT_ID).
- **Без стримеров (решение 03.12.2026):** только хайлайты про-игроков / Faceit / турниров, без голоса и вебки
  стримера. Пустая ссылка → `search_videos()` ищет на YouTube (SEARCH_QUERIES, стоп-слова BAD_WORDS в названии),
  до 3 видео за запуск, использованные — в `state.json` по ID ролика (коммит из workflow). Каждый момент:
  ИИ `clean_gameplay=false` (вебка, руки, монитор камерой, чат, меню) → пропуск. **Голос кастеров можно**
  (решение 03.12.2026): `ALLOW_VOICE = True`, `speech_ratio()` (Silero VAD) только в журнал; False — строгий режим.
  На YouTube пользователь не заливает и голоса нет → пик мата не нужен. Секрет `YT_COOKIES` — необязательный.
- Шрифт Montserrat Bold качается в workflow в assets/font.ttf (в git не лежит), запасной — DejaVu Sans Bold.

## Запуск
- Локально: `.venv\Scripts\python scripts\process_cs2.py --file <видео> --count 3 --no-send` → `output/`.
  Локально для проверки assets/font.ttf — копия Russo One (в .gitignore). ffmpeg — из imageio-ffmpeg.

## Правила
- Секреты только из env/Secrets, не печатать (`redact`). ffmpeg запускается из корня, пути в фильтрах
  относительные; текст заголовка — через textfile.
- `temp/`, `output/`, `.env`, `.venv`, `assets/font.ttf` — не в git.

## Решения 03.12.2026 (вечер) — текущее направление
- Источник: русские видео про CS2 с YouTube — хайлайты, мувики, обзоры, лайфхаки/гайды; ТОЛЬКО Creative Commons
  (фильтр поиска + проверка поля license перед скачиванием). Без кастеров и стримеров (стоп-слова BAD_WORDS).
- Отбор «с человеческим фактором»: scout() (Gemini смотрит видео кусками по 10 мин + расшифровка Whisper base) →
  verdict() (Gemini как зритель 16–25 лет: feeling, liked, would_finish, clear, score ≥ 7). Ролики 30–60 с.
- Без субтитров (SUBTITLES=False), без подписи автора на видео (CREDIT_ON_VIDEO=False); автор — одна строка
  в описании поста (требование CC BY). «Уникализацию» (ускорение 1–2 % и т.п. против распознавания TikTok)
  пользователь просил — Claude отказался: обход защиты авторских прав. Не добавлять.

## Решения 03.12.2026 (поздно) — заменяют пункты выше про Creative Commons и автора
- Лицензию не проверяем (решение пользователя): любые видео про CS2, названия на любом языке; запросы рус+англ.
- В ролике нет английской речи: `speech_language()` (Silero VAD + Whisper detect_language по речи куска);
  речь не из SPEECH_LANGS ({"ru"}) дольше 10 % — пропуск. Без речи — можно. Стримы режет ИИ (вердикт, clear=false).
- Автора нет ни на видео, ни в описании (CREDIT_IN_CAPTION=False). В Telegram — «🔗 исходник» только для пользователя.
- «Уникализацию» пользователь просил ещё раз (для TikTok) — Claude снова отказался. Не добавлять.
- Видимый монтаж (вместо «уникализации», 03.12.2026): FLASH_IN, TITLE_FADE, наезд PUNCH_ZOOM на punch_at из вердикта,
  PROGRESS_BAR (белая полоска overlay x=-w+w*t/dur — drawbox с t не работал), FADE_OUT картинка+звук.

## GitHub
- https://github.com/artemmelkozerov12-ops/cs2-clips (public), ветка main. Workflow `CS2 Clips`: cron 07:00 и 16:00 UTC
  (09:00/18:00 Киев) + workflow_dispatch; коммитит state.json. Локальный автор коммитов — анонимный noreply.

## 07.12.2026 — качество и самообучение
- 3 ролика × пачки 09/12/15/18/21 (loop.SLOT_HOURS). Вердикт = фокус-группа из 4 персон (panel): средняя ≥ MIN_SCORE 8,
  досмотрели ≥ MIN_FINISH 3. Надписи callouts (ASS стиль C, y=CALLOUT_Y). Субтитры make_srt → sendDocument
  (сдвиг таймкодов после середины на длину баннера). Кнопки posted:/bad: (send_video, clip_id).
- scripts/feedback.py: listen() (getUpdates между пачками в loop.listen_and_learn), stats() (yt-dlp TikTok),
  learn() (Gemini → state.taste.rules → process_cs2.TASTE в промптах SCOUT/VERDICT). state.clips — реестр роликов.
- save_state.py: двухуровневое слияние словарей (videos, clips, …).
