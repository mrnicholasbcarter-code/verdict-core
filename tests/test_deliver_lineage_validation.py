from __future__ import annotations

import json
from pathlib import Path

import pytest

from verdict.orchestration import deliver_service as ds

H0 = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6c9d0e1f2"
H1 = "b" * 40


def _record(head: str, parent: str, state: str, *, origin: str = "loop_fix") -> dict[str, object]:
    return {
        "head": head,
        "parent": parent,
        "origin": origin,
        "tree_digest": "tree",
        "attempt": 1,
        "state": state,
    }


def _write_lineage(run_dir: Path, records: list[dict[str, object]]) -> None:
    payload = (json.dumps({"schema": "verdict.ci-repair/v1", "records": records}) + "\n").encode()
    ds._atomic_write(run_dir / ds._REPAIR_FILE, payload)
    ds._atomic_write(run_dir / ds._REPAIR_SHA_FILE, (ds._digest(payload) + "\n").encode())


def test_lineage_requires_an_explicit_current_tip(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    # Intent and abandoned records are not proof of a pushed/observed current head.
    for state in ("intended", "abandoned"):
        _write_lineage(run_dir, [_record(H1, H0, state)])
        with pytest.raises(ValueError, match="record_invalid"):
            ds._read_repair_lineage(run_dir, H0)

    # Superseded-only chains likewise have no accepted current tip.
    _write_lineage(run_dir, [_record(H1, H0, "superseded")])
    with pytest.raises(ValueError, match="record_invalid"):
        ds._read_repair_lineage(run_dir, H0)


def test_lineage_accepts_pushed_or_observed_tip(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    for state in ("pushed", "observed"):
        _write_lineage(run_dir, [_record(H1, H0, state)])
        lineage = ds._read_repair_lineage(run_dir, H0)
        assert lineage is not None
        assert lineage.current_head == H1


def test_lineage_rejects_dangling_sidecar_and_unreadable_records(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / ds._REPAIR_SHA_FILE).write_text("0" * 64)
    with pytest.raises(ValueError, match="record_invalid"):
        ds._read_repair_lineage(run_dir, H0)

    (run_dir / ds._REPAIR_SHA_FILE).unlink()
    (run_dir / ds._REPAIR_FILE).write_text("not json")
    with pytest.raises(ValueError, match="record_invalid"):
        ds._read_repair_lineage(run_dir, H0)


def test_lineage_rejects_broken_chain_and_cycle(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _write_lineage(run_dir, [_record(H1, "c" * 40, "observed")])
    with pytest.raises(ValueError, match="record_invalid"):
        ds._read_repair_lineage(run_dir, H0)

    # A second hop back to H0 is a cycle, not a new tip.
    _write_lineage(run_dir, [_record(H1, H0, "superseded"), _record(H0, H1, "observed")])
    with pytest.raises(ValueError, match="record_invalid"):
        ds._read_repair_lineage(run_dir, H0)
