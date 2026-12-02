"""Finished videos kept off the GPU pod: Cloudflare R2 and/or a local disk.

When a job is done the backend copies the final video, every scene part, the first
frame and the poster from the GPU pod and serves them from there. The pod is only a
fallback, so users can watch their videos while the GPU sleeps, and the copy doubles
as a backup.

* R2 (preferred, no paid disk): set R2_ACCOUNT_ID (or R2_ENDPOINT), R2_ACCESS_KEY_ID,
  R2_SECRET_ACCESS_KEY, R2_BUCKET. Objects go under the "video/<job_id>/" prefix, so
  they never collide with other apps sharing the bucket. Keep the bucket private.
* Disk (optional): set MEDIA_DIR to a persistent mount.

With neither set everything behaves as before (media proxied from the pod).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

log = logging.getLogger("media_store")

JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
MAX_PARTS = 48
MIN_FREE_BYTES = 200 * 1024 * 1024

# kind requested by /api/media -> (file on our disk, path on the pod API)
FIXED = {
    "video": ("final.mp4", "video.mp4"),
    "download": ("final.mp4", "download.mp4"),
    "poster": ("poster.jpg", "poster.jpg"),
    "image": ("first_frame.png", "image.png"),
}
# «Разбор → Сборка» stills: still-1.jpg … still-6.jpg next to the parts.
STILL_KIND = r"still-[1-9]"
MAX_STILLS = 9
CONTENT_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".png": "image/png"}


def media_dir() -> Path | None:
    raw = os.environ.get("MEDIA_DIR", "").strip()
    return Path(raw) if raw else None


def enabled() -> bool:
    return media_dir() is not None


def job_dir(job_id: str) -> Path | None:
    root = media_dir()
    if not root or not JOB_ID_RE.match(job_id or "") or job_id in {".", ".."}:
        return None
    return root / job_id


def local_file(job_id: str, kind: str) -> Path | None:
    """Path of a stored file for /api/media kinds ('video', 'poster', ...) or 'part-N'."""
    folder = job_dir(job_id)
    if not folder:
        return None
    if kind in FIXED:
        name = FIXED[kind][0]
    elif re.fullmatch(r"part-[1-9][0-9]?", kind):
        name = kind + ".mp4"
    elif re.fullmatch(STILL_KIND, kind):
        name = kind + ".jpg"
    else:
        return None
    path = folder / name
    return path if path.is_file() and path.stat().st_size > 0 else None


def content_type(path: Path) -> str:
    return CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def manifest(job_id: str) -> dict | None:
    folder = job_dir(job_id)
    if not folder:
        return None
    try:
        return json.loads((folder / "manifest.json").read_text())
    except (OSError, ValueError):
        return None


def remove(job_id: str) -> None:
    folder = job_dir(job_id)
    if folder and folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


def usage() -> dict:
    root = media_dir()
    if not root:
        return {"enabled": False}
    root.mkdir(parents=True, exist_ok=True)
    total, used, free = shutil.disk_usage(root)
    jobs = [p for p in root.iterdir() if (p / "manifest.json").is_file()]
    return {"enabled": True, "jobs": len(jobs), "totalBytes": total, "usedBytes": used, "freeBytes": free}


R2_PREFIX = "video"
R2_FILES = ("final.mp4", "poster.jpg", "first_frame.png")


def r2_prefix(job_id: str) -> str:
    return f"{R2_PREFIX}/{job_id}/"


class R2Store:
    """Thin S3-compatible (SigV4) wrapper for Cloudflare R2. Blocking; call it in a thread."""

    def __init__(self, *, endpoint: str, access_key: str, secret_key: str, bucket: str,
                 public_base: str = "", client: Any = None) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.bucket = bucket
        self.public_base = public_base.rstrip("/")
        self._client = client
        self._creds = (access_key, secret_key)

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint,
                aws_access_key_id=self._creds[0],
                aws_secret_access_key=self._creds[1],
                region_name="auto",
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                              retries={"max_attempts": 4, "mode": "standard"}),
            )
        return self._client

    def head_size(self, key: str) -> int | None:
        try:
            return int(self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"])
        except Exception as exc:  # botocore ClientError 404 / NoSuchKey
            code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise

    def upload_file(self, path: Path, key: str, content_type: str) -> None:
        self.client.upload_file(str(path), self.bucket, key, ExtraArgs={"ContentType": content_type})

    def put_json(self, key: str, data: dict) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=json.dumps(data).encode(),
                               ContentType="application/json")

    def get_json(self, key: str) -> dict | None:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
            return json.loads(body)
        except Exception:
            return None

    def presign(self, key: str, *, content_type: str | None = None, disposition: str | None = None,
                expires: int = 900) -> str:
        if self.public_base:
            return f"{self.public_base}/{key}"
        params: dict[str, str] = {"Bucket": self.bucket, "Key": key}
        if content_type:
            params["ResponseContentType"] = content_type
        if disposition:
            params["ResponseContentDisposition"] = disposition
        return self.client.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)

    def delete_prefix(self, prefix: str) -> int:
        removed = 0
        token = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = self.client.list_objects_v2(**kwargs)
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})
                removed += len(keys)
            if not page.get("IsTruncated"):
                return removed
            token = page.get("NextContinuationToken")

    def prefix_bytes(self, prefix: str) -> int:
        total = 0
        token = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = self.client.list_objects_v2(**kwargs)
            total += sum(int(o.get("Size") or 0) for o in page.get("Contents", []))
            if not page.get("IsTruncated"):
                return total
            token = page.get("NextContinuationToken")


_r2_cache: tuple[tuple, R2Store | None] | None = None


def r2_store() -> R2Store | None:
    """R2 backend from the environment, or None when not (fully) configured."""
    global _r2_cache
    env = tuple(os.environ.get(k, "").strip() for k in (
        "R2_ACCOUNT_ID", "R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_BASE"))
    if _r2_cache and _r2_cache[0] == env:
        return _r2_cache[1]
    account, endpoint, key, secret, bucket, public = env
    endpoint = endpoint or (f"https://{account}.r2.cloudflarestorage.com" if account else "")
    store = R2Store(endpoint=endpoint, access_key=key, secret_key=secret, bucket=bucket, public_base=public) \
        if endpoint and key and secret and bucket else None
    _r2_cache = (env, store)
    return store


def r2_enabled() -> bool:
    return r2_store() is not None


def storage_enabled() -> bool:
    return enabled() or r2_enabled() or remote_enabled()


# ---- the storage service (studio-storage/, owns the disk; private network) ----------

def remote_base() -> str:
    return os.environ.get("STORAGE_URL", "").strip().rstrip("/")


def remote_enabled() -> bool:
    return bool(remote_base() and os.environ.get("STORAGE_TOKEN", "").strip())


def remote_headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + os.environ.get("STORAGE_TOKEN", "").strip()}


def remote_name(kind: str) -> str | None:
    """File name on the storage service for an /api/media kind or 'part-N'."""
    if kind in FIXED:
        return FIXED[kind][0]
    if re.fullmatch(r"part-[1-9][0-9]?", kind):
        return kind + ".mp4"
    if re.fullmatch(STILL_KIND, kind):
        return kind + ".jpg"
    return None


def remote_url(job_id: str, name: str) -> str | None:
    if not remote_enabled() or not JOB_ID_RE.match(job_id or "") or job_id in {".", ".."}:
        return None
    return f"{remote_base()}/files/{job_id}/{name}"


def _remote_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0, write=300.0), transport=transport,
                             headers=remote_headers())


async def remote_manifest(job_id: str, client: httpx.AsyncClient | None = None) -> dict | None:
    url = remote_url(job_id, "manifest.json")
    if not url:
        return None
    own = client is None
    client = client or _remote_client()
    try:
        res = await client.get(url)
        if res.status_code != 200:
            return None
        data = res.json()
        return data if isinstance(data, dict) and data.get("complete") else None
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if own:
            await client.aclose()


async def remote_size(client: httpx.AsyncClient, job_id: str, name: str) -> int | None:
    res = await client.head(remote_url(job_id, name))
    if res.status_code == 404:
        return None
    res.raise_for_status()
    return int(res.headers.get("content-length") or 0)


async def remote_put(client: httpx.AsyncClient, job_id: str, name: str, path: Path) -> None:
    size = path.stat().st_size

    async def body():
        with path.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                yield chunk

    res = await client.put(remote_url(job_id, name), content=body(),
                           headers={"Content-Length": str(size), "Content-Type": content_type(path)})
    res.raise_for_status()


async def remote_put_json(client: httpx.AsyncClient, job_id: str, name: str, data: dict) -> None:
    res = await client.put(remote_url(job_id, name), content=json.dumps(data).encode(),
                           headers={"Content-Type": "application/json"})
    res.raise_for_status()


async def remote_remove(job_id: str) -> None:
    folder = remote_url(job_id, "x")
    if not folder:
        return
    try:
        async with _remote_client() as client:
            await client.delete(folder.rsplit("/", 1)[0])
    except httpx.HTTPError:
        pass  # orphaned files are harmless; the DB row is gone


async def remote_get_json(path: str) -> dict | None:
    if not remote_enabled():
        return None
    try:
        async with _remote_client() as client:
            res = await client.get(remote_base() + path, timeout=10.0)
            return res.json() if res.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


def r2_key(job_id: str, kind: str) -> str | None:
    """Object key for an /api/media kind ('video', 'poster', ...) or 'part-N'."""
    if not JOB_ID_RE.match(job_id or "") or job_id in {".", ".."}:
        return None
    if kind in FIXED:
        return r2_prefix(job_id) + FIXED[kind][0]
    if re.fullmatch(r"part-[1-9][0-9]?", kind):
        return r2_prefix(job_id) + kind + ".mp4"
    if re.fullmatch(STILL_KIND, kind):
        return r2_prefix(job_id) + kind + ".jpg"
    return None


def r2_max_video_bytes() -> int:
    """Soft cap for everything under video/ (free tier is 10 GB for the whole bucket)."""
    try:
        return int(float(os.environ.get("R2_MAX_VIDEO_GB", "8")) * 1024 ** 3)
    except ValueError:
        return 8 * 1024 ** 3


UrlFor = Callable[[str], Awaitable[str | None]]

# R2 uploads run in worker threads. Cancelling the archive task does not stop a thread
# that is already inside upload_file or put_json, so delete waits on these handles.
_r2_writes: dict[str, set[asyncio.Future]] = {}


def _track_write(job_id: str, work: asyncio.Future) -> None:
    bucket = _r2_writes.setdefault(job_id, set())
    bucket.add(work)

    def _done(done: asyncio.Future) -> None:
        current = _r2_writes.get(job_id)
        if not current:
            return
        current.discard(done)
        if not current:
            _r2_writes.pop(job_id, None)

    work.add_done_callback(_done)


async def _r2_write(job_id: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Run a mutating R2 call. Cancellation does not abandon the thread."""
    work = asyncio.create_task(asyncio.to_thread(fn, *args))
    _track_write(job_id, work)
    return await asyncio.shield(work)


async def wait_writes(job_id: str) -> None:
    """Block until this job's in-flight R2 uploads finish, including after cancel."""
    pending = [item for item in _r2_writes.get(job_id, ()) if not item.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _download(client: httpx.AsyncClient, url: str, dest: Path) -> bool:
    tmp = dest.with_name(dest.name + ".part")
    async with client.stream("GET", url) as res:
        if res.status_code == 404:
            return False
        res.raise_for_status()
        expected = int(res.headers.get("content-length") or 0)
        free = shutil.disk_usage(dest.parent).free
        if free - expected < MIN_FREE_BYTES:
            raise OSError(f"disk almost full ({free} bytes free)")
        size = 0
        with tmp.open("wb") as fh:
            async for chunk in res.aiter_bytes(1024 * 1024):
                fh.write(chunk)
                size += len(chunk)
    if expected and size != expected:
        tmp.unlink(missing_ok=True)
        raise OSError(f"short download {size}/{expected}")
    if size == 0:
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, dest)
    return True


async def archive_job(
    job_id: str,
    url_for: UrlFor,
    *,
    parts: int | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    r2: R2Store | None = None,
    cancelled: Callable[[], bool] | None = None,
    remote_transport: httpx.AsyncBaseTransport | None = None,
    stills: int = 0,
) -> dict | None:
    """Copy a finished job's media from the pod to R2 and/or MEDIA_DIR. Idempotent.

    Returns {"disk": bool, "r2": bool, "parts": n, "bytes": n, ...} when everything configured
    is stored, else None (final video not ready, pod unreachable, quota, errors).
    url_for(pod_path) returns a full URL for a pod path like '/media/<id>/video.mp4',
    or None when the pod is unreachable.
    """
    r2 = r2 if r2 is not None else r2_store()
    use_disk = enabled()
    use_remote = remote_enabled()
    if not (use_disk or r2 or use_remote) or not JOB_ID_RE.match(job_id or "") or job_id in {".", ".."}:
        return None
    local_manifest = manifest(job_id) if use_disk else None
    disk_done = bool(use_disk and (local_manifest or {}).get("complete"))
    remote = _remote_client(remote_transport) if use_remote else None
    try:
        remote_done = await remote_manifest(job_id, remote) if remote else None
        return await _archive(job_id, url_for, parts=parts, transport=transport, r2=r2, cancelled=cancelled,
                              use_disk=use_disk, disk_done=disk_done, local_manifest=local_manifest,
                              remote=remote, remote_done=remote_done, stills=stills)
    finally:
        if remote:
            await remote.aclose()


async def _archive(job_id, url_for, *, parts, transport, r2, cancelled, use_disk, disk_done, local_manifest,
                   remote, remote_done, stills=0) -> dict | None:
    use_remote = remote is not None
    r2_done = None
    if r2:
        r2_done = await asyncio.to_thread(r2.get_json, r2_prefix(job_id) + "manifest.json")
        if r2_done and not r2_done.get("complete"):
            r2_done = None
    if (not use_disk or disk_done) and (not r2 or r2_done) and (not use_remote or remote_done):
        base = dict(remote_done or r2_done or local_manifest or {})
        base.update({"disk": use_disk, "r2": bool(r2), "remote": use_remote})
        return base
    if r2 and not r2_done:
        used = await asyncio.to_thread(r2.prefix_bytes, R2_PREFIX + "/")
        if used >= r2_max_video_bytes():
            log.warning("R2 video prefix is %s bytes, over R2_MAX_VIDEO_GB; not archiving %s", used, job_id)
            return None
    temp: Path | None = None
    if use_disk:
        folder = job_dir(job_id)
        folder.mkdir(parents=True, exist_ok=True)
    else:
        temp = Path(tempfile.mkdtemp(prefix="vs-archive-"))
        folder = temp
    files: dict[str, int] = {}
    count = 0
    still_count = 0

    def stopped() -> bool:
        return bool(cancelled and cancelled())

    async def stage(name: str, pod_name: str, *, required: bool) -> bool:
        if stopped():
            raise _Dropped()
        dest = folder / name
        if use_remote and not use_disk and not dest.is_file():
            # Resuming: files on the storage service are written atomically, so one that exists is whole.
            have = await remote_size(remote, job_id, name)
            if have:
                files[name] = have
                return True
        if disk_done and not dest.is_file():
            # The local copy is complete; a file it lacks never existed (e.g. no poster).
            if required:
                raise _NotReady()
            return False
        if not dest.is_file():
            # A complete R2 copy is the better source: the pod may be asleep or already replaced.
            # This is how videos move from R2 to the disk when R2 is switched off later.
            fetched = False
            if r2 and r2_done and (use_disk or use_remote):
                try:
                    key = r2_prefix(job_id) + name
                    if await asyncio.to_thread(r2.head_size, key) is not None:
                        fetched = await _download(client, r2.presign(key, expires=600), dest)
                except Exception as exc:
                    log.warning("copy %s from R2 failed, trying the pod: %s", name, exc)
            if not fetched:
                url = await url_for(f"/media/{job_id}/{pod_name}")
                if not url:
                    raise _PodUnavailable()
                if not await _download(client, url, dest):
                    if required:
                        raise _NotReady()
                    return False
        size = dest.stat().st_size
        if stopped():
            raise _Dropped()
        if r2 and not r2_done:
            key = r2_prefix(job_id) + name
            if await asyncio.to_thread(r2.head_size, key) != size:
                await _r2_write(job_id, r2.upload_file, dest, key, content_type(dest))
        if use_remote and not remote_done:
            if await remote_size(remote, job_id, name) != size:
                await remote_put(remote, job_id, name, dest)
        files[name] = size
        if temp is not None:
            dest.unlink(missing_ok=True)
        return True

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=True, transport=transport) as client:
            seen = set()
            for kind, (name, pod_name) in FIXED.items():
                if name in seen:
                    continue
                seen.add(name)
                await stage(name, pod_name, required=name == "final.mp4")
            limit = parts
            if limit is None and disk_done and isinstance(local_manifest.get("parts"), int):
                limit = local_manifest["parts"]  # moving a job from our old disk: it knows the part count
            if limit is None and r2_done and (use_disk or use_remote) and isinstance(r2_done.get("parts"), int):
                limit = r2_done["parts"]  # the R2 copy says how many parts exist; don't ask a pod that may be gone
            for number in range(1, min(MAX_PARTS if limit is None else limit, MAX_PARTS) + 1):
                if not await stage(f"part-{number}.mp4", f"part-{number}.mp4", required=False):
                    break
                count = number
            for number in range(1, min(int(stills or 0), MAX_STILLS) + 1):
                if not await stage(f"still-{number}.jpg", f"still-{number}.jpg", required=False):
                    break
                still_count = number
    except (_PodUnavailable, _NotReady, _Dropped):
        return None
    except httpx.HTTPError as exc:
        log.warning("archive %s: storage service error: %s", job_id, exc)
        return None
    finally:
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
    if stopped():
        return None
    data = {
        "id": job_id,
        "complete": True,
        "parts": count,
        "stills": still_count,
        "files": files,
        "bytes": sum(files.values()),
        "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "disk": use_disk,
        "r2": bool(r2),
        "remote": use_remote,
    }
    if use_disk and not disk_done:
        tmp = job_dir(job_id) / "manifest.json.part"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, job_dir(job_id) / "manifest.json")
    if r2 and not r2_done:
        # Written last: its presence means every object above is already uploaded.
        await _r2_write(job_id, r2.put_json, r2_prefix(job_id) + "manifest.json", data)
    if use_remote and not remote_done:
        try:
            await remote_put_json(remote, job_id, "manifest.json", data)  # last, same rule
        except httpx.HTTPError as exc:
            log.warning("archive %s: manifest upload failed: %s", job_id, exc)
            return None
    return data


class _PodUnavailable(Exception):
    pass


class _NotReady(Exception):
    pass


class _Dropped(Exception):
    """The video was deleted while this copy was still running."""


class Archiver:
    """Runs archive_job in the background, one task per job."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._finished: set[str] = set()
        self._dropped: set[str] = set()

    def schedule(self, job_id: str, url_for: UrlFor, *, parts: int | None = None,
                 on_done: Callable[[str, dict], None] | None = None, stills: int = 0) -> None:
        if not storage_enabled() or job_id in self._dropped or job_id in self._tasks or job_id in self._finished:
            return

        async def run() -> None:
            try:
                extra = {"stills": stills} if stills else {}
                result = await archive_job(
                    job_id, url_for, parts=parts, cancelled=lambda: job_id in self._dropped, **extra,
                )
                if result and job_id not in self._dropped:
                    self._finished.add(job_id)
                    if on_done:
                        on_done(job_id, result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep serving from the pod; retry on next status/video call
                log.warning("archive %s failed: %s", job_id, exc)
            finally:
                self._tasks.pop(job_id, None)

        self._tasks[job_id] = asyncio.ensure_future(run())

    def forget(self, job_id: str) -> asyncio.Task | None:
        """Stop a copy that is still running and never treat this job as archived again."""
        self._dropped.add(job_id)
        self._finished.discard(job_id)
        task = self._tasks.get(job_id)
        if task and not task.done():
            task.cancel()
        return task

    async def wait(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)


archiver = Archiver()
