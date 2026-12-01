"""Connect the existing rendering backends to the shared production queue."""
from __future__ import annotations

import base64
from dataclasses import asdict
import logging
import os
import shutil
import threading
import time
import uuid

from .assemble import RenderError
from .comfy import ComfyError
from .jobs import CANCELLED, DONE, ERROR, RUNNING, Job, JobManager
from .preview import render_preview
from .seedvr import restore
from .seedvr_worker import seedvr_endpoint
from .manifest import ManifestError
from .renovation import fixed_camera_manifest, reference_frames, save_reference_frames
from .shared_jobs import SharedJobs
from .shared_video import SharedSeedVRChunks, SharedVideo
from .wan_chat import render_wan
from .vast import VastError, check_config, run_vast

log = logging.getLogger(__name__)


class SharedJobManager(JobManager):
    def __init__(self, queue: SharedJobs, videos: SharedVideo, **kwargs):
        super().__init__(**kwargs)
        self.queue = queue
        self.videos = videos
        self.stopping = threading.Event()
        self.thread = None

    def start(self):
        self.queue.initialise()
        self.thread = threading.Thread(target=self._work, name="shared-video-worker", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _create(self, manifest, backend, frames=None):
        if backend == "vast":
            error = check_config(self._settings_fn())
            if error:
                raise VastError(error)
        job = Job(id=uuid.uuid4().hex[:12], backend=backend, title=manifest["title"])
        payload = {"plan": manifest, "references": [
            base64.b64encode(frame).decode("ascii") for frame in frames or []
        ]}
        self.queue.enqueue(job.id, payload, asdict(job))
        return job

    def create_fixed_camera(self, brief, actions, frames, width):
        manifest = fixed_camera_manifest(brief, actions)
        if width:
            manifest["finish_width"] = width
        labels = tuple(f"Frame {i}" for i in range(1, 6))
        return self._create(manifest, "vast", reference_frames(frames, labels))

    def create_upscale(self, source_id, width, fps):
        source = self.queue.get(source_id)
        if not source or source["state"] != DONE or source["video_key"] != self.videos.key(source_id):
            raise ManifestError("Choose a completed video from your history.")
        title = source["status"]["title"]
        manifest = {"title": f"{title[:100]} · SeedVR2", "source_id": source_id,
                    "width": width, "fps": fps}
        return self._create(manifest, "seedvr")

    @staticmethod
    def _job(row):
        status = dict(row["status"])
        status["state"] = row["state"]
        if row["video_key"]:
            status["video"] = "output.mp4"
        if row["state"] == CANCELLED:
            status["message"] = "Cancelled"
        elif row["cancel_requested"] and row["state"] == RUNNING:
            status["message"] = "Cancelling…"
        elif row["state"] == ERROR and status["message"] != "Failed":
            status["message"] = "Interrupted"
        return Job(**status)

    def get(self, job_id):
        row = self.queue.get(job_id)
        return self._job(row) if row else None

    def list(self):
        return [self._job(row).public() for row in self.queue.list()]

    def delete_completed_videos(self, ids):
        deleted, skipped = [], []
        for job_id in dict.fromkeys(ids):
            with self.queue._connect() as db:
                row = db.execute(
                    "SELECT state, video_key FROM video_studio_jobs WHERE id=%s FOR UPDATE",
                    (job_id,),
                ).fetchone()
                key = self.videos.key(job_id)
                if not row or row["state"] != DONE or row["video_key"] != key:
                    skipped.append(job_id)
                    continue
                self.videos.client.delete_object(Bucket=self.videos.bucket, Key=key)
                db.execute("DELETE FROM video_studio_jobs WHERE id=%s", (job_id,))
                deleted.append(job_id)
        return {"deleted": deleted, "skipped": skipped}

    def cancel(self, job_id):
        return self.queue.cancel(job_id)

    def video_url(self, job_id, download=False):
        row = self.queue.get(job_id)
        if row and row["state"] == DONE and row["video_key"] == self.videos.key(job_id):
            return self.videos.url(job_id, download)
        return None

    def _work(self):
        while not self.stopping.is_set():
            try:
                with self.queue.worker() as worker:
                    if worker:
                        row = worker.claim()
                        if row:
                            self._render(worker, row)
                            continue
            except Exception:
                log.exception("Shared video worker failed")
            self.stopping.wait(2)

    def _render(self, worker, row):
        job = Job(**row["status"])
        job.state, job.started, job.message = RUNNING, time.time(), "Starting"
        manifest = row["manifest"]["plan"]
        folder = self.job_dir(job.id)
        output = folder / "output.mp4"
        video_key = None
        stop_requested = False
        last_check = 0.0

        def publish(force=False):
            nonlocal last_check, stop_requested
            now = time.monotonic()
            if force or now - last_check >= 1:
                last_check = now
                stop_requested = worker.progress(job.id, asdict(job))
            return self.stopping.is_set() or stop_requested

        def progress(fraction, message):
            job.progress = max(job.progress, min(1, fraction))
            if job.message != message:
                job.message = message
                self._log(job, message)
            if publish():
                raise RenderError("cancelled")

        try:
            if publish(True):
                raise RenderError("cancelled")
            folder.mkdir(parents=True, exist_ok=True)
            frames = row["manifest"]["references"]
            if frames:
                save_reference_frames(folder, [base64.b64decode(frame) for frame in frames])
                manifest["reference_count"] = len(frames)
            settings = self._settings_fn()
            if job.backend == "seedvr":
                source = folder / "source.mp4"
                self.videos.client.download_file(self.videos.bucket,
                                                 self.videos.key(manifest["source_id"]), str(source))
                with seedvr_endpoint(settings, publish) as endpoint:
                    job.duration_s = restore(source, output, settings, job.id, manifest["width"],
                                             manifest["fps"], progress, publish,
                                             storage=SharedSeedVRChunks(self.videos), endpoint=endpoint)
            elif job.backend == "wan":
                render_wan(manifest, output, settings, job.id, progress, publish)
            elif job.backend == "preview":
                render_preview(manifest, output, settings, progress, publish)
            else:
                width = manifest.get("finish_width")
                if width:
                    base = folder / "generated.mp4"
                    started = time.monotonic()
                    run_vast(manifest, base, settings, job.id, lambda p, m: progress(p * .55, m),
                             publish, lambda message: self._log(job, message))
                    self._log(job, f"LTX generation and assembly: {time.monotonic() - started:.1f} s")
                    started = time.monotonic()
                    with seedvr_endpoint(settings, publish) as endpoint:
                        job.duration_s = restore(base, output, settings, job.id, width, 24,
                                                 lambda p, m: progress(.55 + .44 * p, m), publish,
                                                 storage=SharedSeedVRChunks(self.videos),
                                                 chunk_size=25, overlap=8, endpoint=endpoint)
                    self._log(job, f"SeedVR2 and export: {time.monotonic() - started:.1f} s")
                else:
                    run_vast(manifest, output, settings, job.id, progress, publish,
                             lambda message: self._log(job, message))
            if publish(True):
                raise RenderError("cancelled")
            job.message = "Saving MP4"
            publish(True)
            video_key = self.videos.save(job.id, output)
            job.state, job.message, job.progress = DONE, "Done", 1.0
            if job.backend == "wan":
                job.duration_s = manifest["duration"]
            elif job.backend != "seedvr" and not manifest.get("finish_width"):
                job.duration_s = manifest["brief"]["length_s"]
        except Exception as exc:
            if self.stopping.is_set():
                job.state, job.message, job.error = ERROR, "Interrupted", "The render worker shut down."
            elif stop_requested or str(exc) == "cancelled":
                job.state, job.message = CANCELLED, "Cancelled"
            else:
                job.state, job.message = ERROR, "Failed"
                job.error = str(exc) if isinstance(exc, (RenderError, VastError, ComfyError)) else "The video job failed on the server."
                log.exception("Video job %s failed", job.id)
        job.finished = time.time()
        worker.finish(job.id, job.state, asdict(job), video_key)
        if job.state == DONE or (job.backend != "seedvr" and not manifest.get("finish_width")):
            shutil.rmtree(folder, ignore_errors=True)


def create_job_manager():
    dsn = os.environ.get("VIDEO_DATABASE_URL")
    if not dsn:
        return JobManager()
    return SharedJobManager(SharedJobs(dsn), SharedVideo(
        os.environ["R2_ENDPOINT"], os.environ["R2_BUCKET"],
        os.environ["R2_ACCESS_KEY_ID"], os.environ["R2_SECRET_ACCESS_KEY"],
    ))
