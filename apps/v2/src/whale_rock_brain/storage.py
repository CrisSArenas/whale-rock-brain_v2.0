"""Snapshot persistence with a pluggable backend.

Each ticker gets one object at ``{TICKER}.json``:

* ``STORAGE_BACKEND=local`` (default) — a file under ``data/snapshots/``. Writes
  are **atomic**: the payload is written to a temp file in the same directory and
  then ``os.replace``-d into place, so a concurrent reader sees either the old or
  the new snapshot, never a torn half-written one.
* ``STORAGE_BACKEND=blob`` — one blob per ticker in an Azure Blob container.
  Blob overwrite is atomic at the object level. ``azure-storage-blob`` is imported
  lazily so local/dev never needs the dependency.

The public API (``save_snapshot`` / ``load_snapshot`` / ``snapshot_age_seconds``)
is identical across backends — callers don't care which one is configured.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import SNAPSHOT_DIR, settings
from .observability import log
from .schemas import TickerSnapshot


def _backend() -> str:
    return (settings.storage_backend or "local").strip().lower()


# --------------------------------------------------------------------------- #
# Local filesystem backend
# --------------------------------------------------------------------------- #

def _ensure_dir() -> None:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)


def snapshot_path(ticker: str) -> Path:
    return SNAPSHOT_DIR / f"{ticker.upper()}.json"


def _local_put(ticker: str, text: str) -> None:
    """Atomic write: temp file in the same dir + os.replace (atomic on win/posix)."""
    _ensure_dir()
    path = snapshot_path(ticker)
    fd, tmp = tempfile.mkstemp(dir=str(SNAPSHOT_DIR), prefix=f".{ticker.upper()}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        # os.replace is atomic; on Windows it can transiently fail with
        # PermissionError if a reader holds the destination open at that instant
        # (POSIX rename-over-open works fine). Retry briefly. (Prod uses Blob,
        # which is object-atomic and unaffected.)
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _local_get(ticker: str) -> Optional[str]:
    path = snapshot_path(ticker)
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Azure Blob backend (lazy import — only needed when STORAGE_BACKEND=blob)
# --------------------------------------------------------------------------- #

_BLOB_CONTAINER = None  # cached ContainerClient


def _blob_container():
    global _BLOB_CONTAINER
    if _BLOB_CONTAINER is not None:
        return _BLOB_CONTAINER
    conn = settings.azure_storage_connection_string.get_secret_value()
    if not conn:
        raise RuntimeError(
            "STORAGE_BACKEND=blob but AZURE_STORAGE_CONNECTION_STRING is not set."
        )
    from azure.storage.blob import BlobServiceClient  # lazy

    svc = BlobServiceClient.from_connection_string(conn)
    container = svc.get_container_client(settings.azure_blob_container)
    try:
        container.create_container()
    except Exception:
        pass  # already exists / no permission to create — fine if it exists
    _BLOB_CONTAINER = container
    return container


def _blob_name(ticker: str) -> str:
    return f"{ticker.upper()}.json"


def _blob_put(ticker: str, text: str) -> None:
    container = _blob_container()
    container.upload_blob(_blob_name(ticker), text.encode("utf-8"), overwrite=True)


def _blob_get(ticker: str) -> Optional[str]:
    from azure.core.exceptions import ResourceNotFoundError  # lazy

    container = _blob_container()
    try:
        downloader = container.download_blob(_blob_name(ticker))
        return downloader.readall().decode("utf-8")
    except ResourceNotFoundError:
        return None


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def save_snapshot(snap: TickerSnapshot) -> None:
    payload = snap.model_dump(mode="json")
    text = json.dumps(payload, indent=2, default=str)
    if _backend() == "blob":
        _blob_put(snap.ticker, text)
    else:
        _local_put(snap.ticker, text)


def load_snapshot(ticker: str) -> Optional[TickerSnapshot]:
    try:
        text = _blob_get(ticker) if _backend() == "blob" else _local_get(ticker)
    except Exception as exc:  # backend/auth error — don't crash the reader
        log.warning("storage.load_failed", ticker=ticker.upper(), error=str(exc))
        return None
    if text is None:
        return None
    try:
        return TickerSnapshot.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValueError):
        return None


def snapshot_age_seconds(ticker: str) -> Optional[float]:
    snap = load_snapshot(ticker)
    if snap is None:
        return None
    return (datetime.utcnow() - snap.refreshed_at.replace(tzinfo=None)).total_seconds()
