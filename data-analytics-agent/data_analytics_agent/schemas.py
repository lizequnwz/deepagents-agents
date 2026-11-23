"""Strict domain and API schemas."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from data_analytics_agent.agents.data_analysis.schemas import (
    DataAnalysisResult,
)
from data_analytics_agent.visualization.schemas import ChartSpec
from data_analytics_agent.reporting.schemas import ReportReference

API_CONTRACT_VERSION = 27


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PhysicalKind(StrEnum):
    EMPTY = "empty"
    BOOLEAN = "boolean"
    INTEGER = "integer"
    NUMBER = "number"
    TEXT = "text"
    MIXED = "mixed"


class AnalyticalRole(StrEnum):
    CATEGORICAL = "categorical"
    TEMPORAL = "temporal"
    NUMERIC = "numeric"
    DISCRETE_NUMERIC = "discrete_numeric"
    UNKNOWN = "unknown"


class TemporalKind(StrEnum):
    DATE = "date"
    DATETIME = "datetime"
    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"


class RoleCandidate(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: AnalyticalRole
    confidence: float = Field(ge=0, le=1)


class ColumnProfile(StrictModel):
    """Immutable, deterministic profile of one stored-result column."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    physical_kind: PhysicalKind
    role_candidates: tuple[RoleCandidate, ...]
    temporal_kind: TemporalKind | None = None
    null_count: int = Field(ge=0)
    non_null_count: int = Field(ge=0)
    distinct_count: int = Field(ge=0)
    minimum: Any | None = None
    maximum: Any | None = None
    representative_values: tuple[Any, ...] = ()


class ResultProfile(StrictModel):
    """Profile over every row retained by the configured retrieval cap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["stored_rows"] = "stored_rows"
    row_count: int = Field(ge=0)
    columns: tuple[ColumnProfile, ...]


class QueryResult(StrictModel):
    """Small model-facing SQL result; full rows live in ResultStore."""

    result_id: str
    executed_sql: str
    columns: list[str]
    sample_rows: list[dict[str, Any]]
    profile: ResultProfile
    row_count: int = Field(ge=0)
    truncated: bool
    elapsed_ms: float = Field(ge=0)


class DatasetReceipt(StrictModel):
    result_id: str
    label: str
    columns: list[str]
    row_count: int
    truncated: bool
    sample_rows: list[dict[str, Any]] = Field(default_factory=list)


class SQLAnalysisResponse(StrictModel):
    """SQL interpretation only; application code attaches saved dataset references."""

    answer: str
    assumptions: list[str] = Field(default_factory=list)


class CoordinatorResponse(StrictModel):
    """Small provider-facing response; trusted artifacts are attached later."""

    analysis_ids: list[str] = Field(default_factory=list)
    chart_ids: list[str] = Field(default_factory=list)
    partial: bool = False
    unresolved_questions: list[str] = Field(default_factory=list)
    answer: str
    result_ids: list[str] = Field(
        default_factory=list,
        description="Ordered material datasets; the first is primary. Final analytical datasets are attached automatically; source lineage remains inspectable provenance.",
    )
    assumptions: list[str] = Field(default_factory=list)
    document_ids: list[str] = Field(default_factory=list)


class DocumentReference(StrictModel):
    document_id: str
    filename: str
    sha256: str
    page_count: int


class ResultReference(StrictModel):
    """Application-owned provenance for one saved SQL result."""

    result_id: str
    executed_sql: str
    originating_question: str
    short_label: str


class FinalAnswer(StrictModel):
    answer: str
    primary_result_id: str | None = None
    results: list[ResultReference] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    analyses: list[DataAnalysisResult] = Field(default_factory=list)
    partial: bool = False
    unresolved_questions: list[str] = Field(default_factory=list)
    report: ReportReference | None = None
    documents: list[DocumentReference] = Field(default_factory=list)


class SavedDataAnalysis(StrictModel):
    analysis_id: str
    thread_id: str
    source_id: str
    analysis: DataAnalysisResult
    created_at: datetime


class ChartDataPreparation(StrictModel):
    selected_columns: list[str]
    input_row_count: int = Field(ge=0)
    output_row_count: int = Field(ge=0)
    sampling: Literal["none", "ordered_stride", "reservoir"]
    order_by: str | None = None
    stride: int | None = None
    seed: int | None = None


class UploadProvenance(StrictModel):
    filename: str
    sha256: str
    file_bytes: int
    excel_selection: dict[str, Any] | None = None
    warnings: list[str] = Field(default_factory=list)
    schema_reviewed: bool = False
    types: dict[str, str] = Field(default_factory=dict)
    grain: str = ""
    key_columns: list[str] = Field(default_factory=list)
    document_reference: dict[str, Any] | None = None


class SavedResult(StrictModel):
    result_id: str
    thread_id: str
    source_id: str
    metric_columns: dict[str, str] = Field(default_factory=dict)
    executed_sql: str
    originating_question: str
    short_label: str
    columns: list[str]
    parquet_path: str
    preview: list[dict[str, Any]] = Field(default_factory=list)
    parent_result_ids: list[str] = Field(default_factory=list)
    sql_bindings: dict[str, str]
    kind: Literal["source_sql", "saved_sql", "python", "presentation", "upload"] = (
        "source_sql"
    )
    upload_provenance: UploadProvenance | None = None
    execution_id: str | None = None
    chart_preparation: ChartDataPreparation | None = None
    byte_count: int = 0
    profile: ResultProfile
    row_count: int
    truncated: bool
    elapsed_ms: float
    created_at: datetime

    def read_rows(self, limit: int, offset: int = 0, columns: list[str] | None = None):
        import duckdb

        with duckdb.connect() as db:
            relation = db.read_parquet(self.parquet_path)
            if columns:
                relation = relation.project(
                    ",".join('"' + name.replace('"', '""') + '"' for name in columns)
                )
            return relation.limit(limit, offset).to_arrow_table().to_pylist()

    @property
    def rows(self) -> list[dict[str, Any]]:
        """Load rows for a renderer or local computation, never for a tool preview."""
        import pyarrow.parquet as pq

        return pq.read_table(self.parquet_path).to_pylist()


class ResultPage(StrictModel):
    result_id: str
    source_id: str
    kind: Literal["source_sql", "saved_sql", "python", "presentation", "upload"]
    upload_provenance: UploadProvenance | None = None
    short_label: str
    originating_question: str
    parent_result_ids: list[str]
    sql_bindings: dict[str, str]
    execution_id: str | None
    chart_preparation: ChartDataPreparation | None = None
    executed_sql: str
    columns: list[str]
    rows: list[dict[str, Any]]
    profile: ResultProfile
    row_count: int
    truncated: bool
    elapsed_ms: float
    offset: int
    limit: int


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    APPROVAL_REQUIRED = "approval_required"
    CLARIFICATION_REQUIRED = "clarification_required"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    STOPPING = "stopping"


class TokenUsage(StrictModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    reasoning_output_tokens: int | None = Field(default=None, ge=0)


class AgentDiagnostics(StrictModel):
    agent: str
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    model_calls: int = Field(default=0, ge=0)
    model_call_errors: int = Field(default=0, ge=0)
    model_calls_missing_usage: int = Field(default=0, ge=0)
    model_ms: int = Field(default=0, ge=0)
    max_model_call_ms: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    tool_call_errors: int = Field(default=0, ge=0)
    tool_ms: int = Field(default=0, ge=0)


class RunDiagnostics(StrictModel):
    time_to_findings_ms: int | None = Field(default=None, ge=0)
    report_preparation_ms: int | None = Field(default=None, ge=0)
    model: str = ""
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    token_usage_partial: bool = False
    model_calls: int = Field(default=0, ge=0)
    model_call_errors: int = Field(default=0, ge=0)
    model_calls_missing_usage: int = Field(default=0, ge=0)
    model_ms: int = Field(default=0, ge=0)
    max_model_call_ms: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    tool_call_errors: int = Field(default=0, ge=0)
    tool_ms: int = Field(default=0, ge=0)
    elapsed_ms: int = Field(default=0, ge=0)
    active_ms: int = Field(default=0, ge=0)
    approval_wait_ms: int = Field(default=0, ge=0)
    agents: list[AgentDiagnostics] = Field(default_factory=list)


class ConversationDiagnostics(StrictModel):
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    token_usage_partial: bool = False
    model_calls: int = Field(default=0, ge=0)
    model_call_errors: int = Field(default=0, ge=0)
    model_calls_missing_usage: int = Field(default=0, ge=0)
    model_ms: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    tool_call_errors: int = Field(default=0, ge=0)
    tool_ms: int = Field(default=0, ge=0)
    elapsed_ms: int = Field(default=0, ge=0)
    active_ms: int = Field(default=0, ge=0)
    approval_wait_ms: int = Field(default=0, ge=0)
    run_count: int = Field(default=0, ge=0)
    has_active_run: bool = False


class ToolCallDiagnostic(StrictModel):
    tool_name: str
    input: str | None = None
    output: str | None = None
    error: str | None = None


class ExecutionBudgetDiagnostics(StrictModel):
    code: Literal["execution_budget_exceeded"] = "execution_budget_exceeded"
    agent: str
    budget_type: Literal["model_calls", "tool_calls"]
    limit: int = Field(ge=1)
    attempted_count: int = Field(ge=1)
    run_id: str
    tool_name: str | None = None
    recent_tool_calls: list[ToolCallDiagnostic] = Field(default_factory=list)


class ActivityTool(StrictModel):
    """User-presentable details for one streamed tool lifecycle."""

    call_id: str | None = None
    invocation_id: str | None = None
    name: str
    input: Any | None = None
    output: Any | None = None


class ActivityEvent(StrictModel):
    id: int
    kind: str
    label: str
    phase: Literal["info", "started", "completed", "failed", "waiting", "cancelled"] = (
        "info"
    )
    agent: str | None = None
    tool: ActivityTool | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class AgentStateSnapshot(StrictModel):
    """Bounded, debug-only view of the latest state for one agent."""

    agent: str
    namespace: list[str] = Field(default_factory=list)
    state: dict[str, Any]
    truncated: bool = False
    omitted_items: int = Field(default=0, ge=0)
    omitted_messages: int = Field(default=0, ge=0)
    captured_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PythonReviewInput(StrictModel):
    result_id: str
    originating_question: str
    executed_sql: str
    columns: list[str]
    sample_rows: list[dict[str, Any]]
    profile: ResultProfile
    row_count: int
    truncated: bool
    parent_result_ids: list[str]
    upload_provenance: UploadProvenance | None = None


class ApprovalAction(StrictModel):
    action_name: str
    query: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    allowed_decisions: list[Literal["approve", "edit", "reject"]] = Field(min_length=1)
    review_type: Literal["sql", "python"] = "sql"
    source_id: str = ""
    dialect: str = "sqlite"
    timeout_seconds: float = Field(default=10, gt=0)
    max_result_rows: int = Field(default=10_000, ge=1)
    input_datasets: dict[str, PythonReviewInput] = Field(default_factory=dict)
    description: str = "Review the generated SQL before it is executed."


class ApprovalRequest(StrictModel):
    interrupt_id: str = Field(min_length=1)
    actions: list[ApprovalAction] = Field(min_length=1)


class Correction(StrictModel):
    message_id: str
    message: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    delivered_to: list[str] = Field(default_factory=list)


class ClarificationRequest(StrictModel):
    interrupt_id: str
    question: str
    choices: list[str] = Field(default_factory=list)


class SteeringResponse(StrictModel):
    run_id: str
    message_id: str
    disposition: Literal["pending", "follow_up"]
    message: str


class ChatTurn(StrictModel):
    run_id: str = ""
    corrections: list[Correction] = Field(default_factory=list)
    user_message: str
    answer: FinalAnswer
    activities: list[ActivityEvent] = Field(default_factory=list)
    debug_states: list[AgentStateSnapshot] = Field(default_factory=list)
    diagnostics: RunDiagnostics = Field(default_factory=RunDiagnostics)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ConversationResponse(StrictModel):
    thread_id: str
    source_id: str
    turns: list[ChatTurn]
    run_ids: list[str] = Field(default_factory=list)
    active_run_id: str | None = None
    diagnostics: ConversationDiagnostics = Field(
        default_factory=ConversationDiagnostics
    )


class CreateConversationRequest(StrictModel):
    source_id: str = Field(min_length=1)


class CreateConversationResponse(StrictModel):
    thread_id: str
    source_id: str


class MessageRequest(StrictModel):
    message: str = Field(min_length=1, max_length=20_000)


class StartConversationRequest(MessageRequest):
    source_id: str | None = Field(default=None, min_length=1)
    dashboard: bool = False


class StartedConversationResponse(CreateConversationResponse):
    status: Literal["started"] = "started"
    run_id: str


class ConversationSourceChoice(StrictModel):
    source_id: str
    label: str


class ConversationNeedsSourceResponse(StrictModel):
    status: Literal["needs_source"] = "needs_source"
    reason: Literal["guidance", "ambiguous"]
    prompt: str
    choices: list[ConversationSourceChoice]


class AnalyticalMessageRequest(MessageRequest):
    previous_report_id: str | None = None
    dashboard: bool = False
    dashboard_id: str | None = None
    dashboard_revision: str | None = None

    @model_validator(mode="after")
    def dashboard_context_is_complete(self):
        if bool(self.dashboard_id) != bool(self.dashboard_revision):
            raise ValueError(
                "Dashboard context requires its ID and displayed revision."
            )
        return self


class ClarificationReply(MessageRequest):
    interrupt_id: str | None = None


class CreateRunResponse(StrictModel):
    run_id: str
    status: RunStatus


class RunResponse(StrictModel):
    previous_report_id: str | None = None
    evaluation_receipts: list[dict[str, Any]] = Field(default_factory=list)
    active_model_agent: str | None = None
    report_ready: bool = False
    corrections: list[Correction] = Field(default_factory=list)
    clarification: ClarificationRequest | None = None
    run_id: str
    thread_id: str
    source_id: str
    question: str
    phase: str = "understanding"
    findings: FinalAnswer | None = None
    status: RunStatus
    events: list[ActivityEvent]
    next_event_id: int
    debug_states: list[AgentStateSnapshot] = Field(default_factory=list)
    approval: ApprovalRequest | None = None
    answer: FinalAnswer | None = None
    error: str | None = None
    diagnostics: ExecutionBudgetDiagnostics | None = None
    run_diagnostics: RunDiagnostics = Field(default_factory=RunDiagnostics)


class Decision(StrictModel):
    action: Literal["approve", "edit", "reject"]
    edited_sql: str | None = None
    edited_python: str | None = None
    feedback: str | None = None


class DecisionRequest(StrictModel):
    interrupt_id: str = Field(min_length=1)
    decisions: list[Decision] = Field(min_length=1)


class HealthResponse(StrictModel):
    status: Literal["ok", "not_ready"]
    model: str
    api_contract_version: int = API_CONTRACT_VERSION
    default_source_id: str | None = None
    ready_source_count: int = 0
    upload_max_bytes: int = 33_554_432
    source_errors: list[str] = Field(default_factory=list)
    sql_approval_required: bool = False
    python_approval_required: bool = False
    visualization_enabled: bool = False
    data_analysis_enabled: bool = False
    reporting_enabled: bool = False
    react_ui_enabled: bool = False
    errors: list[str]


class ExampleQuestionResponse(StrictModel):
    label: str
    question: str


class ExecutionLimitsResponse(StrictModel):
    timeout_seconds: float
    max_result_rows: int
    model_sample_rows: int


class DataSourceSummary(StrictModel):
    source_id: str
    name: str
    description: str
    backend_type: str
    dialect: str
    ready: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    examples: list[ExampleQuestionResponse] = Field(default_factory=list)
    limits: ExecutionLimitsResponse


class DataSourcesResponse(StrictModel):
    default_source_id: str | None
    sources: list[DataSourceSummary]
    errors: list[str] = Field(default_factory=list)
