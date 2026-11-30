"""Private S3-compatible storage for finished videos shared by Render instances."""
from __future__ import annotations

from pathlib import Path
import re

import boto3
from botocore.config import Config


class SharedVideo:
    def __init__(self, endpoint: str, bucket: str, access_key: str, secret_key: str):
        self.bucket = bucket
        self.client = boto3.client(
            "s3", endpoint_url=endpoint, region_name="auto",
            aws_access_key_id=access_key, aws_secret_access_key=secret_key,
            config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=40),
        )

    @staticmethod
    def key(job_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", job_id):
            raise ValueError("Invalid job id")
        return f"video-studio/jobs/{job_id}/output.mp4"

    def save(self, job_id: str, source: Path) -> str:
        key = self.key(job_id)
        self.client.upload_file(str(source), self.bucket, key, ExtraArgs={"ContentType": "video/mp4"})
        return key

    def url(self, job_id: str, download: bool = False) -> str:
        params = {"Bucket": self.bucket, "Key": self.key(job_id), "ResponseContentType": "video/mp4"}
        if download:
            params["ResponseContentDisposition"] = f'attachment; filename="video-pipeline-{job_id}.mp4"'
        return self.client.generate_presigned_url("get_object", Params=params, ExpiresIn=900)


class SharedSeedVRChunks:
    """Persist validated lossless checkpoints under a content-addressed plan."""

    def __init__(self, videos: SharedVideo):
        self.videos = videos

    @staticmethod
    def key(plan_id, index):
        return f"video-studio/seedvr-checkpoints/{plan_id}/{index}.mkv"

    def load(self, plan_id, index, destination):
        from botocore.exceptions import ClientError

        try:
            self.videos.client.download_file(self.videos.bucket, self.key(plan_id, index), str(destination))
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        return True

    def save(self, plan_id, index, source):
        self.videos.client.upload_file(str(source), self.videos.bucket, self.key(plan_id, index),
                                       ExtraArgs={"ContentType": "video/x-matroska"})
