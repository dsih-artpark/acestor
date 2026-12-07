"""Pipeline runtime context for acestor."""

from __future__ import annotations

import logging
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping

from acestor.core.config import PipelineConfig
from acestor.io import Storage, FileStorage, S3Storage
from acestor.infra import create_logger


@dataclass
class PipelineContext:
    """Holds run-wide objects such as config, storages and logger."""

    config: Mapping[str, Any]
    run_id: str
    storages: Dict[str, Storage] = field(default_factory=dict)
    logger: Any | None = None
    #: ISO8601 UTC set by :class:`PipelineRunner` at run start (for notifications).
    run_started_at: str | None = None
    #: Step names finished so far in the current run (append order ≈ completion order).
    completed_steps: list[str] = field(default_factory=list)
    #: Lazy tmpdir backing :meth:`artifact_fs_path` on non-filesystem storage.
    #: Flushed to the artifact storage by :meth:`finalize_artifacts`.
    _artifact_tmp_root: Path | None = field(default=None, init=False, repr=False)

    def require_storage(self, name: str) -> Storage:
        """Return a configured storage or raise a clear error."""
        storage = self.storages.get(name)
        if storage is None:
            raise ValueError(
                f"Missing required storage {name!r} in PipelineContext.storages."
            )
        return storage

    def config_section(self, path: str) -> Mapping[str, Any]:
        """Return a nested config mapping for a dotted path, or {} if absent."""
        current: Any = self.config
        for part in path.split("."):
            if not isinstance(current, Mapping):
                return {}
            current = current.get(part)
            if current is None:
                return {}
        return current if isinstance(current, Mapping) else {}

    def artifact_path(self, relpath: str) -> str:
        """Return the storage key ``{run_id}/{relpath}`` for this run.

        This is **not** an absolute filesystem path. Read/write via
        ``context.artifacts`` (or :meth:`artifact_fs_path` when you need a local
        ``Path`` for subprocesses or libraries that expect disk paths).
        """
        return f"{self.run_id}/{relpath}"

    def artifact_fs_path(self, relpath: str) -> Path:
        """Absolute local path for a run artifact.

        For ``FileStorage``, returns the real path under the configured
        base directory (unchanged behaviour).

        For non-filesystem storage (e.g. S3), returns a path inside a
        run-scoped tmpdir. Steps that use libraries expecting real disk
        paths (matplotlib, markdown writers) can keep using this helper
        unchanged; :meth:`finalize_artifacts` uploads every file written
        under the tmpdir to the storage when the run ends, success or
        failure.
        """
        storage = self.artifacts
        if isinstance(storage, FileStorage):
            return storage.base_path / self.artifact_path(relpath)
        if self._artifact_tmp_root is None:
            self._artifact_tmp_root = Path(
                tempfile.mkdtemp(prefix=f"acestor-{self.run_id}-")
            )
        p = self._artifact_tmp_root / relpath
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def finalize_artifacts(self) -> None:
        """Flush the tmpdir backing :meth:`artifact_fs_path` to storage.

        No-op when :meth:`artifact_fs_path` was never called on a
        non-filesystem storage (the tmpdir is lazy). Uploads every file
        under the tmpdir to ``{run_id}/{rel}`` on the artifact storage,
        then removes the tmpdir. Called by ``PipelineRunner`` in a
        ``finally`` block so partial outputs survive step failures.
        """
        root = self._artifact_tmp_root
        if root is None or not root.exists():
            return
        storage = self.artifacts
        try:
            for file in root.rglob("*"):
                if not file.is_file():
                    continue
                rel = file.relative_to(root).as_posix()
                storage.write(file.read_bytes(), self.artifact_path(rel))
        finally:
            shutil.rmtree(root, ignore_errors=True)
            self._artifact_tmp_root = None

    def write_artifact_json(self, relpath: str, payload: Mapping[str, Any]) -> str:
        """Write a JSON payload under the current run in the artifacts storage."""
        out_path = self.artifact_path(relpath)
        self.artifacts.write_json(dict(payload), out_path)
        return out_path

    @property
    def artifacts(self) -> Storage:
        """Convenience accessor for the ``artifacts`` storage."""
        return self.require_storage("artifacts")

    @property
    def log(self) -> logging.Logger:
        """Always-available logger (falls back to a no-op logger if unset)."""
        if self.logger is not None:
            return self.logger
        lg = logging.getLogger("acestor")
        if not any(isinstance(h, logging.NullHandler) for h in lg.handlers):
            lg.addHandler(logging.NullHandler())
        return lg

    @classmethod
    def from_config(
        cls,
        config: PipelineConfig,
        run_id: str,
        clean: bool = False,
    ) -> "PipelineContext":
        raw = dict(config.raw)
        storages_cfg = raw.get("storages", {}) or {}

        storages: Dict[str, Storage] = {}
        for name, scfg in storages_cfg.items():
            kind = (scfg.get("kind") or "filesystem").lower()
            if kind == "filesystem":
                fs_cfg = scfg.get("filesystem") or {}
                base_path = fs_cfg.get("base_path")
                if not base_path:
                    raise ValueError(
                        f"Storage {name!r} of kind 'filesystem' requires 'filesystem.base_path'."
                    )
                storages[name] = FileStorage(base_path=Path(base_path))
            elif kind == "s3":
                s3_cfg = scfg.get("s3") or {}
                bucket = s3_cfg.get("bucket")
                if not bucket:
                    raise ValueError(
                        f"Storage {name!r} of kind 's3' requires 's3.bucket'."
                    )
                base_prefix = s3_cfg.get("base_prefix", "")
                profile = s3_cfg.get("aws_profile")
                region = s3_cfg.get("region")
                storages[name] = S3Storage(
                    bucket=bucket,
                    base_prefix=base_prefix,
                    profile=profile,
                    region=region,
                )
            else:
                raise ValueError(f"Unknown storage kind {kind!r} for storage {name!r}.")

        # Honour --clean BEFORE the run log handler is opened. Otherwise the
        # delete_prefix below would rmtree the just-created run.log, leaving
        # the FileHandler writing into an orphaned inode.
        n_cleaned = 0
        if clean and "artifacts" in storages:
            n_cleaned = storages["artifacts"].delete_prefix(run_id)

        logging_cfg = raw.get("logging") or {}
        logger: Any | None = None
        artifacts_kind = (
            (storages_cfg.get("artifacts") or {}).get("kind") or "filesystem"
        ).lower()
        artifact_tmp_root: Path | None = None
        if logging_cfg:
            pipeline_name = (raw.get("pipeline") or {}).get("name") or "pipeline"
            logger_name = f"acestor.{pipeline_name}"

            # Write log into the run's artifact directory. For filesystem
            # storage, that's the real path under base_path. For S3 (or any
            # non-filesystem), use a run-scoped tmpdir — finalize_artifacts
            # uploads everything under it (including run.log and
            # metrics.jsonl) to the storage at run end.
            run_dir: Path | None = None
            artifacts_scfg = storages_cfg.get("artifacts") or {}
            if artifacts_kind == "filesystem":
                fs_base = (artifacts_scfg.get("filesystem") or {}).get("base_path")
                if fs_base:
                    run_dir = Path(fs_base) / run_id
            else:
                artifact_tmp_root = Path(tempfile.mkdtemp(prefix=f"acestor-{run_id}-"))
                run_dir = artifact_tmp_root

            logger = create_logger(logger_name, run_dir=run_dir)
            level_str = (logging_cfg.get("level") or "INFO").upper()
            try:
                logger.setLevel(getattr(logging, level_str, logging.INFO))
            except Exception:
                pass
            if clean:
                logger.warning(
                    "--clean: removed %d file(s) under run-id %r", n_cleaned, run_id
                )

        ctx = cls(config=config.raw, run_id=run_id, storages=storages, logger=logger)
        # When logger/metrics wrote into a tmpdir (non-filesystem artifacts),
        # keep the same tmpdir on the context so artifact_fs_path reuses it
        # and finalize_artifacts uploads run.log + metrics.jsonl along with
        # everything else.
        if artifacts_kind != "filesystem" and artifact_tmp_root is not None:
            ctx._artifact_tmp_root = artifact_tmp_root
        return ctx
