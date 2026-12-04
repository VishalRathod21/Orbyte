"""A small, typed Python client for the Nexus API with an API key (Phase 10, ADR-0049).

One file, one dependency (httpx). It covers what API keys may use: documents (upload, list, read,
delete, re-index, wait until ready), grounded questions (``/v1/rag/query``), models and raw chat
(``gateway:use``), and workspace reads. Errors are raised as :class:`NexusAPIError` with the API's
problem ``code``, the request id and, for rate limits, ``retry_after``. The key is sent only as
the ``X-API-Key`` header and never appears in ``repr`` or error messages.

    from nexus_client import NexusClient

    with NexusClient("https://nexus.example.com", api_key="...") as nexus:
        doc = nexus.upload_document("policy.md", open("policy.md", "rb").read())
        nexus.wait_until_ready(doc["id"])
        result = nexus.ask("How many vacation days do we get?")
        print(result["answer"]["text"], [c["filename"] for c in result["citations"] if c["cited"]])
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, Literal

import httpx

__version__ = "0.1.0"
USER_AGENT = f"nexus-client-python/{__version__}"
CONTENT_TYPES = {".md": "text/markdown", ".markdown": "text/markdown", ".txt": "text/plain"}


class NexusAPIError(Exception):
    """A problem response (RFC 9457) from the API."""

    def __init__(
        self, status: int, code: str, detail: str, *, request_id: str | None = None,
        retry_after: int | None = None,
    ) -> None:  # fmt: skip
        super().__init__(f"{status} {code}: {detail}")
        self.status = status
        self.code = code
        self.detail = detail
        self.request_id = request_id
        self.retry_after = retry_after


class NexusClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("an API key is required")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"X-API-Key": api_key, "User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"NexusClient(base_url={str(self._http.base_url)!r})"

    def __enter__(self) -> NexusClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ transport

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._http.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise _error(response)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    # ------------------------------------------------------------------ workspace

    def workspace(self) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", "/v1/tenant")
        return result

    # ------------------------------------------------------------------ documents

    def upload_document(
        self, filename: str, content: bytes | str, *, content_type: str | None = None
    ) -> dict[str, Any]:
        data = content.encode() if isinstance(content, str) else content
        suffix = filename[filename.rfind(".") :].lower() if "." in filename else ""
        kind = content_type or CONTENT_TYPES.get(suffix, "text/plain")
        result: dict[str, Any] = self._request(
            "POST", "/v1/documents", params={"filename": filename}, content=data,
            headers={"Content-Type": kind},
        )  # fmt: skip
        return result

    def list_documents(self, *, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        result: dict[str, Any] = self._request("GET", "/v1/documents", params=params)
        return result

    def get_document(self, document_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", f"/v1/documents/{document_id}")
        return result

    def delete_document(self, document_id: str) -> None:
        self._request("DELETE", f"/v1/documents/{document_id}")

    def reindex_document(self, document_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request("POST", f"/v1/documents/{document_id}/reindex")
        return result

    def wait_until_ready(
        self, document_id: str, *, timeout: float = 300.0, interval: float = 1.0
    ) -> dict[str, Any]:
        """Poll until ingestion is ``ready``; raises NexusAPIError-like TimeoutError otherwise."""
        deadline = time.monotonic() + timeout
        while True:
            document = self.get_document(document_id)
            status = (document.get("ingestion") or {}).get("status")
            if status == "ready":
                return document
            if status in ("failed", "cancelled"):
                raise NexusAPIError(409, f"ingestion_{status}", f"ingestion ended {status}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"document {document_id} not ready after {timeout:.0f} s")
            time.sleep(interval)

    # ------------------------------------------------------------------ questions and models

    def ask(
        self,
        question: str,
        *,
        limit: int = 5,
        mode: Literal["answer", "retrieve"] = "answer",
        model: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question, "limit": limit, "mode": mode}
        if model is not None:
            body["model"] = model
        result: dict[str, Any] = self._request("POST", "/v1/rag/query", json=body)
        return result

    def models(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self._request("GET", "/v1/llm/models")["items"]
        return result

    def chat(
        self, model: str, messages: list[Mapping[str, str]], *,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        body: dict[str, Any] = {"model": model, "messages": list(messages)}
        if max_output_tokens is not None:
            body["max_output_tokens"] = max_output_tokens
        result: dict[str, Any] = self._request("POST", "/v1/llm/chat", json=body)
        return result


def _error(response: httpx.Response) -> NexusAPIError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    retry = response.headers.get("retry-after")
    return NexusAPIError(
        response.status_code,
        str(body.get("code") or f"http_{response.status_code}"),
        str(body.get("detail") or response.reason_phrase),
        request_id=response.headers.get("x-request-id"),
        retry_after=int(retry) if retry and retry.isdigit() else None,
    )
