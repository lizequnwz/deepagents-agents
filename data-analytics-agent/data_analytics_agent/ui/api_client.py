"""Small typed-by-convention HTTP client for the Streamlit application."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Any

import httpx

from data_analytics_agent.schemas import API_CONTRACT_VERSION

_CLIENT_POOL_LOCK = Lock()
_CLIENT_POOL: dict[str, httpx.Client] = {}


def _http_client(base_url: str) -> httpx.Client:
    key = base_url.rstrip("/")
    with _CLIENT_POOL_LOCK:
        client = _CLIENT_POOL.get(key)
        if client is None or client.is_closed:
            client = httpx.Client(
                base_url=key,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
            _CLIENT_POOL[key] = client
        return client


def api_contract_error(health: dict[str, Any]) -> str | None:
    """Explain when Streamlit and FastAPI were loaded from different code."""

    actual = health.get("api_contract_version")
    if actual == API_CONTRACT_VERSION:
        return None
    displayed = "missing" if actual is None else repr(actual)
    return (
        "The API process is running an incompatible code version "
        f"(contract {displayed}; this UI expects "
        f"{API_CONTRACT_VERSION}). Stop the current services and restart "
        "`./scripts/start.sh` before submitting another request."
    )


class APIError(RuntimeError):
    """A user-presentable API failure."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class AgentAPIClient:
    base_url: str

    def request(
        self,
        method: str,
        path: str,
        *,
        timeout: float = 20.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self._response(method, path, timeout=timeout, **kwargs).json()

    def _response(
        self, method: str, path: str, *, timeout: float = 20.0, **kwargs: Any
    ) -> httpx.Response:
        try:
            response = _http_client(self.base_url).request(
                method,
                path,
                timeout=timeout,
                **kwargs,
            )
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            try:
                body = exc.response.json()
                detail = body.get("detail", exc.response.text)
            except ValueError:
                detail = exc.response.text
            raise APIError(str(detail), status_code=exc.response.status_code) from exc
        except httpx.HTTPError as exc:
            raise APIError(
                f"Cannot reach the API at {self.base_url}. "
                "Start the local services and try again."
            ) from exc

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/health", timeout=5)

    def get_data_sources(self) -> dict[str, Any]:
        return self.request("GET", "/api/data-sources", timeout=5)

    def transcribe(self, content: bytes) -> str:
        return self.request(
            "POST",
            "/api/transcriptions",
            content=content,
            headers={"Content-Type": "audio/wav"},
            timeout=70,
        )["text"]

    def upload_file(
        self, filename: str, content: bytes, selection=None, *, thread_id=None
    ):
        return self.request(
            "POST",
            "/api/uploads",
            params={
                "filename": filename,
                **(selection or {}),
                **({"thread_id": thread_id} if thread_id else {}),
            },
            content=content,
            headers={"Content-Type": "application/octet-stream"},
            timeout=120,
        )

    def inspect_workbook(self, content):
        return self.request(
            "POST", "/api/uploads/workbook", content=content, timeout=120
        )

    def get_upload(self, thread_id: str, upload_id: str):
        return self.request(
            "GET", f"/api/conversations/{thread_id}/uploads/{upload_id}"
        )

    def confirm_upload(self, thread_id: str, review: dict[str, Any], *, upload_id: str):
        return self.request(
            "POST",
            f"/api/conversations/{thread_id}/uploads/{upload_id}/confirm",
            json=review,
            timeout=120,
        )

    def get_uploads(self, thread_id):
        return self.request("GET", f"/api/conversations/{thread_id}/uploads")["uploads"]

    def upload_document(self, filename, content, *, thread_id=None):
        return self.request(
            "POST",
            "/api/documents",
            params={
                "filename": filename,
                **({"thread_id": thread_id} if thread_id else {}),
            },
            content=content,
            timeout=90,
        )

    def list_documents(self, thread_id):
        return self.request("GET", f"/api/conversations/{thread_id}/documents")[
            "documents"
        ]

    def inspect_document(self, thread_id, document_id, page=1):
        return self.request(
            "GET",
            f"/api/conversations/{thread_id}/documents/{document_id}",
            params={"page": page},
        )

    def import_document_table(self, thread_id, document_id, table_index, header_row=0):
        return self.request(
            "POST",
            f"/api/conversations/{thread_id}/documents/{document_id}/tables",
            params={"table_index": table_index, "header_row": header_row},
            timeout=120,
        )

    def document_download_url(self, thread_id, document_id):
        return f"{self.base_url.rstrip('/')}/api/conversations/{thread_id}/documents/{document_id}/download"

    def get_conversation_source(self, thread_id: str):
        return self.request("GET", f"/api/conversations/{thread_id}/source")

    def start_conversation(
        self,
        message: str,
        *,
        source_id: str | None = None,
        dashboard: bool = False,
    ):
        payload: dict[str, Any] = {"message": message}
        if source_id is not None:
            payload["source_id"] = source_id
        if dashboard:
            payload["dashboard"] = True
        return self.request(
            "POST",
            "/api/conversations/start",
            json=payload,
        )

    def get_conversation(self, thread_id: str) -> dict[str, Any]:
        return self.request("GET", f"/api/conversations/{thread_id}")

    def send_message(
        self,
        thread_id: str,
        message: str,
        *,
        previous_report_id=None,
        dashboard: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": message,
            "previous_report_id": previous_report_id,
        }
        if dashboard:
            payload["dashboard"] = True
        return self.request(
            "POST",
            f"/api/conversations/{thread_id}/messages",
            json=payload,
        )

    def send_correction(self, run_id: str, message: str):
        return self.request(
            "POST", f"/api/runs/{run_id}/corrections", json={"message": message}
        )

    def answer_clarification(
        self,
        run_id: str,
        message: str,
        *,
        interrupt_id=None,
    ):
        return self.request(
            "POST",
            f"/api/runs/{run_id}/clarification",
            json={
                "message": message,
                "interrupt_id": interrupt_id,
            },
        )

    def get_run(self, run_id: str, *, after_event_id: int = 0) -> dict[str, Any]:
        return self.request(
            "GET",
            f"/api/runs/{run_id}?after_event_id={after_event_id}",
            timeout=10,
        )

    def submit_decisions(
        self, run_id: str, interrupt_id: str, decisions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/runs/{run_id}/decisions",
            json={"interrupt_id": interrupt_id, "decisions": decisions},
        )

    def delete_conversation(self, thread_id: str) -> dict[str, Any]:
        return self.request("DELETE", f"/api/conversations/{thread_id}")

    def clear_history(self) -> dict[str, Any]:
        return self.request("DELETE", "/api/conversations")

    def list_conversations(self) -> list[dict[str, Any]]:
        return self.request("GET", "/api/conversations")

    def stop_run(self, run_id: str):
        return self.request("POST", f"/api/runs/{run_id}/stop")

    def resume_run(self, run_id: str):
        return self.request("POST", f"/api/runs/{run_id}/resume")

    def retry_report(self, run_id: str):
        return self.request("POST", f"/api/runs/{run_id}/retry-report")

    def edit_chart(self, run_id: str, changes: dict[str, Any]):
        return self.request(
            "POST",
            f"/api/runs/{run_id}/presentation",
            json=changes,
            timeout=120,
        )

    def edit_report_title(self, run_id: str, report_id: str, title: str):
        return self.request(
            "POST",
            f"/api/runs/{run_id}/report-title",
            json={"report_id": report_id, "title": title},
            timeout=120,
        )

    def get_result(self, result_id: str, *, offset: int = 0, limit: int = 100):
        """Retrieve one explicit preview page, never a disguised full export."""
        return self.request(
            "GET",
            f"/api/results/{result_id}",
            params={"offset": offset, "limit": limit},
        )

    def download_analysis(self, run_id: str, report_id: str) -> bytes:
        return self._response(
            "GET",
            f"/api/runs/{run_id}/download",
            params={"report_id": report_id},
            timeout=120,
        ).content

    def dataset_download_url(self, result_id: str, format: str = "csv") -> str:
        return f"{self.base_url.rstrip('/')}/api/results/{result_id}/download?format={format}"

    def get_dataset_python_source(self, result_id: str):
        return self.request("GET", f"/api/results/{result_id}/python-source")

    def get_report(self, report_id: str) -> dict[str, Any]:
        """Fetch the exact stored HTML and immutable report metadata."""

        return self.request("GET", f"/api/reports/{report_id}", timeout=30)

    def get_report_spec(self, report_id: str) -> dict[str, Any]:
        """Fetch the declarative ReportSpec for native Streamlit rendering."""

        return self.request("GET", f"/api/reports/{report_id}/spec", timeout=15)

    def report_view_url(self, report_id: str) -> str:
        """Return the browser-facing full-page report URL."""

        return f"{self.base_url.rstrip('/')}/api/reports/{report_id}/view"

    def report_download_url(self, report_id: str) -> str:
        """Return the direct streaming download URL for a saved HTML report."""

        return f"{self.base_url.rstrip('/')}/api/reports/{report_id}/download"
