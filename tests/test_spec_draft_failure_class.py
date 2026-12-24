"""Bounded drafter failure classification (#1271)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import WorkerTerminal


class TerminalFake:
    answer_only_supported = True

    def __init__(self, terminal: Any) -> None:
        self.terminal = terminal
        self.calls: list[dict[str, Any]] = []

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float, tools: bool = True
    ) -> Any:
        self.calls.append({"prompt": prompt, "route_id": route_id, "tools": tools})
        return self.terminal


def _fail(
    tmp_path: Path,
    *,
    error: str = "",
    status_code: int | None = None,
    output: str = "",
    stop_reason: str = "",
) -> sd._DraftOutcome:
    fake = TerminalFake(
        WorkerTerminal(
            ok=False,
            output=output or ("partial" if error == "provider hiccup" else output),
            error=error,
            status_code=status_code,
            stop_reason=stop_reason,
        )
    )
    bundle, problem = sd._run_drafter_call(
        executor=fake, selection="route-a", prompt="secret-prompt-text", cwd=tmp_path
    )
    assert bundle is None and problem is not None
    assert fake.calls and fake.calls[0]["tools"] is False
    return problem


@pytest.mark.parametrize(
    ("error", "status_code", "status", "detail"),
    [
        ("timeout", None, sd._DraftStatus.BUDGET_EXHAUSTED, "drafter_timeout"),
        ("empty_output", None, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_empty_output"),
        ("no_final_answer", None, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_no_final_answer"),
        ("model_mismatch", None, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_model_mismatch"),
        (
            "malformed: provider body",
            None,
            sd._DraftStatus.ROUTE_UNAVAILABLE,
            "drafter_malformed_response",
        ),
        (
            "transport: connection refused",
            None,
            sd._DraftStatus.ROUTE_UNAVAILABLE,
            "drafter_transport_temporary",
        ),
        (
            "unauthorized",
            401,
            sd._DraftStatus.ROUTE_UNAVAILABLE,
            "drafter_authentication status=401",
        ),
        ("payment", 402, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_payment_required status=402"),
        ("denied", 403, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_permission status=403"),
        ("slow down", 429, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_rate_limited status=429"),
        (
            "quota exceeded",
            429,
            sd._DraftStatus.ROUTE_UNAVAILABLE,
            "drafter_quota_exhausted status=429",
        ),
        ("bad", 400, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_bad_request status=400"),
        ("missing", 404, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_model_unavailable status=404"),
        ("boom", 503, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_upstream_temporary status=503"),
        ("continue", 100, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_unknown status=100"),
        ("done", 599, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_upstream_temporary status=599"),
        ("provider hiccup", None, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_unknown"),
        ("", None, sd._DraftStatus.ROUTE_UNAVAILABLE, "drafter_empty_output"),
    ],
)
def test_failed_terminal_reports_bounded_class(
    tmp_path: Path, error: str, status_code: int | None, status: sd._DraftStatus, detail: str
) -> None:
    problem = _fail(tmp_path, error=error, status_code=status_code)
    assert problem.status is status
    assert problem.detail == detail


def test_failed_terminal_omits_prompt_output_and_credentials(tmp_path: Path) -> None:
    problem = _fail(
        tmp_path,
        error="upstream rejected Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz123456",
        status_code=502,
        output='{"proposal":"leaked-output","api_key":"sk-abcdefghijklmnopqrstuvwxyz123456"}',
    )
    assert problem.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    assert problem.detail == "drafter_upstream_temporary status=502"
    blob = problem.detail
    assert "secret-prompt-text" not in blob
    assert "leaked-output" not in blob
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in blob
    assert "Bearer" not in blob
    assert "Authorization" not in blob


class RawStatusTerminal:
    ok = False
    output = "partial"
    error = "provider hiccup"
    stop_reason = ""

    def __init__(self, status_code: object) -> None:
        self.status_code = status_code


@pytest.mark.parametrize("status_code", [True, False, 0, 99, 600, -1, 999999, "503", 503.0])
def test_invalid_or_out_of_range_status_is_omitted(tmp_path: Path, status_code: object) -> None:
    fake = TerminalFake(RawStatusTerminal(status_code))
    bundle, problem = sd._run_drafter_call(
        executor=fake, selection="route-a", prompt="secret-prompt-text", cwd=tmp_path
    )
    assert bundle is None and problem is not None
    assert problem.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    assert problem.detail == "drafter_unknown"
    assert "status=" not in problem.detail


def test_ok_malformed_json_stays_unparseable_not_provider_failure(tmp_path: Path) -> None:
    fake = TerminalFake(WorkerTerminal(ok=True, output="{not json", model="route-a"))
    bundle, problem = sd._run_drafter_call(
        executor=fake, selection="route-a", prompt="p", cwd=tmp_path
    )
    assert bundle is None and problem is not None
    assert problem.status is sd._DraftStatus.DRAFT_UNPARSEABLE
    assert problem.detail == "invalid_json"
