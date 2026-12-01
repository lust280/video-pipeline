#!/usr/bin/env python3
"""Terminate this RunPod pod after N idle minutes.

Idle = no t2v job in a non-terminal state and an empty ComfyUI queue.
A grace period after boot gives the user time to press Generate.

Env:
  GPU_IDLE_MINUTES  default 10
  GPU_IDLE_GRACE_MINUTES  default 15 (from watchdog start)
  GPU_IDLE_STOP     must be "1" to really terminate; anything else = dry run (log only)
  RUNPOD_POD_ID, RUNPOD_API_KEY  injected by RunPod into every pod
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

JOBS_DIR = Path(os.environ.get("T2V_JOBS_DIR", "/workspace/t2v/jobs"))
COMFY = os.environ.get("COMFY_API", "http://127.0.0.1:8188")
TERMINAL = {"done", "failed", "error", "canceled", "cancelled", "deleted"}
STALE_S = 30 * 60  # a "running" job file untouched for 30 min is treated as dead


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


def active_jobs(now: float) -> list[str]:
    busy = []
    if not JOBS_DIR.is_dir():
        return busy
    for path in JOBS_DIR.glob("*.json"):
        try:
            if now - path.stat().st_mtime > STALE_S:
                continue
            data = json.loads(path.read_text())
        except Exception:
            continue
        state = str(data.get("state") or data.get("status") or "").lower()
        if state and state not in TERMINAL:
            busy.append(path.stem)
    return busy


def comfy_busy() -> bool:
    try:
        with urllib.request.urlopen(COMFY + "/queue", timeout=5) as res:
            q = json.load(res)
        return bool(q.get("queue_running") or q.get("queue_pending"))
    except Exception:
        return False  # Comfy down is not "work"


def terminate() -> None:
    pod_id = os.environ.get("RUNPOD_POD_ID", "")
    if not pod_id:
        log("no RUNPOD_POD_ID, cannot terminate")
        return
    cmds = [["runpodctl", "remove", "pod", pod_id], ["runpodctl", "pod", "delete", pod_id]]
    for cmd in cmds:
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            log(f"{' '.join(cmd[:2])} -> rc={out.returncode} {out.stdout.strip()[:200]} {out.stderr.strip()[:200]}")
            if out.returncode == 0:
                return
        except FileNotFoundError:
            continue
    key = os.environ.get("RUNPOD_API_KEY", "")
    if key:
        body = json.dumps({"query": 'mutation { podTerminate(input: {podId: "%s"}) }' % pod_id}).encode()
        req = urllib.request.Request("https://api.runpod.io/graphql", data=body, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=30) as res:
            log("graphql podTerminate -> " + res.read().decode()[:200])


def main() -> None:
    idle_min = float(os.environ.get("GPU_IDLE_MINUTES", "10"))
    grace_min = float(os.environ.get("GPU_IDLE_GRACE_MINUTES", "15"))
    really = os.environ.get("GPU_IDLE_STOP") == "1"
    start = time.time()
    idle_since: float | None = None
    log(f"watchdog start idle={idle_min}m grace={grace_min}m stop={'ON' if really else 'dry-run'}")
    while True:
        now = time.time()
        busy = active_jobs(now)
        if busy or comfy_busy():
            idle_since = None
        elif idle_since is None:
            idle_since = now
        if idle_since is not None and now - start >= grace_min * 60 and now - idle_since >= idle_min * 60:
            if really:
                log(f"idle {int((now - idle_since) / 60)} min -> terminating pod")
                terminate()
                time.sleep(300)
            else:
                log(f"idle {int((now - idle_since) / 60)} min -> would terminate (dry run)")
                idle_since = now
        time.sleep(30)


if __name__ == "__main__":
    main()
