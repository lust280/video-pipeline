"""In-process job manager: one worker thread per job, a global concurrency limit, state persisted as JSON."""
from __future__ import annotations

import json
import shutil
import threading
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import requests

from .assemble import RenderError
from .config import Settings, get_settings
from .manifest import ManifestError, load_and_normalize
from .preview import render_preview
from .renovation import transition_plan, reference_frames, renovation_manifest, save_reference_frames
from .kandinsky import check_kandinsky, run_kandinsky
from .vast import VastError, check_config, run_vast

QUEUED, RUNNING, DONE, ERROR, CANCELLED = "queued", "running", "done", "error", "cancelled"
MAX_LOG = 200


@dataclass
class Job:
    id: str
    backend: str
    title: str
    state: str = QUEUED
    progress: float = 0.0
    message: str = "Queued"
    error: str | None = None
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    log: list[str] = field(default_factory=list)
    video: str | None = None  # file name inside the job dir
    duration_s: float | None = None

    def public(self) -> dict:
        d = asdict(self)
        d["video_url"] = f"/api/jobs/{self.id}/video" if self.video else None
        d["download_url"] = f"/api/jobs/{self.id}/video?download=1" if self.video else None
        d["elapsed_s"] = round((self.finished or time.time()) - (self.started or self.created), 1)
        d.pop("video", None)
        return d


class JobManager:
    def __init__(self, settings_fn: Callable[[], Settings] = get_settings):
        self._settings_fn = settings_fn
        self._jobs: dict[str, Job] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._slot = threading.Semaphore(1)  # one render at a time: keeps small Render instances healthy

    # ------------------------------------------------------------------ API
    def create(self, manifest_text: str, backend: str, *, automatic: bool = False) -> Job:
        if backend not in ("preview", "vast"):
            raise ManifestError("backend must be 'preview' or 'vast'.")
        manifest = load_and_normalize(manifest_text)
        if automatic:
            if backend != "vast":
                raise ManifestError("Automatic references require GPU mode.")
            manifest["automatic_references"] = True
            manifest["transition"]["duration_s"] = 0
        return self._create(manifest, backend)

    def create_renovation(self, brief: str, duration: int, frames: list[str]) -> Job:
        return self._create(renovation_manifest(brief, duration), "vast", reference_frames(frames))

    def create_transitions(self, brief: str, frames: list[str], actions: list[str]) -> Job:
        manifest, images = transition_plan(brief, frames, actions)
        return self._create(manifest, "kandinsky", images)

    def _create(self, manifest: dict, backend: str, frames: list[bytes] | None = None) -> Job:
        if backend == "kandinsky":
            err = check_kandinsky(self._settings_fn())
            if err:
                raise VastError(err)
        if backend == "vast":
            err = check_config(self._settings_fn())
            if err:
                raise VastError(err)
        job = Job(id=uuid.uuid4().hex[:12], backend=backend, title=manifest["title"])
        jdir = self.job_dir(job.id)
        jdir.mkdir(parents=True, exist_ok=True)
        try:
            if frames:
                save_reference_frames(jdir, frames)
                manifest["reference_count"] = len(frames)
            (jdir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        except OSError:
            shutil.rmtree(jdir, ignore_errors=True)
            raise
        with self._lock:
            self._jobs[job.id] = job
            self._cancel[job.id] = threading.Event()
        self._save(job)
        self._prune()
        threading.Thread(target=self._run, args=(job, manifest), name=f"job-{job.id}", daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job:
            return job
        f = self.job_dir(job_id) / "job.json"  # survives a worker restart on the same disk
        if f.exists():
            try:
                job = Job(**json.loads(f.read_text()))
                if job.state in (QUEUED, RUNNING):
                    job.state, job.error, job.message = ERROR, "The server restarted while this job was running.", "Interrupted"
                return job
            except Exception:
                return None
        return None

    def add_lost(self, job_id: str, message: str) -> None:
        """Register a job that died with the previous server process, so the UI shows why instead of hanging."""
        if not job_id.isalnum():
            return
        with self._lock:
            if job_id in self._jobs:
                return
            job = Job(id=job_id, backend="vast", title="(interrupted job)", state=ERROR, message="Interrupted",
                      error=message, started=time.time(), finished=time.time())
            job.log.append(f"{time.strftime('%H:%M:%S')} {message}")
            self._jobs[job_id] = job
            self._cancel[job_id] = threading.Event()

    def cancel(self, job_id: str) -> bool:
        ev = self._cancel.get(job_id)
        job = self._jobs.get(job_id)
        if not ev or not job or job.state not in (QUEUED, RUNNING):
            return False
        ev.set()
        job.message = "Cancelling..."
        return True

    def video_path(self, job_id: str) -> Path | None:
        job = self.get(job_id)
        if job and job.video:
            p = self.job_dir(job_id) / job.video
            return p if p.exists() else None
        return None

    def job_dir(self, job_id: str) -> Path:
        if not job_id.isalnum():
            raise ValueError("bad job id")
        return self._settings_fn().output_dir / "jobs" / job_id

    def list(self) -> list[dict]:
        with self._lock:
            jobs = dict(self._jobs)
        root = self._settings_fn().output_dir / "jobs"
        if root.is_dir():
            for directory in root.iterdir():
                if directory.name.isalnum() and directory.name not in jobs:
                    job = self.get(directory.name)
                    if job:
                        jobs[job.id] = job
        return [j.public() for j in sorted(jobs.values(), key=lambda j: -j.created)]

    # ------------------------------------------------------------------ internals
    def _save(self, job: Job) -> None:
        try:
            (self.job_dir(job.id) / "job.json").write_text(json.dumps(asdict(job)), encoding="utf-8")
        except OSError:
            pass

    def _log(self, job: Job, msg: str) -> None:
        job.log.append(f"{time.strftime('%H:%M:%S')} {msg}")
        del job.log[:-MAX_LOG]

    def _run(self, job: Job, manifest: dict) -> None:
        cancel = self._cancel[job.id]
        s = self._settings_fn()

        def progress(frac: float, msg: str) -> None:
            job.progress = round(max(job.progress if job.state == RUNNING else 0.0, min(frac, 1.0)), 4)
            if msg != job.message:
                job.message = msg
                self._log(job, msg)

        with self._slot:  # wait for our turn
            if cancel.is_set():
                job.state, job.message, job.finished = CANCELLED, "Cancelled", time.time()
                self._save(job)
                return
            job.state, job.started, job.message = RUNNING, time.time(), "Starting"
            self._save(job)
            out = self.job_dir(job.id) / "output.mp4"
            stop_ping = threading.Event()
            threading.Thread(target=self._keepalive, args=(s, stop_ping, job), name=f"ping-{job.id}", daemon=True).start()
            try:
                if job.backend == "preview":
                    render_preview(manifest, out, s, progress, cancel.is_set)
                elif job.backend == "kandinsky":
                    run_kandinsky(manifest, out, s, job.id, progress, cancel.is_set, lambda m: self._log(job, m))
                else:
                    run_vast(manifest, out, s, job.id, progress, cancel.is_set, lambda m: self._log(job, m))
                job.video, job.state, job.progress, job.message = "output.mp4", DONE, 1.0, "Done"
                job.duration_s = manifest["brief"]["length_s"]
            except RenderError as e:
                if str(e) == "cancelled" or cancel.is_set():
                    job.state, job.message = CANCELLED, "Cancelled"
                else:
                    job.state, job.error, job.message = ERROR, str(e), "Failed"
            except (VastError, ManifestError) as e:
                job.state, job.error, job.message = ERROR, str(e), "Failed"
            except Exception as e:  # unexpected: keep the traceback in the log, a short message in the UI
                job.state, job.error, job.message = ERROR, f"Unexpected error: {e}", "Failed"
                self._log(job, traceback.format_exc()[-1500:])
            finally:
                stop_ping.set()
                job.finished = time.time()
                self._save(job)

    def _keepalive(self, s: Settings, stop: threading.Event, job: Job) -> None:
        """Render's free plan spins the service down after ~15 min without inbound HTTP traffic, which kills the job
        thread (and its in-memory state) if the browser tab sleeps. While a job runs, request our own public URL
        every few minutes so the platform sees traffic. No-op when KEEPALIVE_URL / RENDER_EXTERNAL_URL is unset."""
        url = s.keepalive_url
        if not url or s.keepalive_interval_s <= 0:
            return
        while not stop.wait(s.keepalive_interval_s):
            try:
                requests.get(url.rstrip("/") + "/healthz", timeout=20, headers={"User-Agent": "video-pipeline-keepalive"})
            except requests.RequestException as e:
                self._log(job, f"keep-alive ping failed: {e}")

    def _prune(self) -> None:
        s = self._settings_fn()
        with self._lock:
            done = sorted((j for j in self._jobs.values() if j.state in (DONE, ERROR, CANCELLED)), key=lambda j: j.created)
            for j in done[: max(0, len(done) - s.max_jobs_kept)]:
                self._jobs.pop(j.id, None)
                self._cancel.pop(j.id, None)
                shutil.rmtree(self.job_dir(j.id), ignore_errors=True)
