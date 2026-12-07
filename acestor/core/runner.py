"""Pipeline execution engine for acestor."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict
from concurrent.futures import ThreadPoolExecutor, Future, wait, FIRST_COMPLETED

from acestor.core.context import PipelineContext
from acestor.core.dag import PipelineDAG
from acestor.core.step import build_typed_inputs
from acestor.infra.metrics import MetricsWriter


def _resolve_run_dir(context: PipelineContext) -> Any:
    """Best-effort resolve the on-disk run directory alongside run.log.

    Mirrors the logic in ``PipelineContext.from_config``:
      - Filesystem artifacts: real path under base_path.
      - Non-filesystem (e.g. S3): the same run-scoped tmpdir the logger
        is already writing to. MetricsWriter writes metrics.jsonl there;
        finalize_artifacts uploads both run.log and metrics.jsonl to the
        storage at run end.
    Returns None only when artifacts isn't configured at all.
    """
    from pathlib import Path

    storages_cfg = (context.config or {}).get("storages", {}) or {}
    artifacts_scfg = storages_cfg.get("artifacts") or {}
    kind = (artifacts_scfg.get("kind") or "filesystem").lower()
    if kind == "filesystem":
        fs_base = (artifacts_scfg.get("filesystem") or {}).get("base_path")
        if not fs_base:
            return None
        return Path(fs_base) / context.run_id
    # Non-filesystem: reuse the context's tmpdir (populated by from_config
    # when logging is configured; lazily created by artifact_fs_path otherwise).
    return context._artifact_tmp_root


@dataclass
class RunResult:
    """Lightweight container for a single run result."""

    run_id: str
    status: str
    steps: Dict[str, Any]
    failure_detail: str = ""
    failed_step: str = ""


@dataclass
class PipelineRunner:
    """Coordinates execution of a PipelineDAG."""

    dag: PipelineDAG
    context: PipelineContext

    def run(self) -> RunResult:
        """Execute the DAG.

        Runs independent steps concurrently using threads, respecting DAG dependencies.
        """
        logger = self.context.logger
        start_ts = datetime.now(timezone.utc).isoformat()
        self.context.run_started_at = start_ts
        self.context.completed_steps = []
        if logger is not None:
            logger.info("Starting run %s", self.context.run_id)

        results: Dict[str, Any] = {}
        status = "success"
        failure_detail = ""
        failed_step = ""

        step_start_times: Dict[str, float] = {}

        # Per-run system-resource sampler. Starts before any step runs so the
        # sparklines in the webui capture the full compute-box footprint —
        # including the download step, which is where OOM-near-misses tend to
        # bite (concat of accumulated raw fetches). Stops in the finally block
        # so a step crash still flushes the last samples.
        run_dir = _resolve_run_dir(self.context)
        metrics = MetricsWriter(run_dir) if run_dir is not None else None
        if metrics is not None:
            metrics.start()

        try:
            name_to_step = {s.name: s for s in self.dag.steps}

            in_degree: Dict[str, int] = {s.name: 0 for s in self.dag.steps}
            for _parent, children in self.dag.edges.items():
                for child in children:
                    in_degree[child] += 1

            ready = [name for name, deg in in_degree.items() if deg == 0]
            futures: Dict[Future, str] = {}

            def submit_step(executor: ThreadPoolExecutor, step_name: str) -> None:
                if logger is not None:
                    logger.info("Running step %s", step_name)
                step_start_times[step_name] = time.monotonic()
                step = name_to_step[step_name]
                parent_names = self.dag.parents(step_name)
                upstream_results = {p: results[p] for p in parent_names}
                inputs = build_typed_inputs(step.impl, upstream_results)
                fut = executor.submit(step.impl.run, self.context, inputs)
                futures[fut] = step_name

            with ThreadPoolExecutor() as executor:
                for name in ready:
                    submit_step(executor, name)

                while futures:
                    done, _ = wait(set(futures.keys()), return_when=FIRST_COMPLETED)
                    for fut in list(done):
                        step_name = futures.pop(fut)
                        try:
                            results[step_name] = fut.result()
                        except Exception:
                            elapsed = time.monotonic() - step_start_times.get(
                                step_name, time.monotonic()
                            )
                            failed_step = step_name
                            if logger is not None:
                                # logger.exception captures the full traceback,
                                # so the underlying file:line is in run.log.
                                logger.exception(
                                    "Step %s failed after %.2fs",
                                    step_name,
                                    elapsed,
                                )
                            raise
                        elapsed = time.monotonic() - step_start_times.get(
                            step_name, time.monotonic()
                        )
                        if logger is not None:
                            logger.info("Finished step %s in %.2fs", step_name, elapsed)
                        self.context.completed_steps.append(step_name)

                        for child in self.dag.children(step_name):
                            in_degree[child] -= 1
                            if in_degree[child] == 0:
                                submit_step(executor, child)
        except Exception as exc:
            status = "failed"
            failure_detail = f"{type(exc).__name__}: {exc}"
            # The step-level handler above already logged the traceback via
            # logger.exception; intentionally avoid a duplicate error line here.
        finally:
            if metrics is not None:
                metrics.stop()
            # Emit the final log line BEFORE finalizing so run.log carries
            # the full story through its last byte (on non-filesystem storage
            # the file gets uploaded by finalize_artifacts right after).
            if logger is not None:
                if status == "failed":
                    logger.info(
                        "Finished run %s with status=failed at step=%s detail=%s",
                        self.context.run_id,
                        failed_step or "<unknown>",
                        failure_detail,
                    )
                else:
                    logger.info(
                        "Finished run %s with status=%s",
                        self.context.run_id,
                        status,
                    )
                # Flush and close any FileHandler so the on-disk run.log is
                # complete before finalize_artifacts copies it to S3.
                for h in list(logger.handlers):
                    try:
                        h.flush()
                    except Exception:
                        pass
                    if isinstance(h, logging.FileHandler):
                        try:
                            h.close()
                        except Exception:
                            pass
                        logger.removeHandler(h)
            # Flush any artifacts staged in the tmpdir backing
            # artifact_fs_path on non-filesystem storage. Runs on both
            # success and failure so partial outputs are recoverable.
            try:
                self.context.finalize_artifacts()
            except Exception:
                if logger is not None:
                    logger.exception(
                        "finalize_artifacts failed; partial uploads may be lost"
                    )

        end_ts = datetime.now(timezone.utc).isoformat()

        runs_storage = self.context.storages.get("runs")
        if runs_storage is not None:
            pipeline_name = (self.context.config.get("pipeline") or {}).get(
                "name"
            ) or "pipeline"
            run_meta = {
                "run_id": self.context.run_id,
                "pipeline": pipeline_name,
                "status": status,
                "started_at": start_ts,
                "finished_at": end_ts,
                "steps": list(results.keys()),
                "failed_step": failed_step,
                "failure_detail": failure_detail,
            }
            try:
                runs_storage.write_text(
                    json.dumps(run_meta, indent=2), f"{self.context.run_id}/run.json"
                )
            except Exception:
                if logger is not None:
                    logger.exception(
                        "Failed to write run metadata for %s", self.context.run_id
                    )

        return RunResult(
            run_id=self.context.run_id,
            status=status,
            steps=results,
            failure_detail=failure_detail,
            failed_step=failed_step,
        )
