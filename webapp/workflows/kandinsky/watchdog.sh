if [ -n "${CONTAINER_API_KEY:-}" ] && [ -n "${CONTAINER_ID:-}" ]; then
  nohup python3 - "${VP_MAX_MINUTES:-90}" >/tmp/kandinsky-watchdog.log 2>&1 <<'PY' &
import os
import sys
import time
import urllib.request

time.sleep(float(sys.argv[1]) * 60 + 60)
url = f"https://console.vast.ai/api/v0/instances/{os.environ['CONTAINER_ID']}/"
request = urllib.request.Request(
    url, method="DELETE",
    headers={"Authorization": "Bearer " + os.environ["CONTAINER_API_KEY"]},
)
for _ in range(5):
    try:
        urllib.request.urlopen(request, timeout=20).close()
        break
    except Exception:
        time.sleep(20)
PY
fi
