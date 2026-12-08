"""I/O related primitives for acestor (storage backends)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .storage import Storage, FileStorage, S3Storage  # noqa: F401

# Backward/semantic aliases for source-oriented integrations.
FileSource = FileStorage
S3Source = S3Storage


def build_storage(scfg: Mapping[str, Any], *, name: str = "artifacts") -> Storage:
    """Build a Storage instance from a config block.

    The config shape mirrors the top-level ``storages`` entries:

        kind: filesystem | s3
        filesystem:
          base_path: "..."
        s3:
          bucket: "..."
          base_prefix: "..."
          aws_profile: "..."    # optional
          region: "..."         # optional

    ``name`` is only used in error messages so callers get a clear
    pointer back to the offending config block.
    """
    kind = (scfg.get("kind") or "filesystem").lower()
    if kind == "filesystem":
        fs_cfg = scfg.get("filesystem") or {}
        base_path = fs_cfg.get("base_path")
        if not base_path:
            raise ValueError(
                f"Storage {name!r} of kind 'filesystem' requires 'filesystem.base_path'."
            )
        return FileStorage(base_path=Path(base_path))
    if kind == "s3":
        s3_cfg = scfg.get("s3") or {}
        bucket = s3_cfg.get("bucket")
        if not bucket:
            raise ValueError(f"Storage {name!r} of kind 's3' requires 's3.bucket'.")
        return S3Storage(
            bucket=bucket,
            base_prefix=s3_cfg.get("base_prefix", ""),
            profile=s3_cfg.get("aws_profile"),
            region=s3_cfg.get("region"),
        )
    raise ValueError(f"Unknown storage kind {kind!r} for storage {name!r}.")
