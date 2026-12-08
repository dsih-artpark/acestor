"""Discover and validate the source run's combined predictions CSV."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import ClassVar

import pandas as pd

from acestor import BaseStep, FileStorage, NoInputs, PipelineContext
from acestor.io import Storage, build_storage
from pipelines.dengue_downscale.configs import DownscaleRunConfig
from pipelines.dengue_downscale.results import LoadPredictionsResult

_MODEL_SUFFIXES = ("_nbr_", "_rf_", "_xgb_", "_tse_")


def _resolve_latest_run(
    base_path: Path, parent_level: str, geojson_base: str | None = None
) -> str:
    """Return the name of the most recently modified run dir whose predictions.csv
    is at ``parent_level`` granularity.

    Filters out prior downscale runs (whose predictions.csv is at the *child*
    level): without this guard, 'latest' will happily pick a previous downscale
    output as the source and try to downscale it again, which either crashes
    loudly ('no children in the mapping') or — worse — produces nonsense.

    Naive ``startswith(parent_level + "_")`` is wrong for compound region_types:
    ``"ulb_ward_..."`` starts with ``"ulb_"`` too, so a ULB-ward downscale would
    be picked up as a ULB run and silently break every downstream chain. Guard
    with a longest-prefix match against the region_types available in the
    geojson tree — a rid is a match only if its longest matching prefix equals
    ``parent_level`` exactly.
    """
    known_types: list[str] = []
    if geojson_base is not None:
        try:
            for sub in Path(geojson_base).iterdir():
                if not sub.is_dir():
                    continue
                # dir names are plural in this convention; strip trailing 's'
                name = sub.name[:-1] if sub.name.endswith("s") else sub.name
                known_types.append(name)
        except Exception:
            pass
    # Longest first so `ulb_ward` wins over `ulb` on `ulb_ward_...`.
    known_types.sort(key=len, reverse=True)

    def _classify(rid: str) -> str | None:
        for t in known_types:
            if rid.startswith(f"{t}_"):
                return t
        # Fallback for older callers where we couldn't scan geojsons: use the
        # prefix up to the first underscore. Cheaper, but exposes the compound-
        # type bug above — hence the geojson-aware path is preferred.
        return rid.split("_", 1)[0] if "_" in rid else None

    candidates: list[tuple[float, str]] = []
    for run_dir in base_path.iterdir():
        if not run_dir.is_dir():
            continue
        pred_path = run_dir / "outputs" / "predictions.csv"
        if not pred_path.exists():
            continue
        try:
            head = pd.read_csv(pred_path, usecols=["regionID"], nrows=1)
        except Exception:
            continue
        if head.empty:
            continue
        rid = str(head["regionID"].iloc[0])
        detected = _classify(rid)
        if detected != parent_level:
            continue
        candidates.append((run_dir.stat().st_mtime, run_dir.name))
    if not candidates:
        raise FileNotFoundError(
            f"source_run_id='latest' but no dengue forecast run at parent_level="
            f"{parent_level!r} found in {base_path}. Either run the dengue "
            f"pipeline at this region_type first, or set source_run_id "
            f"explicitly in the downscale config."
        )
    candidates.sort(reverse=True)
    return candidates[0][1]


class LoadPredictionsStep(BaseStep[NoInputs, LoadPredictionsResult]):
    input_type: ClassVar[type] = NoInputs

    def run(self, context: PipelineContext, inputs: NoInputs) -> LoadPredictionsResult:
        cfg = DownscaleRunConfig.from_raw(context.config.get("run") or {})

        # Prefer run.source_storage (works for both filesystem and S3) over
        # inheriting the current run's artifacts storage.
        if cfg.source_storage is not None:
            source_storage: Storage = build_storage(
                cfg.source_storage, name="run.source_storage"
            )
        else:
            storage = context.artifacts
            if not isinstance(storage, FileStorage):
                raise TypeError(
                    "LoadPredictionsStep: when storages.artifacts is "
                    "non-filesystem (e.g. S3), run.source_storage must be set "
                    "so the step knows where to read the upstream "
                    "predictions.csv."
                )
            source_storage = storage

        source_run_id = cfg.source_run_id
        if cfg.is_latest:
            if not isinstance(source_storage, FileStorage):
                raise ValueError(
                    "run.source_run_id='latest' is only supported for "
                    "filesystem source storage; set it explicitly when "
                    "source_storage.kind is not 'filesystem'."
                )
            from pipelines.dengue_downscale.configs import DownscaleConfig

            ds_cfg = DownscaleConfig.from_raw(context.config.get("downscale") or {})
            source_run_id = _resolve_latest_run(
                source_storage.base_path,
                parent_level=ds_cfg.parent_level,
                geojson_base=ds_cfg.geojson_base_path,
            )
            context.log.info(
                "load_predictions: source_run_id='latest' (parent_level=%r) "
                "resolved to %r",
                ds_cfg.parent_level,
                source_run_id,
            )

        key = f"{source_run_id}/outputs/predictions.csv"

        # Fast path for filesystem — return the real path. For non-filesystem
        # (S3 etc.) download to a tempfile so downstream pd.read_csv works
        # unchanged.
        if isinstance(source_storage, FileStorage):
            pred_path = Path(source_storage.base_path) / key
            if not pred_path.exists():
                raise FileNotFoundError(
                    f"Source predictions.csv not found: {pred_path}. "
                    f"Run the dengue pipeline with run_id={source_run_id!r} first."
                )
            predictions_csv_path = str(pred_path)
        else:
            try:
                data = source_storage.read(key)
            except FileNotFoundError as exc:
                raise FileNotFoundError(
                    f"Source predictions.csv not found at source_storage key "
                    f"{key!r}: {exc}. Check run.source_run_id and "
                    f"run.source_storage in your downscale config."
                ) from exc
            tmp = tempfile.NamedTemporaryFile(
                prefix=f"acestor-src-{source_run_id}-",
                suffix=".predictions.csv",
                delete=False,
            )
            tmp.write(data)
            tmp.close()
            predictions_csv_path = tmp.name

        try:
            df = pd.read_csv(
                predictions_csv_path, usecols=["dateOfComputingPrediction"]
            )
        except ValueError as exc:
            raise ValueError(
                f"Could not read 'dateOfComputingPrediction' from "
                f"{predictions_csv_path} (source_run_id={cfg.source_run_id!r}). "
                f"Is this a valid dengue predictions CSV?"
            ) from exc
        run_date = str(df["dateOfComputingPrediction"].iloc[0])

        context.log.info(
            "load_predictions: found predictions.csv (run_date=%s, source_run_id=%s)",
            run_date,
            source_run_id,
        )
        return LoadPredictionsResult(
            predictions_csv_path=predictions_csv_path,
            source_run_id=source_run_id,
            run_date=run_date,
        )
