"""Schema prompt and parse-feedback tests so drafter models emit specs as a list (#1271)."""

import json
from typing import Any

from verdict.orchestration import spec_draft as sd


def test_instructions_specify_exact_specs_array_schema() -> None:
    text = sd._INSTRUCTIONS
    assert "specs" in text and "capability" in text and "content" in text
    assert "array" in text.lower() or "list" in text.lower()


def test_invalid_specs_schema_detail_names_expected_list() -> None:
    payload = {
        "proposal": "# p\n",
        "design": "# d\n",
        "tasks": "- [ ] 1.1 x\n",
        "specs": {"foo-cap": "# Spec\n"},
    }
    bundle, problem = sd._parse_draft_output(json.dumps(payload))
    assert bundle is None and problem is not None
    assert problem.status is sd._DraftStatus.SHAPE_INVALID
    assert "list" in problem.detail.lower() or "array" in problem.detail.lower()


def test_revision_loop_retries_schema_slip_with_actionable_feedback() -> None:
    calls: list[str] = []
    valid = {
        "proposal": "# p",
        "design": "# d",
        "tasks": "- [ ] 1.1 x",
        "specs": [{"capability": "foo-cap", "content": "# s"}],
    }
    parsed_ok = sd._parse_draft_output(json.dumps(valid))[0]
    assert parsed_ok is not None

    def draft(prompt: str, budget: Any) -> tuple[Any, Any]:
        calls.append(prompt)
        if len(calls) == 1:
            return sd._parse_draft_output(json.dumps({**valid, "specs": {"foo-cap": "# s"}}))
        return parsed_ok, None

    bundle, problem = sd._run_revision_loop("BASE-PROMPT", draft=draft, gates=[])
    assert problem is None and bundle is not None and len(calls) == 2
    assert "specs" in calls[1] and "capability" in calls[1]
