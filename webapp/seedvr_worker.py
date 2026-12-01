"""Private access to an existing SeedVR2 ComfyUI worker."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

from .assemble import RenderError
from .comfy import ComfyClient
from .vast import VastClient


@contextmanager
def seedvr_endpoint(settings, cancelled):
    instance_id = os.environ.get("SEEDVR_VAST_INSTANCE_ID")
    if not instance_id or os.environ.get("SEEDVR_COMFYUI_URL"):
        yield None
        return

    try:
        instance_id = int(instance_id)
    except ValueError as exc:
        raise RenderError("SEEDVR_VAST_INSTANCE_ID must be a Vast instance ID.") from exc
    if not settings.vast_key_ok():
        raise RenderError("SeedVR2 SSH routing requires the configured Vast API key.")
    vast = VastClient(settings.vast_api_key, settings.vast_api_base)
    instance = vast.instance(instance_id)
    if instance.get("actual_status") != "running":
        raise RenderError("The existing SeedVR2 instance must be running.")

    ports = instance.get("ports") or {}
    direct = (ports.get("22/tcp") or [{}])[0].get("HostPort")
    endpoints = [(instance.get("public_ipaddr"), direct),
                 (instance.get("ssh_host"), instance.get("ssh_port"))]
    with tempfile.TemporaryDirectory(prefix="seedvr-ssh-") as tmp:
        key = Path(tmp) / "session"
        try:
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                           check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RenderError("The render worker needs OpenSSH to reach SeedVR2.") from exc
        public_key = key.with_suffix(".pub").read_text().strip()
        vast._call("POST", f"/instances/{instance_id}/ssh/", json={"ssh_key": public_key})
        # Vast can take a few seconds to propagate a newly attached SSH key.
        for host, port in endpoints * 6:
            if cancelled():
                raise RenderError("cancelled")
            if not host or not port:
                continue
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                local_port = probe.getsockname()[1]
            command = [
                "ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={Path(tmp)/'hosts'}",
                "-o", "ExitOnForwardFailure=yes", "-p", str(port), "-N",
                "-L", f"127.0.0.1:{local_port}:127.0.0.1:8188", "root@" + host,
            ]
            tunnel = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                url = f"http://127.0.0.1:{local_port}"
                comfy = ComfyClient(url, settings.comfyui_token, settings.comfy_verify_tls)
                for _ in range(7):
                    if cancelled():
                        raise RenderError("cancelled")
                    if tunnel.poll() is not None:
                        break
                    if comfy.ready():
                        yield url
                        return
                    time.sleep(1)
            finally:
                if tunnel.poll() is None:
                    tunnel.terminate()
                    try:
                        tunnel.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        tunnel.kill()
                        tunnel.wait()
            time.sleep(2)
        raise RenderError("Could not reach the existing SeedVR2 worker through SSH.")
