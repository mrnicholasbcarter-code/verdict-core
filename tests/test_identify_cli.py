"""Native CLI wiring exercises the actual seven-GET reader with no writes."""

import json
from datetime import datetime
from urllib.parse import urlsplit

import pytest
from test_identify import NOW, metadata, payloads


def test_native_passive_cli_seven_gets_no_inference_or_persistence(monkeypatch, capsys):
    from verdict import cli, identify, omniroute_evidence, prove_at_rest
    from verdict.credentials_store import resolve_gateway_binding
    from verdict.metadata import store
    from verdict.orchestration.health_cache import HealthCache
    from verdict.prove_at_rest_legacy import ProveAtRestStore

    data = payloads()
    calls = []
    paths = {
        "/api/providers": "providers",
        "/api/resilience/connections": "resilience",
        "/api/usage/provider-limits": "limits",
        "/api/resilience/model-cooldowns": "cooldowns",
        "/api/providers/health-matrix": "health_matrix",
        "/v1/models": "v1_models",
        "/v1/auto-combo/auto/candidates": "candidates",
    }

    def forbidden(*args, **kwargs):
        pytest.fail("passive identify attempted inference or persistence")

    class Response:
        def __init__(self, payload):
            self._body = json.dumps(payload).encode()
            self._offset = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, size=-1):
            if size is None or size < 0:
                chunk, self._offset = self._body[self._offset :], len(self._body)
                return chunk
            chunk = self._body[self._offset : self._offset + size]
            self._offset += len(chunk)
            return chunk

    def get_only(request, **kwargs):
        assert request.get_method() == "GET"
        assert request.data is None
        assert request.get_header("Authorization") == "Bearer secret-fixture-key"
        url = urlsplit(request.full_url)
        assert url.netloc == "127.0.0.1:20128"
        calls.append(url.path)
        return Response(data[paths[url.path]])

    monkeypatch.setattr(omniroute_evidence, "open_no_redirect", get_only)
    monkeypatch.setattr(HealthCache, "record", forbidden)
    monkeypatch.setattr(HealthCache, "merge_and_save", forbidden)
    monkeypatch.setattr(store, "save_store", forbidden)
    monkeypatch.setattr(ProveAtRestStore, "write", forbidden)
    monkeypatch.setattr(prove_at_rest, "live_screen_transport", forbidden)
    monkeypatch.setattr(prove_at_rest, "live_transport", forbidden)
    monkeypatch.setattr(identify, "load_store", metadata)
    monkeypatch.setattr(
        identify,
        "resolve_gateway_binding",
        lambda: resolve_gateway_binding(
            environ={
                "OMNIROUTE_BASE_URL": "http://127.0.0.1:20128/v1",
                "OMNIROUTE_API_KEY": "secret-fixture-key",
            }
        ),
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(omniroute_evidence, "datetime", Clock)
    monkeypatch.setattr("sys.argv", ["verdict", "identify", "--passive", "--json"])
    cli.main()
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert set(calls) == set(paths)
    assert len(calls) == 7
    assert report["model_calls"] == 0
    assert report["available_routes"][0]["route_id"] == "a/best"
    assert report["supply"]["totals"]["live_candidates"] == 4
    assert report["task_pools"]["dispatch_authorized"] is False
    assert [r["route_id"] for r in report["task_pools"]["implementation"]["fallback"]] == ["a/best"]
    assert "secret-fixture-key" not in raw
    assert "accounts" not in raw


def test_native_cli_requires_explicit_mode_and_live_consent(monkeypatch):
    from verdict import cli, identify

    monkeypatch.setattr("sys.argv", ["verdict", "identify", "--json"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2

    def forbidden(*args, **kwargs):
        pytest.fail("unconsented or unbounded screen reached transport/evidence")

    monkeypatch.setattr(identify, "live_agentic_transport", forbidden)
    monkeypatch.setattr(identify, "fetch_omniroute_evidence", forbidden)
    monkeypatch.setattr("sys.argv", ["verdict", "identify", "--screen", "--json"])
    with pytest.raises(SystemExit, match="live_probe_consent_required"):
        cli.main()
    monkeypatch.setattr("sys.argv", ["verdict", "identify", "--screen", "--allow-live-probe"])
    with pytest.raises(SystemExit, match="screen_caps_required"):
        cli.main()


def test_missing_metadata_stays_unknown_and_human_output_is_bounded(monkeypatch, capsys):
    from verdict import identify
    from verdict.omniroute_evidence import parse_omniroute_evidence

    def missing():
        raise FileNotFoundError

    monkeypatch.setattr(identify, "load_store", missing)
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://127.0.0.1:20128/v1", None)
    )
    monkeypatch.setattr(
        identify,
        "fetch_omniroute_evidence",
        lambda *a, **kw: parse_omniroute_evidence(**payloads(), now=NOW),
    )
    identify.cmd_identify(output_json=True)
    report = json.loads(capsys.readouterr().out)
    assert report["metadata_error"] == "metadata_unavailable"
    assert all(r["basis"] == "unknown" for r in report["available_routes"])
    identify.cmd_identify(output_json=False)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) <= 5
    assert lines[-1].startswith("Task pools: implementation eligible 0 (free 0) fallback 1;")


def test_identify_passes_management_token_only_to_passive_fetch(monkeypatch, caplog):
    from verdict import identify
    from verdict.omniroute_evidence import parse_omniroute_evidence

    seen = []
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://gateway/v1", "inference-sentinel")
    )
    monkeypatch.setattr(identify, "resolve_management_token", lambda: "management-sentinel")

    def fetch(*args, **kwargs):
        seen.append(kwargs)
        return parse_omniroute_evidence(**payloads(), now=NOW)

    monkeypatch.setattr(identify, "fetch_omniroute_evidence", fetch)
    report = identify.identify_report()
    assert seen == [{"api_key": "inference-sentinel", "management_token": "management-sentinel"}]
    assert "management-sentinel" not in json.dumps(report)
    assert "inference-sentinel" not in json.dumps(report)
    from verdict.identify_service import latest_report_path, save_report

    save_report(report)
    saved = latest_report_path().read_text()
    assert "management-sentinel" not in saved + caplog.text
    assert "inference-sentinel" not in saved + caplog.text


def test_identify_screen_transport_receives_only_inference_key(monkeypatch):
    from verdict import identify
    from verdict.omniroute_evidence import parse_omniroute_evidence

    seen = []
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://gateway/v1", "inference-sentinel")
    )
    monkeypatch.setattr(identify, "resolve_management_token", lambda: "management-sentinel")
    monkeypatch.setattr(
        identify,
        "fetch_omniroute_evidence",
        lambda *args, **kwargs: parse_omniroute_evidence(**payloads(), now=NOW),
    )

    def transport(base_url, *, api_key):
        seen.append((base_url, api_key))
        return object()

    monkeypatch.setattr(identify, "live_agentic_transport", transport)
    monkeypatch.setattr(identify, "screen_models", lambda *args, **kwargs: {})
    identify.identify_report(screen=True, allow_live_probe=True, max_per_provider=1, max_routes=1)
    assert seen == [("http://gateway/v1", "inference-sentinel")]
    assert "management-sentinel" not in repr(seen)


def test_identify_action_returns_the_cli_domain_report(monkeypatch):
    from verdict import identify
    from verdict.actions.registry import run_action

    report = {"mode": "passive", "model_calls": 0}
    monkeypatch.setattr(identify, "identify_report", lambda: report)
    result = run_action("identify")
    assert result.ok
    assert result.data == report


def test_native_screen_cli_calls_existing_conversation_with_filters(monkeypatch, capsys, tmp_path):
    from test_identify_screen import NOW as SCREEN_NOW
    from test_identify_screen import passing, ratings, snapshot

    from verdict import cli, identify
    from verdict.orchestration.health_cache import HealthCache

    calls = []
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://127.0.0.1:20128/v1", None)
    )
    monkeypatch.setattr(identify, "fetch_omniroute_evidence", lambda *a, **kw: snapshot())
    monkeypatch.setattr(identify, "load_store", ratings)
    monkeypatch.setattr(identify, "live_agentic_transport", lambda *a, **kw: passing(calls))
    monkeypatch.setattr(identify, "default_cache_path", lambda: tmp_path / "health.json")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return SCREEN_NOW

    monkeypatch.setattr(identify, "datetime", Clock)
    monkeypatch.setattr(
        "sys.argv",
        [
            "verdict",
            "identify",
            "--screen",
            "--allow-live-probe",
            "--max-per-provider",
            "1",
            "--max-routes",
            "1",
            "--provider",
            "q",
            "--capacity",
            "subscription",
            "--json",
        ],
    )
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert [row[0] for row in calls] == ["q/model"] * 3
    assert report["mode"] == "screen" and report["model_requests_sent"] == 3
    assert report["passed"] == 1
    assert HealthCache(tmp_path / "health.json").entry("q/model").agentic_ok


def test_screen_blocked_by_held_lock_exits_nonzero_and_names_holder(monkeypatch, capsys, tmp_path):
    """#1539: a held lease must not be a silent exit-0 no-op."""
    import os
    import re

    from test_identify_screen import NOW as SCREEN_NOW
    from test_identify_screen import passing, ratings, snapshot

    from verdict import cli, identify
    from verdict.orchestration.verified_refresh import _JobLock

    calls = []
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://127.0.0.1:20128/v1", None)
    )
    monkeypatch.setattr(identify, "fetch_omniroute_evidence", lambda *a, **kw: snapshot())
    monkeypatch.setattr(identify, "load_store", ratings)
    monkeypatch.setattr(identify, "live_agentic_transport", lambda *a, **kw: passing(calls))
    monkeypatch.setattr(identify, "default_cache_path", lambda: tmp_path / "health.json")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return SCREEN_NOW

    monkeypatch.setattr(identify, "datetime", Clock)
    monkeypatch.setattr(
        "sys.argv",
        [
            "verdict",
            "identify",
            "--screen",
            "--allow-live-probe",
            "--max-per-provider",
            "1",
            "--max-routes",
            "8",
            "--json",
        ],
    )
    lock = _JobLock(tmp_path / "verified-refresh.lock")
    assert lock.acquire()
    try:
        with pytest.raises(SystemExit) as exc:
            cli.main()
    finally:
        lock.release()
    assert calls == []
    assert exc.value.code != 0
    assert re.fullmatch(
        rf"screen skipped: lock held by (pid {os.getpid()}|\S+\.service); retry after it finishes",
        str(exc.value.code),
    )
    report = json.loads(capsys.readouterr().out)
    assert report["stopped_reason"] == "lock_timeout"
    assert report["routes_checked"] == 0 and report["model_calls"] == 0


def test_current_community_source_drives_native_screen(monkeypatch, capsys, tmp_path):
    from dataclasses import replace

    from test_identify_screen import NOW as SCREEN_NOW
    from test_identify_screen import passing, snapshot

    from verdict import cli, identify
    from verdict.discovery.sources import community
    from verdict.omniroute_evidence import LiveCandidate
    from verdict.orchestration.health_cache import HealthCache

    routes = ("p/strong", "p/weak")
    evidence = replace(
        snapshot(),
        inventory_route_ids=frozenset(routes),
        live_candidates={
            route: LiveCandidate(route, "p", ("connection",), True) for route in routes
        },
        route_capacities={"p/strong": "metered", "p/weak": "free"},
        route_capacity_evidence={"p/strong": "apikey_positive_pricing"},
    )
    calls = []
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://127.0.0.1:20128", None)
    )
    monkeypatch.setattr(identify, "fetch_omniroute_evidence", lambda *a, **kw: evidence)
    monkeypatch.setattr(identify, "live_agentic_transport", lambda *a, **kw: passing(calls))
    monkeypatch.setattr(identify, "load_store", lambda: None)
    monkeypatch.setattr(identify, "load_identity_map", lambda: None)
    monkeypatch.setattr(identify, "default_cache_path", lambda: tmp_path / "health.json")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return SCREEN_NOW

    monkeypatch.setattr(identify, "datetime", Clock)
    monkeypatch.setattr(
        community,
        "fetch_fcm_current",
        lambda: community.parse_fcm(
            'export const p = [["strong", "Strong"], ["missing", "Missing"]];'
        ),
    )
    argv = [
        "verdict",
        "identify",
        "--screen",
        "--community-roster",
        "--allow-live-probe",
        "--max-per-provider",
        "1",
        "--max-routes",
        "1",
        "--json",
    ]
    monkeypatch.setattr("sys.argv", argv)
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert not calls
    assert report["roster_counts"] == {"skipped_spend_policy": 1, "model_not_registered": 1}

    monkeypatch.setattr("sys.argv", [*argv, "--assume-unmetered-connections"])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert [row[0] for row in calls] == ["p/strong"] * 3
    assert report["roster_counts"] == {"pass": 1, "model_not_registered": 1}
    assert report["routes"][0]["capacity"] == "metered"
    assert HealthCache(tmp_path / "health.json").entry("p/strong").agentic_ok
    assert report["dispatch_authorized"] is False


@pytest.mark.parametrize("all_excluded", [False, True])
def test_native_passive_all_excluded_flag(monkeypatch, capsys, all_excluded):
    from verdict import cli, identify
    from verdict.omniroute_evidence import parse_omniroute_evidence

    data = payloads()
    data["v1_models"]["data"].extend(
        {"id": f"alpha/unobserved-{i}", "owned_by": "alpha"} for i in range(200)
    )
    monkeypatch.setattr(
        identify, "resolve_gateway_binding", lambda: ("http://127.0.0.1:20128", None)
    )
    monkeypatch.setattr(
        identify,
        "fetch_omniroute_evidence",
        lambda *a, **kw: parse_omniroute_evidence(**data, now=NOW),
    )
    monkeypatch.setattr(identify, "load_store", metadata)
    args = ["verdict", "identify", "--passive", "--json"]
    if all_excluded:
        args.append("--all-excluded")
    monkeypatch.setattr("sys.argv", args)
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert len(report["excluded_routes"]) == (202 if all_excluded else 100)
    assert report["excluded_routes_total"] == 202
    assert report["excluded_routes_truncated"] is not all_excluded


@pytest.mark.parametrize("error", ["lock", "value"])
def test_identify_expected_errors_exit_cleanly(monkeypatch, error):
    from verdict import cli, identify
    from verdict.orchestration.health_cache import HealthCacheLockTimeoutError

    def fail(**kwargs):
        if error == "lock":
            raise HealthCacheLockTimeoutError("cache lock wait expired")
        raise ValueError("screen_caps_required: positive caps required")

    monkeypatch.setattr(identify, "identify_report", fail)
    monkeypatch.setattr("sys.argv", ["verdict", "identify", "--passive", "--json"])
    with pytest.raises(
        SystemExit, match="lock_timeout" if error == "lock" else "screen_caps_required"
    ) as exc:
        cli.main()
    assert exc.value.code != 0
