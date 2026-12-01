# Video Studio backend

Бесплатный веб-сервис на Render: вход через Google, кредиты, свои видео и прокси к API пода. Отдаёт и существующий фронтенд, чтобы `https://video.klarraumapp.com/auth/google/callback` работал на том же хосте.

## Локально

```sh
cd studio-server
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
# заполнить .env (см. .env.example), секрет в git не класть
uvicorn main:app --host 127.0.0.1 --port 10000
```

## Переменные окружения

Задавать только в Render или в локальном `.env`. В репозиторий значения не писать.

- `DATABASE_URL` — Postgres
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`
- `SESSION_SECRET`
- `PUBLIC_BASE_URL` — `https://video.klarraumapp.com`
- `POD_API_BASE` — публичный URL API пода
- Новые аккаунты начинают с нулевым балансом.
- `FREE_EMAILS` — список email через запятую; этим аккаунтам генерация без списания кредитов (безлимит)
- `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` — только тестовый режим
- `STRIPE_PRICE_START`, `STRIPE_PRICE_CREATOR`, `STRIPE_PRICE_STUDIO` — id цен пакетов Start / Creator / Studio
- `GPU_COST_PER_HOUR` — ставка GPU в долларах за час для учёта себестоимости (по умолчанию 0.89)
- `LLM_API_KEY` — ключ OpenAI-совместимого API для карточки плана. Пусто: план собирается из шаблонов, без сети
- `LLM_MODEL` — дешёвая модель, по умолчанию `gpt-4o-mini`. Пользователь модель не выбирает
- `LLM_BASE_URL` — база API, по умолчанию `https://api.openai.com/v1`

Стоимость генерации: 1 кредит за каждые начатые 5 секунд (10 с = 2, 30 с = 6, минута = 12). Карточка плана в чате бесплатная. Режим «было → стало» стоит столько же, сколько обычный ролик той же длины. Страница учёта себестоимости для FREE_EMAILS: `/owner`.

Пользователи, кредиты, платежи и строки библиотеки видео лежат в Postgres (`DATABASE_URL`), не на диске сервиса. Чаты и черновики остаются в браузере. Файлы роликов отдаёт под.

Сборку фильма делает бинарник ffmpeg из пакета `imageio-ffmpeg`, без системного ffmpeg. Режим «Режиссёр» считает весь фильм заранее: 1 кредит за кадр и 1 кредит за каждый переход 5 с (около $0.09 за переход). Сборка ffmpeg кредиты не списывает. Пока `DIRECTOR_ENABLED` пустой, кнопка «Делать» не запускает под: сначала нужно вставить `studio-server/pod/stills_endpoint.py` в `/workspace/t2v/t2v.py` и перезапустить под только командой `bash /workspace/t2v/start_api.sh`, когда очередь пустая.

SeedVR2 и RIFE после сборки не включены. Под не подтвердил, что эти модели загружены, поэтому шаг качества остаётся выключенным и кредиты за него не списываются.
