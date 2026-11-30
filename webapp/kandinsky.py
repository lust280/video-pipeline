"""Run native Kandinsky transition clips on an isolated Vast rental."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile
import time

from .assemble import RenderError
from .preview import find_ffmpeg
from .soundtrack import add_soundtrack
from .vast import VastClient, VastError

ASSETS = Path(__file__).parent / "workflows" / "kandinsky"
FAMILIES = (("4090", "rtx-4090"), ("A100", "a100-80gb"), ("H100", "h100"))


class KandinskyMemoryError(VastError):
    def __init__(self, rank):
        super().__init__("Kandinsky ran out of GPU memory.")
        self.rank = rank


def check_kandinsky(settings):
    if not settings.vast_key_ok():
        return "Kandinsky requires VAST_API_KEY."
    return None


def _command(argv, deadline, cancelled, on_line, *, source=None, output=None):
    with tempfile.TemporaryFile() as logs:
        with subprocess.Popen(argv, stdin=source or subprocess.DEVNULL,
                              stdout=output or logs, stderr=logs) as process:
            offset = 0
            pending = b""

            def drain(final=False):
                nonlocal offset, pending
                # pread leaves the child's output file position untouched.
                while data := os.pread(logs.fileno(), 64 * 1024, offset):
                    offset += len(data)
                    *lines, pending = (pending + data).split(b"\n")
                    for line in lines:
                        on_line(line.decode(errors="replace").rstrip())
                if final and pending:
                    on_line(pending.decode(errors="replace").rstrip())

            try:
                while process.poll() is None:
                    if cancelled():
                        raise RenderError("cancelled")
                    if time.monotonic() >= deadline:
                        raise VastError("Kandinsky GPU time limit reached.")
                    drain()
                    time.sleep(1)
                drain(final=True)
                return process.returncode
            finally:
                if process.poll() is None:
                    process.kill()


def run_kandinsky(manifest, output, settings, job_id, progress, cancelled, log):
    """Reuse a loaded model across transitions and retry on a larger card on OOM."""
    deadline = time.monotonic() + settings.vast_max_minutes * 60
    minimum_rank = 0
    while True:
        try:
            return _run_rental(manifest, output, settings, job_id, progress, cancelled, log,
                               deadline, minimum_rank)
        except KandinskyMemoryError as error:
            minimum_rank = error.rank + 1
            if minimum_rank >= len(FAMILIES) or deadline - time.monotonic() < 600:
                raise
            log("Trying the next GPU family after an out-of-memory error.")


def _run_rental(manifest, output, settings, job_id, progress, cancelled, log, deadline, minimum_rank):
    client = VastClient(settings.vast_api_key, settings.vast_api_base)
    rental = replace(settings, vast_gpu_names="", vast_min_gpu_ram_gb=23,
                     vast_min_cpu_ram_gb=96, vast_disk_gb=145, vast_keep_instance=False,
                     vast_template_hash="", vast_onstart="bash -c " + shlex.quote((ASSETS / "watchdog.sh").read_text()))
    candidates = []
    for offer in client.search_offers(rental):
        rank = next((i for i, (name, _) in enumerate(FAMILIES) if name in offer["gpu_name"]), None)
        if rank is None or rank < minimum_rank:
            continue
        vram = float(offer.get("gpu_ram") or 0)
        if vram > 1000:
            vram /= 1000
        if rank > 0 and vram < 79:
            continue
        candidates.append((rank, -float(offer.get("inet_down") or 0), offer))
    candidates.sort(key=lambda candidate: candidate[:2])
    if not candidates:
        raise VastError("No compatible Kandinsky offer under the Vast price cap.")

    folder = output.parent
    prompts = [scene["prompt"] for scene in manifest["scenes"]]
    remote = "/workspace/kandinsky-job"
    iid = None
    rented_at = None
    offer = None
    out_of_memory = False
    worker_error = None

    def report(line):
        nonlocal out_of_memory, worker_error
        if line.startswith("KANDINSKY "):
            message = line.removeprefix("KANDINSKY ")
            log(message)
            match = re.fullmatch(r"Generating clip (\d+)/\d+", message)
            fraction = 0.2 + 0.7 * (int(match[1]) - 1) / len(prompts) if match else 0.12
            progress(fraction, message)
        elif re.match(r"^(?:[\w.]+(?:Error|Exception)|error):", line):
            # The worker does not need external account or service credentials.
            worker_error = re.sub(r"https?://\S+", "[URL]", line)[:280]
        if "out of memory" in line.lower():
            out_of_memory = True
            log("Kandinsky reported an out-of-memory error.")

    try:
        for rank, _, candidate in candidates[:5]:
            if cancelled():
                raise RenderError("cancelled")
            try:
                iid = client.create_instance(int(candidate["id"]), rental, f"video-pipeline-{job_id}")
            except VastError:
                continue
            offer = candidate
            rented_at = time.monotonic()
            break
        if iid is None:
            raise VastError("Vast declined the eligible Kandinsky rentals.")
        device = FAMILIES[rank][1]
        log(f"Vast instance {iid}: {offer['gpu_name']} at ${float(offer['dph_total']):.3f}/h")
        progress(0.03, f"Starting {offer['gpu_name']}")
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            key = tmp / "key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
            client._call("POST", f"/instances/{iid}/ssh/", json={"ssh_key": key.with_suffix(".pub").read_text().strip()})
            boot_deadline = min(deadline, time.monotonic() + 480)
            while time.monotonic() < boot_deadline and not cancelled():
                instance = client.instance(iid)
                if instance.get("actual_status") == "running" and instance.get("ssh_host") and instance.get("ssh_port"):
                    ssh = ["ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                           "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={tmp / 'hosts'}",
                           "-p", str(instance["ssh_port"]), "root@" + instance["ssh_host"]]
                    if not _command(ssh + ["true"], boot_deadline, cancelled, lambda _: None):
                        break
                time.sleep(5)
            else:
                if cancelled():
                    raise RenderError("cancelled")
                raise VastError("Kandinsky worker did not accept SSH in time.")

            payload = tmp / "inputs.tar"
            (tmp / "prompts.json").write_text(json.dumps(prompts))
            with tarfile.open(payload, "w") as archive:
                for source in (ASSETS / "worker.sh", ASSETS / "generate.py", tmp / "prompts.json",
                               *(folder / f"reference-{i}.jpg" for i in range(len(prompts) + 1))):
                    archive.add(source, arcname=source.name)
            with payload.open("rb") as source:
                status = _command(ssh + [f"mkdir -p {remote} && tar -xf - -C {remote}"], deadline, cancelled,
                                  lambda _: None, source=source)
            if status:
                raise VastError("Could not send Kandinsky reference frames to the worker.")
            status = _command(ssh + [f"bash {remote}/worker.sh {remote} {shlex.quote(device)}"], deadline,
                              cancelled, report)
            if status and out_of_memory:
                raise KandinskyMemoryError(rank)
            if status:
                if worker_error:
                    log(f"Worker error: {worker_error}")
                raise VastError("Kandinsky worker failed while preparing or rendering the transition.")
            for i in range(len(prompts)):
                with (folder / f"clip-{i}.mp4").open("wb") as target:
                    status = _command(ssh + [f"cat {remote}/clip-{i}.mp4"], deadline, cancelled,
                                      lambda _: None, output=target)
                if status or (folder / f"clip-{i}.mp4").stat().st_size == 0:
                    raise VastError("Could not download a Kandinsky clip.")
    finally:
        if iid is not None:
            client.destroy(iid)
            elapsed = time.monotonic() - rented_at
            log(f"GPU released after {elapsed:.0f}s, estimated rental ${elapsed / 3600 * float(offer['dph_total']):.2f}")

    progress(0.93, "Assembling MP4")
    ffmpeg = find_ffmpeg(settings)
    segments = folder / "kandinsky-concat.txt"
    segments.write_text("".join(f"file 'clip-{i}.mp4'\n" for i in range(len(prompts))))
    silent = folder / "kandinsky-silent.mp4" if len(prompts) > 1 else output
    result = _command(
        [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "1", "-i", str(segments),
         "-an", "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "18",
         "-movflags", "+faststart", str(silent)],
        time.monotonic() + 300, cancelled, lambda _: None,
    )
    if result:
        raise RenderError("Could not assemble the Kandinsky MP4.")
    if silent != output:
        progress(0.97, "Adding soundtrack")
        add_soundtrack(ffmpeg, silent, output, 5 * len(prompts), cancelled)
