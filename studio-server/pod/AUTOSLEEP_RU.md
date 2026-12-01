# Автосон GPU-сервера

По умолчанию выключено (`GPU_AUTOSLEEP_ENABLED` пустой): бэкенд работает как раньше с фиксированным `POD_API_BASE`.

## Как это работает
1. Пользователь жмёт «Сгенерировать». Если пода нет, `POST /api/generate` создаёт новый on-demand под RTX 4090
   в `EUR-IS-1` с тем же network volume (`/workspace`: модели, ComfyUI, t2v). Кредиты не списываются, ответ `202 {state:"waking"}`.
2. Фронт показывает «Запускаем сервер ~N мин» и повторяет запрос каждые 15 с. Когда `/health` пода отвечает,
   задача уходит на под и кредиты списываются как обычно.
3. На поде `pod_boot.sh` ставит зависимости (из кэша `/workspace/wheels`), запускает ComfyUI, t2v API и `idle_watchdog.py`.
4. Если 10 минут нет задач и очередь ComfyUI пустая (и прошло 15 минут с запуска), под сам себя удаляет.
   Network volume с моделями и готовыми видео остаётся. Под с network volume на RunPod нельзя «остановить», только удалить.
5. Готовые видео (финал, все сцены, первый кадр, постер) сразу после готовности копируются в Cloudflare R2
   (префикс `video/<id>/`, бесплатный тариф 10 ГБ, скачивание бесплатно) и/или на диск `MEDIA_DIR`, и дальше отдаются
   оттуда: `/api/media` отвечает 302 на временную подписанную ссылку R2 (перемотка работает), под для просмотра не нужен.
   Метка «скопировано» ставится в БД (`r2_at`) только после загрузки всех файлов; манифест в R2 пишется последним.
   Старые ролики докачиваются в фоне при старте и каждые 30 минут, пока под доступен.
   S3 API RunPod (`RUNPOD_S3_*`) — необязательный запасной путь. Платный диск не нужен.

## Включение (после согласия владельца)
1. На текущем поде, когда очередь пустая:
   ```bash
   mkdir -p /workspace/t2v/autosleep
   cp pod_boot.sh idle_watchdog.py /workspace/t2v/autosleep/
   # Кэш колёс, чтобы новый под стартовал без скачивания с PyPI:
   cd /workspace/ComfyUI && pip download -d /workspace/wheels -r requirements.txt \
     $(for r in custom_nodes/*/requirements.txt; do echo -r $r; done)
   # Проверка сторожа без удаления пода (dry run):
   GPU_IDLE_MINUTES=1 GPU_IDLE_GRACE_MINUTES=0 timeout 150 python3 /workspace/t2v/autosleep/idle_watchdog.py
   ```
2. Хранилище видео: в Render (`video-studio-api`) задать `R2_ACCOUNT_ID`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`
   (те же значения, что у `klarraum-pages`; ключи R2 только из панели Cloudflare/Render, в чат и git не класть).
   Дождаться, пока все старые ролики скопируются (`r2_at` в таблице videos не NULL), и только потом включать автосон.
3. В Render (`video-studio-api`) задать: `RUNPOD_API_KEY`, `RUNPOD_NETWORK_VOLUME_ID`, `RUNPOD_S3_ACCESS_KEY`,
   `RUNPOD_S3_SECRET_KEY` (необязательно), при желании `RUNPOD_SSH_PUBLIC_KEY`. `GPU_AUTOSLEEP_ENABLED` пока пустой.
4. Смерджить PR, дождаться деплоя.
5. Удалить старый под `4x64rlqm554zsm` (volume остаётся), затем `GPU_AUTOSLEEP_ENABLED=1`.
6. Тест: нажать «Сгенерировать» на 5 с, замерить время до старта, через 10–15 мин простоя под должен исчезнуть.

Откат: убрать `GPU_AUTOSLEEP_ENABLED` и снова указать `POD_API_BASE` на постоянный под.

## ffmpeg на новых подах
В базовом образе нет `ffmpeg`/`ffprobe` (они жили на диске старого контейнера, и первая же задача падала с `No such file or directory: 'ffmpeg'`).
Статические бинарники лежат на volume в `/workspace/t2v/bin/`; `pod_boot.sh` и сам `t2v.py` добавляют эту папку в `PATH`,
а если их нет — `pod_boot.sh` ставит `apt-get install ffmpeg`. `/health` пода отвечает `503 {"ok":false,"missing":["ffmpeg"]}`,
пока инструмента нет, поэтому бэкенд не считает такой под готовым.
