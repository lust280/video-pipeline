"""Copy finished Video Studio jobs between data directories without overwriting them."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import re
import shutil
import tempfile
from zipfile import ZIP_STORED, ZipFile

from .config import get_settings
from .jobs import CANCELLED, DONE, ERROR, Job

FILE_NAME = re.compile(r"job\.json|manifest\.json|output\.mp4|reference-[0-9]+\.jpg")
JOB_ID = re.compile(r"[A-Za-z0-9]{1,64}")


def validate_job(directory: Path) -> None:
    job = Job(**json.loads((directory / "job.json").read_text()))
    if job.id != directory.name or job.state not in (DONE, ERROR, CANCELLED):
        raise ValueError(f"Job {directory.name} is active or has inconsistent metadata.")
    if job.video and (job.video != "output.mp4" or not (directory / job.video).is_file()):
        raise ValueError(f"Job {directory.name} points to an unavailable MP4.")
    if job.state == DONE and not job.video:
        raise ValueError(f"Completed job {directory.name} has no video.")


def export_jobs(data: Path, archive: Path) -> int:
    jobs = sorted(path for path in (data / "jobs").iterdir() if path.is_dir())
    if not jobs:
        raise ValueError("No jobs found in the source directory.")
    for directory in jobs:
        if directory.is_symlink() or not JOB_ID.fullmatch(directory.name):
            raise ValueError(f"Unexpected job directory: {directory.name}")
        validate_job(directory)
    with ExitStack() as cleanup:
        # Create privately and publish only after closing the complete archive.
        temporary = tempfile.NamedTemporaryFile(dir=archive.parent, delete=False)
        path = Path(temporary.name)
        temporary.close()
        cleanup.callback(path.unlink, missing_ok=True)
        with ZipFile(path, "w", compression=ZIP_STORED) as bundle:
            for directory in jobs:
                for file in sorted(directory.iterdir()):
                    if FILE_NAME.fullmatch(file.name):
                        if not file.is_file() or file.is_symlink():
                            raise ValueError(f"Unexpected job file: {file.name}")
                        bundle.write(file, f"{directory.name}/{file.name}")
        # A hard link fails if the destination already exists; never overwrite a backup.
        archive.hardlink_to(path)
    return len(jobs)


def restore_jobs(archive: Path, data: Path) -> int:
    destination = data / "jobs"
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination) as scratch, ZipFile(archive) as bundle:
        root = Path(scratch)
        seen = set()
        for item in bundle.infolist():
            parts = item.filename.split("/")
            if (len(parts) != 2 or not JOB_ID.fullmatch(parts[0]) or not FILE_NAME.fullmatch(parts[1])
                    or item.filename in seen):
                raise ValueError(f"Invalid archive entry: {item.filename}")
            seen.add(item.filename)
            path = root / parts[0] / parts[1]
            path.parent.mkdir(exist_ok=True)
            # Read through ZipFile so it checks the integrity checksum.
            with bundle.open(item) as source, path.open("xb") as target:
                shutil.copyfileobj(source, target)
        restored = sorted(root.iterdir())
        if not restored:
            raise ValueError("The archive contains no jobs.")
        for directory in restored:
            validate_job(directory)
            target = destination / directory.name
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Job {directory.name} already exists.")
        for directory in restored:
            directory.rename(destination / directory.name)
    return len(restored)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("export", "restore"))
    parser.add_argument("archive", type=Path)
    parser.add_argument("--data", type=Path, default=get_settings().output_dir)
    args = parser.parse_args()
    count = export_jobs(args.data, args.archive) if args.operation == "export" else restore_jobs(args.archive, args.data)
    print(f"{args.operation}: {count} jobs")


if __name__ == "__main__":
    main()
