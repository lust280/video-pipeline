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
5. Готовые видео (финал, все сцены, первый кадр, постер) сразу после готовности копируются на постоянный диск бэкенда
   (`MEDIA_DIR`, диск Render) и дальше отдаются только оттуда — под для просмотра не нужен.
   Уже готовые старые ролики докачиваются в фоне при старте и каждые 30 минут, пока под доступен.
   S3 API RunPod (`RUNPOD_S3_*`) — необязательный запасной путь.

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
2. Диск для видео: перевести `video-studio-api` на Starter ($7/мес) и подключить Render Disk 10 ГБ ($2.50/мес)
   с mount path `/var/data`, затем `MEDIA_DIR=/var/data/media`. Дождаться, пока все старые ролики скопируются
   (`archived_at` в таблице videos), и только потом включать автосон. S3-ключ RunPod — по желанию.
3. В Render (`video-studio-api`) задать: `RUNPOD_API_KEY`, `RUNPOD_NETWORK_VOLUME_ID`, `RUNPOD_S3_ACCESS_KEY`,
   `RUNPOD_S3_SECRET_KEY` (необязательно), при желании `RUNPOD_SSH_PUBLIC_KEY`. `GPU_AUTOSLEEP_ENABLED` пока пустой.
4. Смерджить PR, дождаться деплоя.
5. Удалить старый под `4x64rlqm554zsm` (volume остаётся), затем `GPU_AUTOSLEEP_ENABLED=1`.
6. Тест: нажать «Сгенерировать» на 5 с, замерить время до старта, через 10–15 мин простоя под должен исчезнуть.

Откат: убрать `GPU_AUTOSLEEP_ENABLED` и снова указать `POD_API_BASE` на постоянный под.
