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
- `WELCOME_CREDITS` — кредиты новому пользователю (по умолчанию 3)
- `FREE_EMAILS` — список email через запятую; этим аккаунтам генерация без списания кредитов (безлимит)
- `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` — только тестовый режим
- `STRIPE_PRICE_STARTER`, `STRIPE_PRICE_STUDIO`, `STRIPE_PRICE_PRO` — id цен пакетов

Стоимость генерации: 1 кредит за каждые начатые 5 секунд.
