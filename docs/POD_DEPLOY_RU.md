# Под: кадры для режима «Режиссёр»

Файл для ассистента на поде `4x64rlqm554zsm`. Студия уже шлёт запросы, но сам под отсюда не менять и не перезапускать, пока очередь генерации не пустая. API не останавливать через `pkill`.

Под: `https://4x64rlqm554zsm-19123.proxy.runpod.net`  
Код API: `/workspace/t2v/t2v.py`  
Перезапуск, только если очередь пустая: `bash /workspace/t2v/start_api.sh`

## 1. Что добавить

В `/workspace/t2v/t2v.py` вставь маршрут из репозитория `studio-server/pod/stills_endpoint.py` и вызови `mount_stills(app)` после создания FastAPI-приложения.

Функцию `render_still(prompt, seed, reference, width, height)` подключи к уже стоящему FLUX, не к Wan.

- `reference is None` — первый кадр сцены. Один и тот же `seed` и один и тот же текст сцены.
- `reference` — URL предыдущего кадра. Если на поде есть IP-Adapter или img2img, подай этот кадр как условие. Если их нет, всё равно держи общий `prompt` и `seed`: студия уже повторяет их на каждом кадре.
- Размер кадра: 1280×720.

Контракт:

```http
POST /stills
{"prompt","seed","reference","width":1280,"height":720}
→ {"id":"<job>"}

GET /stills/<id>
→ {"state":"done","url":"https://.../still.png"}
```

Переходы между кадрами не трогай. Их по-прежнему делает существующий маршрут:

```http
POST /generate
{"prompt","seconds":5,"mode":"transform","before":"<url кадра>","after":"<url следующего>"}
```

`mode=transform` — это Wan 2.2 FLF2V. Поведение «было → стало» и обычного фото→видео не менять.

## 2. Как выкатить

1. Убедись, что очередь пода пустая: нет активных `POST /generate`.
2. Сохрани правку в `/workspace/t2v/t2v.py`.
3. Запусти только `bash /workspace/t2v/start_api.sh`.
4. Проверь `GET /stills` не 404 и что `POST /stills` возвращает `id`.
5. На сервисе `video-studio-api` в Render задай `DIRECTOR_ENABLED=1`. Ключи в репозиторий не писать.

Сборка ролика на Render идёт своим ffmpeg из пакета `imageio-ffmpeg`. Системный ffmpeg на инстансе не нужен.

## 3. Улучшение качества

Под уже принимает `POST /postprocess` и `GET /postprocess/{id}`. Апскейл — RealESRGAN x2 до 1080p, плавность — RIFE x2 кадров. Студия вызывает этот маршрут кнопкой «Улучшить качество» и хранит результат отдельным роликом. Код пода не менять. Очередь по-прежнему не трогать через pkill; перезапуск только `bash /workspace/t2v/start_api.sh`, когда очередь пустая.
