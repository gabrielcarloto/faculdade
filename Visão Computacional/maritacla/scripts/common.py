"""Utilidades compartilhadas: manifesto CSV."""

import csv
import fcntl
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
DATASET_DIR = PROJECT_DIR / "dataset"
MANIFEST = DATASET_DIR / "manifest.csv"
MANIFEST_FIELDS = [
    "taxon_id", "class_id", "taxon_name", "taxon_slug",
    "observation_uuid", "observation_id", "photo_id", "photo_url",
    "download_url", "downloaded_filename", "license", "attribution",
    "author", "raw_path", "sha256", "sha256_clahe",
    "sha256_aug", "split", "status", "confidence",
    "bbox_xyxy", "image_width", "image_height", "transform_seed",
    "transformations", "preview_source", "staging_path", "error",
    "crop_boxes",
]


@contextmanager
def manifest_lock(path: Path):
    """Lock a manifest through its persistent sibling .lock file; never unlink the lockfile."""
    manifest_path = Path(path).expanduser().resolve()
    lock_path = manifest_path.with_name(f"{manifest_path.name}.lock")
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def read_manifest(path: Path = MANIFEST) -> list[dict[str, str]]:
    """Linhas do manifesto; arquivo ausente vira lista vazia."""
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as source:
        return list(csv.DictReader(source))


def write_manifest(path: Path, rows, fieldnames=None) -> None:
    """Reescreve o manifesto preservando as colunas que já existiam."""
    entries = [dict(row) for row in rows]
    header = _union_header(_existing_header(path) or list(fieldnames or MANIFEST_FIELDS), entries)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            writer = csv.DictWriter(temporary, fieldnames=header)
            writer.writeheader()
            writer.writerows(_row(entry, header) for entry in entries)
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _existing_header(path: Path) -> list[str]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open(newline="", encoding="utf-8") as source:
        return next(csv.reader(source), [])


def _union_header(header: list[str], rows) -> list[str]:
    fields = list(header)
    for field in [*MANIFEST_FIELDS, *(key for row in rows for key in row)]:
        if field not in fields:
            fields.append(field)
    return fields


def _row(entry, header: list[str]) -> dict[str, str]:
    return {field: "" if entry.get(field) is None else str(entry.get(field)) for field in header}
