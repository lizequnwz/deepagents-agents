"""Application configuration and source-registry defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from data_analytics_agent.agents.data_analysis.runner import (
    PythonExecutionLimits,
)
from data_analytics_agent.data_sources import (
    DataSourceCatalog,
    load_data_source_catalog,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")


def _data_sources_config_path() -> Path:
    configured = Path(
        os.getenv("DATA_SOURCES_CONFIG", "data_sources.yaml")
    ).expanduser()
    return configured if configured.is_absolute() else PROJECT_ROOT / configured


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false.")


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        value = default if raw is None else int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _env_positive_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    try:
        value = default if raw is None else float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive number.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive number.")
    return value


@dataclass(frozen=True)
class Settings:
    """Runtime settings loaded from environment variables."""

    project_root: Path = PROJECT_ROOT
    model_provider: str = field(
        default_factory=lambda: os.getenv("MODEL_PROVIDER", "openai")
    )
    model: str = field(default_factory=lambda: os.getenv("MODEL_ID", "gpt-5.6-luna"))
    coordinator_reasoning_effort: str = field(
        default_factory=lambda: os.getenv("COORDINATOR_REASONING_EFFORT", "low")
    )
    specialist_reasoning_effort: str = field(
        default_factory=lambda: os.getenv("SPECIALIST_REASONING_EFFORT", "medium")
    )
    model_max_input_tokens: int = field(
        default_factory=lambda: _env_positive_int("MODEL_MAX_INPUT_TOKENS", 128_000)
    )
    prompt_cache_retention: str = field(
        default_factory=lambda: os.getenv("PROMPT_CACHE_RETENTION", "").strip()
    )
    checkpoint_retention_runs: int = field(
        default_factory=lambda: _env_positive_int("CHECKPOINT_RETENTION_RUNS", 5)
    )
    transcription_model: str = field(
        default_factory=lambda: os.getenv("TRANSCRIPTION_MODEL", "whisper-1")
    )
    data_sources_config_path: Path = field(default_factory=_data_sources_config_path)
    api_base_url: str = field(
        default_factory=lambda: os.getenv("API_BASE_URL", "http://127.0.0.1:8000")
    )
    enable_react_ui: bool = field(
        default_factory=lambda: _env_bool("ENABLE_REACT_UI", False)
    )
    sql_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("SQL_TIMEOUT_SECONDS", "10"))
    )
    max_result_rows: int = field(
        default_factory=lambda: int(os.getenv("SQL_MAX_RESULT_ROWS", "1000000"))
    )
    model_sample_rows: int = field(
        default_factory=lambda: int(os.getenv("MODEL_SAMPLE_ROWS", "10"))
    )
    require_sql_approval: bool = field(
        default_factory=lambda: _env_bool("REQUIRE_SQL_APPROVAL", False)
    )
    require_python_approval: bool = field(
        default_factory=lambda: _env_bool("REQUIRE_PYTHON_APPROVAL", False)
    )
    enable_data_visualization: bool = field(
        default_factory=lambda: _env_bool(
            "ENABLE_DATA_VISUALIZATION",
            True,
        )
    )
    enable_data_analysis: bool = field(
        default_factory=lambda: _env_bool(
            "ENABLE_DATA_ANALYSIS",
            True,
        )
    )
    analysis_python_timeout_seconds: float = field(
        default_factory=lambda: _env_positive_float(
            "ANALYSIS_PYTHON_TIMEOUT_SECONDS", 120
        )
    )
    analysis_max_stdout_chars: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_STDOUT_CHARS", 10_000)
    )
    analysis_max_output_items: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_OUTPUT_ITEMS", 10)
    )
    analysis_max_output_rows: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_OUTPUT_ROWS", 50)
    )
    analysis_max_output_columns: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_OUTPUT_COLUMNS", 20)
    )
    analysis_max_output_chars: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_OUTPUT_CHARS", 50_000)
    )
    analysis_max_figures: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_FIGURES", 4)
    )
    analysis_max_figure_bytes: int = field(
        default_factory=lambda: _env_positive_int(
            "ANALYSIS_MAX_FIGURE_BYTES", 1_048_576
        )
    )
    analysis_max_total_figure_bytes: int = field(
        default_factory=lambda: _env_positive_int(
            "ANALYSIS_MAX_TOTAL_FIGURE_BYTES", 3_145_728
        )
    )
    analysis_max_figure_width: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_FIGURE_WIDTH", 1_600)
    )
    analysis_max_figure_height: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_MAX_FIGURE_HEIGHT", 1_200)
    )
    coordinator_model_call_limit: int = field(
        default_factory=lambda: _env_positive_int("COORDINATOR_MODEL_CALL_LIMIT", 96)
    )
    coordinator_tool_call_limit: int = field(
        default_factory=lambda: _env_positive_int("COORDINATOR_TOOL_CALL_LIMIT", 120)
    )
    sql_agent_model_call_limit: int = field(
        default_factory=lambda: _env_positive_int("SQL_AGENT_MODEL_CALL_LIMIT", 48)
    )
    sql_agent_tool_call_limit: int = field(
        default_factory=lambda: _env_positive_int("SQL_AGENT_TOOL_CALL_LIMIT", 64)
    )
    analysis_agent_model_call_limit: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_AGENT_MODEL_CALL_LIMIT", 64)
    )
    analysis_agent_tool_call_limit: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_AGENT_TOOL_CALL_LIMIT", 80)
    )

    @property
    def storage_dir(self) -> Path:
        return Path(
            os.getenv("ANALYTICS_STORAGE_DIR", str(self.project_root / ".analytics"))
        ).resolve()

    max_dataset_bytes: int = field(
        default_factory=lambda: _env_positive_int("MAX_DATASET_BYTES", 268_435_456)
    )
    upload_max_bytes: int = field(
        default_factory=lambda: _env_positive_int("UPLOAD_MAX_BYTES", 33_554_432)
    )
    analysis_parallel_workers: int = field(
        default_factory=lambda: _env_positive_int("ANALYSIS_PARALLEL_WORKERS", 2)
    )
    analysis_budget_seconds: float = field(
        default_factory=lambda: _env_positive_float("ANALYSIS_BUDGET_SECONDS", 900)
    )
    presentation_budget_seconds: float = field(
        default_factory=lambda: _env_positive_float("PRESENTATION_BUDGET_SECONDS", 120)
    )

    def load_catalog(self) -> DataSourceCatalog:
        return load_data_source_catalog(
            self.project_root,
            config_path=self.data_sources_config_path,
            default_timeout_seconds=self.sql_timeout_seconds,
            default_max_result_rows=self.max_result_rows,
            default_model_sample_rows=self.model_sample_rows,
        )

    def python_execution_limits(self) -> PythonExecutionLimits:
        return PythonExecutionLimits(
            timeout_seconds=self.analysis_python_timeout_seconds,
            max_dataset_rows=self.max_result_rows,
            max_dataset_bytes=self.max_dataset_bytes,
            max_stdout_chars=self.analysis_max_stdout_chars,
            max_output_items=self.analysis_max_output_items,
            max_output_rows=self.analysis_max_output_rows,
            max_output_columns=self.analysis_max_output_columns,
            max_output_chars=self.analysis_max_output_chars,
            max_figures=self.analysis_max_figures,
            max_figure_bytes=self.analysis_max_figure_bytes,
            max_total_figure_bytes=(self.analysis_max_total_figure_bytes),
            max_figure_width=self.analysis_max_figure_width,
            max_figure_height=self.analysis_max_figure_height,
        )

    def readiness_errors(self, *, include_sources: bool = True) -> list[str]:
        errors: list[str] = []
        if self.model_provider not in {"openai", "bedrock_converse"}:
            errors.append("MODEL_PROVIDER must be openai or bedrock_converse.")
        if self.model_provider == "openai" and not os.getenv("OPENAI_API_KEY"):
            errors.append(
                "OPENAI_API_KEY is missing. Copy .env.example to .env and add a key."
            )
        if self.sql_timeout_seconds <= 0:
            errors.append("SQL_TIMEOUT_SECONDS must be greater than zero.")
        if self.max_result_rows < 1:
            errors.append("SQL_MAX_RESULT_ROWS must be greater than zero.")
        if not 1 <= self.model_sample_rows <= min(self.max_result_rows, 10):
            errors.append(
                "MODEL_SAMPLE_ROWS must be between 1 and the smaller of 10 "
                "and SQL_MAX_RESULT_ROWS."
            )
        if self.analysis_max_total_figure_bytes < self.analysis_max_figure_bytes:
            errors.append(
                "ANALYSIS_MAX_TOTAL_FIGURE_BYTES must be greater than or "
                "equal to ANALYSIS_MAX_FIGURE_BYTES."
            )
        if include_sources:
            try:
                self.load_catalog()
            except Exception as exc:
                errors.append(str(exc))
        return errors
