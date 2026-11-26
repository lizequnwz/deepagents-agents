"""Bounded subprocess runner for validated statistical Python."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import lru_cache
import hashlib
from importlib.metadata import packages_distributions, version as package_version
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
from threading import Lock, Thread, Event
import base64
from uuid import uuid4
import time
from typing import BinaryIO


from data_analytics_agent.agents.data_analysis.schemas import (
    PythonExecutionResult,
    AnalysisOutput,
)

_WORKFLOW_BUNDLE_LOCK = Lock()
_WORKFLOW_BUNDLE_CACHE: tuple[tuple[tuple[str, int, int], ...], str, dict[str, str]] | None = None
_STORED_WORKFLOW_BUNDLES: set[tuple[str, str]] = set()


def _workflow_sources_bundle() -> tuple[str, dict[str, str]]:
    """Load analysis library files with a deterministic SHA-256 content digest."""
    global _WORKFLOW_BUNDLE_CACHE
    analysis_dir = Path(__file__).resolve().parents[2] / "analysis"
    files = sorted(analysis_dir.glob("*.py"), key=lambda path: path.name)
    signature = tuple(
        (path.name, stat.st_mtime_ns, stat.st_size)
        for path in files
        for stat in (path.stat(),)
    )
    with _WORKFLOW_BUNDLE_LOCK:
        if _WORKFLOW_BUNDLE_CACHE is not None and _WORKFLOW_BUNDLE_CACHE[0] == signature:
            return _WORKFLOW_BUNDLE_CACHE[1], _WORKFLOW_BUNDLE_CACHE[2]
    sources = {path.name: path.read_text(encoding="utf-8") for path in files}
    digest = hashlib.sha256(
        json.dumps(sources, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    with _WORKFLOW_BUNDLE_LOCK:
        _WORKFLOW_BUNDLE_CACHE = (signature, digest, sources)
    return digest, sources


def _store_workflow_bundle(storage: object | None, digest: str, sources: dict[str, str]) -> None:
    """Persist each distinct workflow library snapshot once per storage database."""
    if storage is None or not hasattr(storage, "put") or not hasattr(storage, "database"):
        return
    cache_key = (str(storage.database), digest)
    with _WORKFLOW_BUNDLE_LOCK:
        if cache_key in _STORED_WORKFLOW_BUNDLES:
            return
    if storage.get("workflow_bundles", digest, dict) is None:
        storage.put("workflow_bundles", digest, sources, dict)
    with _WORKFLOW_BUNDLE_LOCK:
        if len(_STORED_WORKFLOW_BUNDLES) >= 256:
            _STORED_WORKFLOW_BUNDLES.clear()
        _STORED_WORKFLOW_BUNDLES.add(cache_key)


def resolve_workflow_sources(
    execution: PythonExecutionResult, storage: object | None = None
) -> dict[str, str]:
    """Hydrate workflow_sources on demand from content-addressed storage."""
    if execution.workflow_sources:
        return execution.workflow_sources
    if execution.workflow_bundle_sha256 and storage is not None and hasattr(storage, "get"):
        stored = storage.get("workflow_bundles", execution.workflow_bundle_sha256, dict)
        if isinstance(stored, dict):
            return stored
    return {}


@lru_cache(maxsize=1)
def _cached_distribution_versions_json() -> str:
    """Compute top-level module -> [(distribution, version)] once per parent process."""
    resolved: dict[str, list[list[str]]] = {}
    for module, distributions in packages_distributions().items():
        entries: list[list[str]] = []
        for distribution in distributions:
            try:
                entries.append([distribution, package_version(distribution)])
            except Exception:
                continue
        if entries:
            resolved[module] = entries
    return json.dumps(resolved, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class PythonExecutionLimits:
    timeout_seconds: float = 120
    max_stdout_chars: int = 10_000
    max_output_items: int = 10
    max_output_rows: int = 50
    max_output_columns: int = 20
    max_output_chars: int = 50_000
    max_figures: int = 4
    max_figure_bytes: int = 1_048_576
    max_total_figure_bytes: int = 3_145_728
    max_figure_width: int = 1_600
    max_figure_height: int = 1_200
    max_dataset_rows: int = 1_000_000
    max_dataset_bytes: int = 268_435_456


class AnalysisExecutionError(RuntimeError):
    """Bounded, model-presentable failure from executed Python."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "python_execution_failed",
        traceback: str = "",
        stdout: str = "",
        stderr: str = "",
        repairable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.traceback = traceback
        self.stdout = stdout
        self.stderr = stderr
        self.repairable = repairable


def _sanitized_environment(workdir: Path) -> dict[str, str]:
    """Provide imports and locale without inheriting service credentials."""

    matplotlib_cache = Path(gettempdir()) / "data-analytics-agent-matplotlib"
    matplotlib_cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "HOME": str(workdir),
        "TMPDIR": str(workdir),
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(matplotlib_cache),
        "PYTHONHASHSEED": "0",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.name == "nt" and os.environ.get("SYSTEMROOT"):
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return environment


def _drain_bounded(
    stream: BinaryIO,
    *,
    character_limit: int,
    target: dict[str, object],
) -> None:
    retained = bytearray()
    truncated = False
    byte_limit = max(character_limit * 4, character_limit)
    while True:
        chunk = stream.read(8_192)
        if not chunk:
            break
        remaining = byte_limit - len(retained)
        if remaining > 0:
            retained.extend(chunk[:remaining])
        if len(chunk) > max(remaining, 0):
            truncated = True
    text = retained.decode("utf-8", errors="replace")
    if len(text) > character_limit:
        text = text[:character_limit]
        truncated = True
    target["text"] = text
    target["truncated"] = truncated


def _bounded_process_output(
    process: subprocess.Popen[bytes],
    *,
    timeout_seconds: float,
    character_limit: int,
    cancel: Event | None = None,
) -> tuple[str, str, bool, bool, bool]:
    stdout_result: dict[str, object] = {}
    stderr_result: dict[str, object] = {}
    assert process.stdout is not None
    assert process.stderr is not None
    threads = [
        Thread(
            target=_drain_bounded,
            args=(process.stdout,),
            kwargs={
                "character_limit": character_limit,
                "target": stdout_result,
            },
            daemon=True,
        ),
        Thread(
            target=_drain_bounded,
            args=(process.stderr,),
            kwargs={
                "character_limit": character_limit,
                "target": stderr_result,
            },
            daemon=True,
        ),
    ]
    for thread in threads:
        thread.start()
    try:
        deadline = time.monotonic() + timeout_seconds
        while process.poll() is None:
            if (cancel and cancel.is_set()) or time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(process.args, timeout_seconds)
            time.sleep(0.05)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            process.kill()
        process.wait()
        timed_out = True
    else:
        timed_out = False
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    for thread in threads:
        thread.join(timeout=2)
    return (
        str(stdout_result.get("text", "")),
        str(stderr_result.get("text", "")),
        bool(stdout_result.get("truncated", False)),
        bool(stderr_result.get("truncated", False)),
        timed_out,
    )


def execute_python(
    *,
    datasets: dict[str, str],
    inputs: dict[str, str],
    artifact_dir: Path,
    result_store: object,
    thread_id: str,
    source_id: str,
    cancel: Event | None = None,
    code: str,
    attempt: int,
    limits: PythonExecutionLimits,
) -> PythonExecutionResult:
    """Execute the exact code with named DataFrames in ``datasets``."""

    execution_id = str(uuid4())
    started = time.perf_counter()
    with TemporaryDirectory(prefix="data-analysis-") as raw_workdir:
        workdir = Path(raw_workdir)
        library_root = workdir / "library"
        library_package = library_root / "data_analytics_agent"
        workflow_dir = library_package / "analysis"
        workflow_dir.mkdir(parents=True)
        (library_package / "__init__.py").write_text('"""Saved analytical workflow source."""\n')
        workflow_sha256, workflow_sources = _workflow_sources_bundle()
        for name, content in workflow_sources.items():
            (workflow_dir / name).write_text(content, encoding="utf-8")
        frame_path = workdir / "datasets.json"
        code_path = workdir / "reviewed.py"
        config_path = workdir / "limits.json"
        output_path = workdir / "execution.json"
        env_versions_path = workdir / "env_versions.json"
        frame_path.write_text(json.dumps(datasets), encoding="utf-8")
        code_path.write_text(code, encoding="utf-8", newline="")
        config_path.write_text(
            json.dumps(asdict(limits), sort_keys=True),
            encoding="utf-8",
        )
        env_versions_path.write_text(
            _cached_distribution_versions_json(), encoding="utf-8"
        )

        environment = _sanitized_environment(workdir)
        environment["ANALYTICS_LIBRARY_ROOT"] = str(library_root)
        environment["ANALYTICS_ENV_VERSIONS"] = str(env_versions_path)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "data_analytics_agent.agents.data_analysis.worker",
                str(frame_path),
                str(code_path),
                str(config_path),
                str(output_path),
            ],
            cwd=workdir,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
        stdout, stderr, stdout_truncated, stderr_truncated, timed_out = (
            _bounded_process_output(
                process,
                timeout_seconds=limits.timeout_seconds,
                character_limit=limits.max_stdout_chars,
                cancel=cancel,
            )
        )
        elapsed_ms = (time.perf_counter() - started) * 1_000
        if cancel and cancel.is_set():
            raise InterruptedError("Python stopped.")
        if timed_out:
            raise AnalysisExecutionError(
                "Reviewed Python exceeded the "
                f"{limits.timeout_seconds:g}-second timeout.",
                code="python_timeout",
                stdout=stdout,
                stderr=stderr,
            )
        if process.returncode is None:
            raise AnalysisExecutionError(
                "The Python worker did not report an exit status.",
                stdout=stdout,
                stderr=stderr,
            )
        if not output_path.is_file():
            raise AnalysisExecutionError(
                "The Python worker exited without an execution result.",
                stdout=stdout,
                stderr=stderr,
            )
        maximum_encoded_figure_bytes = ((limits.max_total_figure_bytes + 2) // 3) * 4
        maximum_result_bytes = (
            maximum_encoded_figure_bytes + limits.max_output_chars * 4 + 100_000
        )
        if output_path.stat().st_size > maximum_result_bytes:
            raise AnalysisExecutionError(
                "The structured Python output exceeded its total size limit.",
                code="python_output_too_large",
                stdout=stdout,
                stderr=stderr,
            )
        try:
            payload = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AnalysisExecutionError(
                "The Python worker returned an invalid execution result.",
                stdout=stdout,
                stderr=stderr,
            ) from exc
        if not payload.get("ok"):
            raise AnalysisExecutionError(
                str(payload.get("error") or "Reviewed Python failed."),
                code=str(payload.get("code") or "python_execution_failed"),
                traceback=str(payload.get("traceback") or "")[:20_000],
                stdout=stdout,
                stderr=stderr,
            )

        warnings = list(payload.get("warnings") or [])
        if stdout_truncated:
            warnings.append("Standard output was truncated for display.")
        if stderr_truncated:
            warnings.append("Standard error was truncated for display.")
        written_images: list[Path] = []
        try:
            outputs = []
            artifact_dir.mkdir(parents=True, exist_ok=True)
            for index, item in enumerate(payload.get("outputs") or []):
                if image := item.pop("image_base64", None):
                    target = artifact_dir / f"{execution_id}-{index}.png"
                    target.write_bytes(base64.b64decode(image))
                    written_images.append(target)
                    item["image_path"] = str(target)
                outputs.append(AnalysisOutput.model_validate(item))
            import pyarrow.parquet as pq

            derived = {}
            for name, path in payload.get("output_datasets", {}).items():
                candidate = Path(path).resolve()
                if candidate.parent != workdir.resolve():
                    raise AnalysisExecutionError("Invalid output dataset path.")
                saved = result_store.save_batches(
                    pq.ParquetFile(candidate).iter_batches(),
                    thread_id=thread_id,
                    source_id=source_id,
                    purpose=name,
                    kind="python",
                    parent_result_ids=list(inputs.values()),
                    execution_id=execution_id,
                )
                derived[name] = saved.result_id
        except Exception as exc:
            for image_path in written_images:
                image_path.unlink(missing_ok=True)
            if isinstance(exc, AnalysisExecutionError):
                raise
            if isinstance(exc, ValueError):
                raise AnalysisExecutionError(
                    "The Python worker returned an invalid bounded output.",
                    code="python_output_invalid",
                    stdout=stdout,
                    stderr=stderr,
                ) from exc
            raise
        storage = getattr(result_store, "storage", None)
        _store_workflow_bundle(storage, workflow_sha256, workflow_sources)
        return PythonExecutionResult(
            execution_id=execution_id,
            inputs=inputs,
            output_datasets=derived,
            executed_python=code,
            attempt=attempt,
            outputs=outputs,
            stdout=stdout,
            stderr=stderr,
            elapsed_ms=elapsed_ms,
            runtime_versions=payload.get("runtime_versions", {}),
            workflow_bundle_sha256=workflow_sha256 if storage is not None else None,
            workflow_sources={} if storage is not None else workflow_sources,
            warnings=warnings,
        )
