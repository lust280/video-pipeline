# studio-storage

Owns the Video Studio media disk so the API (`studio-server/`, no disk) can deploy with zero downtime.
Private Render service, see `render.yaml`. Auth: `Authorization: Bearer $STORAGE_TOKEN` on everything but `/health`.

API: `PUT|GET|HEAD /files/<job>/<name>` (GET/HEAD support Range), `GET /files/<job>`, `DELETE /files/<job>`, `GET /jobs`, `GET /usage`.
The API uses it when `STORAGE_URL` (e.g. `http://video-studio-storage:10000`) and `STORAGE_TOKEN` are set.
