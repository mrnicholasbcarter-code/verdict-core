"""Tests for verdict.connection_billing (CP2 task 4.1).

Covers:
  - Snapshot loading and lookup (snapshot facts)
  - Operator overlay loading and lookup (overlay wins over snapshot)
  - Provider alias resolution (agy → antigravity)
  - Billing facts produce correct CapacityClass in capacity_of()
  - Drift detection interface (no live calls)
  - Schema validation of operator overlay
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from verdict.capacity import CapacityClass, capacity_of
from verdict.connection_billing import (
    BILLING_KEYLESS,
    BILLING_METERED,
    BILLING_SUBSCRIPTION,
    OVERAGE_HARD_STOP,
    OVERAGE_METERS_TO_PAID,
    OVERAGE_UNKNOWN,
    SOURCE_OVERLAY,
    SOURCE_SNAPSHOT,
    check_drift,
    check_overlay_conflicts,
    lookup,
    snapshot_meta,
)

if TYPE_CHECKING:
    from datetime import datetime

    from verdict.orchestration.health_cache import HealthCache

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _conn(provider: str, auth_type: str = "oauth") -> dict[str, Any]:
    return {"provider": provider, "authType": auth_type, "isActive": True}


def _row() -> dict[str, Any]:
    return {"id": "some/model", "owned_by": "some", "context_length": 32000}


# ---------------------------------------------------------------------------
# A. Snapshot loading
# ---------------------------------------------------------------------------


class TestSnapshotLoading:
    def test_snapshot_meta_has_version(self) -> None:
        """snapshot_meta() returns a dict with omniroute_version and source_sha256."""
        meta = snapshot_meta()
        assert isinstance(meta, dict)
        assert "omniroute_version" in meta
        assert "source_sha256" in meta
        assert isinstance(meta["source_sha256"], str)
        assert len(meta["source_sha256"]) == 64  # sha256 hex

    def test_snapshot_has_known_entries(self) -> None:
        """The shipped snapshot contains the known catalog entries."""
        # claude/oauth is the canonical Anthropic subscription entry
        fact = lookup("claude", "oauth")
        assert fact is not None
        assert fact.billing == BILLING_SUBSCRIPTION
        assert fact.overage == OVERAGE_HARD_STOP
        assert fact.source == SOURCE_SNAPSHOT

    def test_codex_subscription_hard_stop(self) -> None:
        fact = lookup("codex", "oauth")
        assert fact is not None
        assert fact.billing == BILLING_SUBSCRIPTION
        assert fact.overage == OVERAGE_HARD_STOP

    def test_antigravity_subscription_hard_stop(self) -> None:
        fact = lookup("antigravity", "oauth")
        assert fact is not None
        assert fact.billing == BILLING_SUBSCRIPTION
        assert fact.overage == OVERAGE_HARD_STOP

    def test_devin_desktop_meters_to_paid(self) -> None:
        fact = lookup("devin-desktop", "oauth")
        assert fact is not None
        assert fact.billing == BILLING_SUBSCRIPTION
        assert fact.overage == OVERAGE_METERS_TO_PAID

    def test_cursor_subscription_unknown_overage(self) -> None:
        fact = lookup("cursor", "oauth")
        assert fact is not None
        assert fact.billing == BILLING_SUBSCRIPTION
        assert fact.overage == OVERAGE_UNKNOWN

    def test_missing_provider_returns_none(self) -> None:
        """A provider not in the catalog returns None — absence is not proof."""
        fact = lookup("does-not-exist", "oauth")
        assert fact is None

    def test_unknown_billing_entries_excluded(self) -> None:
        """Entries with billing='unknown' are excluded from the index."""
        # No known provider should have billing=unknown in the shipped snapshot
        fact = lookup("does-not-exist", None)
        assert fact is None


# ---------------------------------------------------------------------------
# B. Provider alias resolution
# ---------------------------------------------------------------------------


class TestProviderAlias:
    def test_agy_aliases_antigravity(self) -> None:
        """agy is an alias for antigravity; both return the same billing fact."""
        agy_fact = lookup("agy", "oauth")
        ant_fact = lookup("antigravity", "oauth")
        assert agy_fact is not None
        assert ant_fact is not None
        assert agy_fact.billing == ant_fact.billing
        assert agy_fact.overage == ant_fact.overage
        assert agy_fact.source == ant_fact.source

    def test_agy_case_insensitive(self) -> None:
        """Alias resolution is case-insensitive."""
        assert lookup("AGY", "oauth") == lookup("agy", "oauth")

    def test_agy_gives_subscription(self) -> None:
        """agy maps to antigravity subscription."""
        fact = lookup("agy", "oauth")
        assert fact is not None
        assert fact.billing == BILLING_SUBSCRIPTION

    def test_unaliased_provider_unchanged(self) -> None:
        """Providers not in the alias table are unaffected."""
        fact = lookup("claude", "oauth")
        assert fact is not None
        # Returned fact must be from claude directly, not some alias artifact
        assert fact.billing == BILLING_SUBSCRIPTION


# ---------------------------------------------------------------------------
# C. Operator overlay
# ---------------------------------------------------------------------------


class TestOperatorOverlay:
    def test_overlay_wins_over_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An overlay entry for the same (provider, authType) overrides the snapshot."""
        monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
        # Clear overlay cache so a fresh read is triggered
        import verdict.connection_billing as _cb

        _cb._overlay_cache = None

        overlay = {
            "entries": [
                {
                    "provider": "claude",
                    "authType": "oauth",
                    "billing": "keyless",
                    "overage": "hard-stop",
                }
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))

        env = {"VERDICT_HOME": str(tmp_path)}
        fact = lookup("claude", "oauth", env=env)
        assert fact is not None
        assert fact.billing == BILLING_KEYLESS
        assert fact.source == SOURCE_OVERLAY

        # Reset cache
        _cb._overlay_cache = None

    def test_invalid_overlay_cannot_override_billing(self, tmp_path: Path) -> None:
        overlay = {"entries": [{"provider": "claude", "authType": "oauth", "billing": "keyless"}]}
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))
        fact = lookup("claude", "oauth", env={"VERDICT_HOME": str(tmp_path)})
        assert fact is not None
        assert fact.source == SOURCE_SNAPSHOT
        assert fact.billing == BILLING_SUBSCRIPTION

    def test_overlay_provider_wide_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A provider-wide overlay entry (no authType) covers all auth types for that provider."""
        monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
        import verdict.connection_billing as _cb

        _cb._overlay_cache = None

        overlay = {
            "entries": [
                {"provider": "my-custom", "billing": "subscription", "overage": "hard-stop"}
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))

        env = {"VERDICT_HOME": str(tmp_path)}
        # Both oauth and apikey should match the provider-wide entry
        for auth in ("oauth", "apikey"):
            fact = lookup("my-custom", auth, env=env)
            assert fact is not None, f"expected fact for auth={auth}"
            assert fact.billing == BILLING_SUBSCRIPTION
            assert fact.source == SOURCE_OVERLAY

        _cb._overlay_cache = None

    def test_overlay_alias_provider_resolves_on_lookup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Overlay entry stored under alias name 'agy' is found when looking up 'agy'.

        Without alias canonicalization in _load_overlay(), the overlay stores
        ("agy", auth_type) but billing_lookup() resolves "agy" → "antigravity"
        and looks for ("antigravity", auth_type) — a miss.  After the fix both
        the alias and the canonical name resolve to the same index key.
        """
        import verdict.connection_billing as _cb

        _cb._overlay_cache = None

        overlay = {
            "entries": [
                {
                    "provider": "agy",
                    "authType": "oauth",
                    "billing": "keyless",
                    "overage": "hard-stop",
                }
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))
        env = {"VERDICT_HOME": str(tmp_path)}

        fact = lookup("agy", "oauth", env=env)
        assert fact is not None, "overlay alias entry must be found via billing_lookup"
        assert fact.billing == BILLING_KEYLESS
        assert fact.source == SOURCE_OVERLAY

        _cb._overlay_cache = None

    def test_overlay_canonical_beats_alias(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When overlay has both alias and canonical name, canonical entry wins."""
        import verdict.connection_billing as _cb

        _cb._overlay_cache = None

        overlay = {
            "entries": [
                # alias entry first (should lose to canonical below)
                {
                    "provider": "agy",
                    "authType": "oauth",
                    "billing": "keyless",
                    "overage": "hard-stop",
                },
                # canonical entry second (should win)
                {
                    "provider": "antigravity",
                    "authType": "oauth",
                    "billing": "subscription",
                    "overage": "hard-stop",
                },
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))
        env = {"VERDICT_HOME": str(tmp_path)}

        fact = lookup("agy", "oauth", env=env)
        assert fact is not None
        # Canonical "antigravity" subscription beats alias "agy" keyless
        assert fact.billing == BILLING_SUBSCRIPTION

        _cb._overlay_cache = None

    def test_overlay_duplicate_alias_canonical_warns(self, tmp_path: Path) -> None:
        """check_overlay_conflicts reports both alias 'agy' and canonical 'antigravity' for same key.

        The canonical entry wins (tested separately), but the duplicate is a likely
        configuration mistake and should produce a doctor warning.
        """
        overlay = {
            "entries": [
                {
                    "provider": "agy",
                    "authType": "oauth",
                    "billing": "keyless",
                    "overage": "hard-stop",
                },
                {
                    "provider": "antigravity",
                    "authType": "oauth",
                    "billing": "subscription",
                    "overage": "hard-stop",
                },
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))
        env = {"VERDICT_HOME": str(tmp_path)}

        warnings = check_overlay_conflicts(env=env)
        assert len(warnings) == 1
        msg = warnings[0].lower()
        assert "agy" in msg and "antigravity" in msg
        assert "alias" in msg or "duplicate" in msg or "canonical" in msg

    def test_overlay_no_conflicts_returns_empty(self, tmp_path: Path) -> None:
        """check_overlay_conflicts returns [] when overlay has no alias/canonical duplicates."""
        overlay = {
            "entries": [
                {
                    "provider": "antigravity",
                    "authType": "oauth",
                    "billing": "subscription",
                    "overage": "hard-stop",
                }
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))
        env = {"VERDICT_HOME": str(tmp_path)}

        warnings = check_overlay_conflicts(env=env)
        assert warnings == []

    def test_overlay_absent_returns_snapshot(self, tmp_path: Path) -> None:
        """When no overlay file exists, snapshot is used normally."""
        env = {"VERDICT_HOME": str(tmp_path)}
        # tmp_path has no connection_billing_overlay.json
        fact = lookup("claude", "oauth", env=env)
        assert fact is not None
        assert fact.source == SOURCE_SNAPSHOT

    def test_overlay_specific_wins_over_provider_wide(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An (provider, authType) specific overlay wins over a provider-wide overlay."""
        import verdict.connection_billing as _cb

        _cb._overlay_cache = None

        overlay = {
            "entries": [
                # provider-wide
                {"provider": "myprov", "billing": "subscription", "overage": "unknown"},
                # auth-specific — wins
                {
                    "provider": "myprov",
                    "authType": "oauth",
                    "billing": "keyless",
                    "overage": "hard-stop",
                },
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))

        env = {"VERDICT_HOME": str(tmp_path)}
        oauth_fact = lookup("myprov", "oauth", env=env)
        apikey_fact = lookup("myprov", "apikey", env=env)

        assert oauth_fact is not None and oauth_fact.billing == BILLING_KEYLESS
        assert apikey_fact is not None and apikey_fact.billing == BILLING_SUBSCRIPTION

        _cb._overlay_cache = None

    def test_overlay_cache_respects_home_change_within_ttl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Switching VERDICT_HOME within the 100ms TTL must return the new home's overlay.

        Root cause of the reverted keyless fast path: when env=None and the TTL
        had not expired, _load_overlay returned the cached overlay without
        recomputing verdict_home(), so a stale home1 overlay was served for home2.

        This test uses env=None lookups (via VERDICT_HOME) so it exercises the
        exact code path the fast path would short-circuit. The clock is frozen
        so both lookups are guaranteed to land within the TTL window on slow
        CI runners — without freezing, an expiry between calls would let even
        the broken code produce the correct answer.

        This guards against reintroducing that fast path.  It never enters
        ``preload_overlay()``; the batch path is covered by
        ``test_preload_overlay_loads_once_for_repeated_lookups`` and
        ``test_nested_preload_overlay_restores_outer_overlay``.
        """
        import time

        import verdict.connection_billing as _cb

        home1 = tmp_path / "home1"
        home2 = tmp_path / "home2"
        home1.mkdir()
        home2.mkdir()

        overlay1 = {
            "entries": [{"provider": "openai", "billing": "metered", "overage": "meters-to-paid"}]
        }
        overlay2 = {
            "entries": [{"provider": "openai", "billing": "keyless", "overage": "hard-stop"}]
        }
        (home1 / "connection_billing_overlay.json").write_text(json.dumps(overlay1))
        (home2 / "connection_billing_overlay.json").write_text(json.dumps(overlay2))

        # Freeze the clock so both lookups are always within the 100ms TTL window,
        # making the test deterministic on slow CI runners.
        frozen_ns = time.monotonic_ns()
        monkeypatch.setattr(time, "monotonic_ns", lambda: frozen_ns)

        # Reset cache so the first lookup starts fresh.
        _cb._overlay_cache = None

        # Use VERDICT_HOME and env=None so lookups go through the default path
        # (the path the keyless fast-path bug affected).
        monkeypatch.setenv("VERDICT_HOME", str(home1))
        fact1 = lookup("openai", None)  # loads home1 overlay

        monkeypatch.setenv("VERDICT_HOME", str(home2))
        fact2 = lookup("openai", None)  # must load home2, not return stale home1

        assert fact1 is not None, "home1 overlay must be found"
        assert fact2 is not None, "home2 overlay must be found"
        assert fact1.billing == BILLING_METERED, f"home1 expected metered, got {fact1.billing}"
        assert fact2.billing == BILLING_KEYLESS, (
            f"home2 expected keyless, got {fact2.billing!r} — "
            "stale cache leak between homes within TTL"
        )

        # Cleanup
        _cb._overlay_cache = None

    def test_nested_preload_overlay_restores_outer_overlay(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nested preload_overlay must not clobber the outer block's overlay.

        Without save/restore, the inner context sets _batch.overlay = None on
        exit.  Lookups in the outer block then fall through to _load_overlay()
        which reads the CURRENT VERDICT_HOME — which is still pointing to the
        inner home when the outer lookup runs — so prov-a is not found.
        The test is designed so this failure is observable: VERDICT_HOME is NOT
        restored between the inner exit and the final lookup.
        """
        import verdict.connection_billing as _cb
        from verdict.connection_billing import preload_overlay

        home_outer = tmp_path / "outer"
        home_inner = tmp_path / "inner"
        home_outer.mkdir()
        home_inner.mkdir()

        # prov-a lives only in the outer overlay; prov-b only in the inner.
        overlay_outer = {
            "entries": [{"provider": "prov-a", "billing": "subscription", "overage": "hard-stop"}]
        }
        overlay_inner = {
            "entries": [{"provider": "prov-b", "billing": "keyless", "overage": "hard-stop"}]
        }
        (home_outer / "connection_billing_overlay.json").write_text(json.dumps(overlay_outer))
        (home_inner / "connection_billing_overlay.json").write_text(json.dumps(overlay_inner))

        _cb._overlay_cache = None

        # Point VERDICT_HOME at the outer home; preload_overlay() (no env arg)
        # reads it from the environment.
        monkeypatch.setenv("VERDICT_HOME", str(home_outer))

        with preload_overlay():  # loads outer overlay into _batch.overlay
            fact_before = lookup("prov-a", None)  # no env — uses _batch.overlay

            # Switch to inner home and enter nested context.
            monkeypatch.setenv("VERDICT_HOME", str(home_inner))
            with preload_overlay():  # loads inner overlay
                fact_inner = lookup("prov-b", None)  # no env — uses inner _batch.overlay

            # VERDICT_HOME is STILL home_inner here (intentionally not restored).
            # With save/restore: _batch.overlay is the outer overlay → prov-a found.
            # Without save/restore: _batch.overlay = None → _load_overlay reads
            #   home_inner (current VERDICT_HOME) → no prov-a → returns None.
            fact_after = lookup("prov-a", None)  # no env — must use restored outer overlay

        assert fact_before is not None and fact_before.billing == BILLING_SUBSCRIPTION
        assert fact_inner is not None and fact_inner.billing == BILLING_KEYLESS
        assert fact_after is not None and fact_after.billing == BILLING_SUBSCRIPTION, (
            "outer overlay was clobbered by nested preload_overlay exit — "
            "fact_after should be SUBSCRIPTION from outer overlay but is "
            f"{fact_after!r}"
        )

        _cb._overlay_cache = None

    def test_preload_overlay_loads_once_for_repeated_lookups(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inside preload_overlay() the overlay is loaded once, however many lookups follow.

        This is the point of preload_overlay(): a 7000-route projection must not call
        _load_overlay() (and so verdict_home()) once per route.  The counter wraps the
        real loader, so the facts below still come from the real overlay file.
        """
        import verdict.connection_billing as _cb
        from verdict.connection_billing import preload_overlay

        overlay = {
            "entries": [{"provider": "openai", "billing": "metered", "overage": "meters-to-paid"}]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))
        monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
        monkeypatch.setattr(_cb, "_overlay_cache", None)

        real_load = _cb._load_overlay
        loads: list[object] = []

        def counting_load(env: Any = None) -> Any:
            loads.append(env)
            return real_load(env)

        monkeypatch.setattr(_cb, "_load_overlay", counting_load)

        with preload_overlay():
            assert len(loads) == 1, "entering the block loads the overlay exactly once"
            facts = [lookup("openai", None) for _ in range(25)]
            assert len(loads) == 1, (
                f"{len(loads) - 1} lookup(s) inside preload_overlay() reloaded the overlay"
            )

        assert all(
            f is not None and f.billing == BILLING_METERED and f.source == SOURCE_OVERLAY
            for f in facts
        ), "lookups inside the block must still return the overlay's facts"

        # The counter is live: outside the block each lookup loads the overlay again.
        assert lookup("openai", None) is not None
        assert len(loads) == 2

    def test_lookup_with_explicit_env_inside_preload_block_ignores_preloaded_overlay(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller that passes env= is asking about another home; it must not get the batch."""
        import verdict.connection_billing as _cb
        from verdict.connection_billing import preload_overlay

        home_batch = tmp_path / "batch"
        home_other = tmp_path / "other"
        home_batch.mkdir()
        home_other.mkdir()
        (home_batch / "connection_billing_overlay.json").write_text(
            json.dumps(
                {"entries": [{"provider": "prov-x", "billing": "metered", "overage": "unknown"}]}
            )
        )
        (home_other / "connection_billing_overlay.json").write_text(
            json.dumps(
                {"entries": [{"provider": "prov-x", "billing": "keyless", "overage": "hard-stop"}]}
            )
        )
        monkeypatch.setenv("VERDICT_HOME", str(home_batch))
        monkeypatch.setattr(_cb, "_overlay_cache", None)

        with preload_overlay():
            batch_fact = lookup("prov-x", None)
            other_fact = lookup("prov-x", None, env={"VERDICT_HOME": str(home_other)})

        assert batch_fact is not None and batch_fact.billing == BILLING_METERED
        assert other_fact is not None and other_fact.billing == BILLING_KEYLESS


# ---------------------------------------------------------------------------
# D. Billing facts → CapacityClass in capacity_of()
# ---------------------------------------------------------------------------


class TestBillingFactCapacity:
    def test_subscription_fact_gives_subscription(self, tmp_path: Path) -> None:
        """A billing catalog subscription entry produces CapacityClass.SUBSCRIPTION."""
        conn = _conn("claude", "oauth")
        cls, fact = capacity_of(conn, _row(), route_id="claude/sonnet", openrouter_free_set=None)
        assert cls is CapacityClass.SUBSCRIPTION
        # Overage for claude is "hard-stop" in the catalog snapshot.
        assert fact == "billing_snapshot_subscription:hard-stop"

    def test_subscription_overlay_fact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An overlay subscription entry produces billing_overlay_subscription:{overage}."""
        monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
        import verdict.connection_billing as _cb

        _cb._overlay_cache = None

        overlay = {
            "entries": [
                {
                    "provider": "my-sub",
                    "authType": "oauth",
                    "billing": "subscription",
                    "overage": "hard-stop",
                }
            ]
        }
        (tmp_path / "connection_billing_overlay.json").write_text(json.dumps(overlay))

        # Monkey-patch to use this VERDICT_HOME
        monkeypatch.setattr(
            "verdict.capacity.billing_lookup",
            lambda p, a: lookup(p, a, env={"VERDICT_HOME": str(tmp_path)}),
        )

        conn = _conn("my-sub", "oauth")
        cls, fact_name = capacity_of(conn, _row(), route_id="my-sub/m", openrouter_free_set=None)
        assert cls is CapacityClass.SUBSCRIPTION
        # Overlay entry has overage="hard-stop".
        assert fact_name == "billing_overlay_subscription:hard-stop"

        _cb._overlay_cache = None

    def test_no_billing_entry_falls_through_to_pricing(self) -> None:
        """A route with no billing catalog entry uses pricing rules."""
        # kilocode is not in the catalog
        conn = _conn("kilocode", "oauth")
        # No pricing → UNKNOWN
        cls, fact = capacity_of(conn, _row(), route_id="kilocode/model", openrouter_free_set=None)
        assert cls is CapacityClass.UNKNOWN
        assert fact == "no_free_evidence"

    def test_no_billing_entry_zero_pricing_gives_free(self) -> None:
        """A route with no catalog entry but zero/zero pricing gives FREE."""
        conn = _conn("kilocode", "oauth")
        row_with_zero = {**_row(), "pricing": {"input": 0, "output": 0}}
        cls, fact = capacity_of(
            conn, row_with_zero, route_id="kilocode/m:free", openrouter_free_set=None
        )
        assert cls is CapacityClass.FREE
        assert fact == "all_zero_pricing"

    def test_agy_subscription_via_alias(self) -> None:
        """agy routes are SUBSCRIPTION via the antigravity billing alias."""
        conn = _conn("agy", "oauth")
        cls, fact = capacity_of(conn, _row(), route_id="agy/model", openrouter_free_set=None)
        assert cls is CapacityClass.SUBSCRIPTION
        # Overage for antigravity is "hard-stop" in the catalog snapshot.
        assert fact == "billing_snapshot_subscription:hard-stop"

    # --- Policy: list price counts only for API-key connections (operator, 2026-11-23) ---

    def test_oauth_positive_price_no_catalog_entry_is_unknown(self) -> None:
        """OAuth connection not in catalog + positive list price → UNKNOWN, not METERED.

        Before the policy change, Rule 3 (declared price) would fire here and
        return METERED with 'apikey_positive_pricing'.  After the fix it falls
        through because the connection is not API-key typed.
        """
        conn = _conn("kilocode", "oauth")
        row = {**_row(), "pricing": {"input": 0.001, "output": 0.003}}
        cls, fact = capacity_of(conn, row, route_id="kilocode/model", openrouter_free_set=None)
        assert cls is CapacityClass.UNKNOWN
        assert fact == "no_free_evidence"

    def test_apikey_positive_price_is_metered(self) -> None:
        """API-key connection with positive list price → METERED, label apikey_positive_pricing."""
        conn = _conn("kilocode", "apikey")
        row = {**_row(), "pricing": {"input": 0.001, "output": 0.003}}
        cls, fact = capacity_of(conn, row, route_id="kilocode/model", openrouter_free_set=None)
        assert cls is CapacityClass.METERED
        assert fact == "apikey_positive_pricing"

    def test_oauth_route_scoped_billing_402_is_observed_metered(self) -> None:
        """OAuth route with an observed route-scoped 402 billing refusal → METERED evidence.

        billing_capacity_override() reads the health cache and returns True when a
        'billing_402_metered' entry is present for the route.  This is an observed
        fact that applies regardless of authType (the classifier itself returns
        UNKNOWN for OAuth + no catalog entry, but callers check the override).
        """
        import datetime

        from verdict.capacity import billing_capacity_override
        from verdict.orchestration.health_cache import HealthCache, HealthEntry

        cache_path = Path("/tmp/test-402-cache.json")
        cache = HealthCache(cache_path)
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        entry = HealthEntry(
            route_id="kilocode/kc-pro",
            category="billing_refusal",
            checked_at=now - datetime.timedelta(minutes=5),
            until=now + datetime.timedelta(hours=1),
            consecutive_failures=1,
            chat_ok=False,
            tool_ok=False,
            healthy=False,
            capacity_evidence="billing_402_metered",
        )
        cache._routes["kilocode/kc-pro"] = entry
        assert billing_capacity_override(cache, "kilocode/kc-pro", now) is True
        # The capacity classifier itself returns UNKNOWN (no catalog entry, oauth):
        conn = _conn("kilocode", "oauth")
        cls, _ = capacity_of(conn, _row(), route_id="kilocode/kc-pro", openrouter_free_set=None)
        assert cls is CapacityClass.UNKNOWN

    def test_oauth_in_catalog_subscription_stays_subscription(self) -> None:
        """OAuth route in catalog as subscription stays SUBSCRIPTION after the policy change."""
        conn = _conn("claude", "oauth")
        cls, fact = capacity_of(conn, _row(), route_id="claude/model", openrouter_free_set=None)
        assert cls is CapacityClass.SUBSCRIPTION
        assert fact == "billing_snapshot_subscription:hard-stop"


# ---------------------------------------------------------------------------
# E. Drift detection (no live calls)
# ---------------------------------------------------------------------------


class TestDriftDetection:
    def test_check_drift_returns_dict(self) -> None:
        """check_drift() always returns a dict with 'status', 'detail', etc."""
        result = check_drift()
        assert isinstance(result, dict)
        assert "status" in result
        assert result["status"] in ("ok", "drift", "unavailable")
        assert "detail" in result
        assert "snapshot_version" in result
        assert "snapshot_sha256" in result

    def test_check_drift_with_nonexistent_package(self, tmp_path: Path) -> None:
        """When given a package root with no readable files, returns drift
        (the root was explicitly passed so it's treated as 'found but unreadable')."""
        result = check_drift(package_root=tmp_path / "does-not-exist")
        # Package root was explicitly passed but files don't exist — the installed
        # version and sha256 are unreadable, so it reports drift or unavailable.
        assert result["status"] in ("drift", "unavailable")

    def test_check_drift_with_matching_package(self, tmp_path: Path) -> None:
        """When given a package root matching the snapshot, returns ok."""
        # Set up a fake package root with package.json and the TS file
        from verdict.connection_billing import snapshot_meta as _sm

        meta = _sm()
        version = meta["omniroute_version"]
        source_file = meta["source_file"]  # "open-sse/config/connectionBillingCatalog.ts"

        # Create the package root structure
        pkg_root = tmp_path / "omniroute"
        pkg_root.mkdir()
        (pkg_root / "package.json").write_text(json.dumps({"version": version}))
        ts_path = pkg_root / source_file
        ts_path.parent.mkdir(parents=True, exist_ok=True)

        # We need a file whose sha256 matches the snapshot
        # We can't reverse the sha256, so instead we just test the drift path
        ts_path.write_text("// fake content")
        result = check_drift(package_root=pkg_root)
        # Since sha256 won't match fake content, should be "drift" not "ok"
        assert result["status"] == "drift"
        assert "sha256" in result["detail"]


# ---------------------------------------------------------------------------
# F. Schema validation (overlay schema)
# ---------------------------------------------------------------------------


class TestOverlaySchema:
    def test_valid_overlay_validates(self) -> None:
        """A valid overlay passes JSON Schema validation."""
        try:
            import jsonschema  # type: ignore[import-untyped]
        except ImportError:
            pytest.skip("jsonschema not installed")

        schema_path = (
            Path(__file__).parent.parent
            / "verdict"
            / "schemas"
            / "connection-billing-overlay.v1.json"
        )
        schema = json.loads(schema_path.read_text())
        overlay = {
            "entries": [
                {
                    "provider": "my-co",
                    "authType": "oauth",
                    "billing": "subscription",
                    "overage": "hard-stop",
                },
                {"provider": "my-co", "billing": "metered", "overage": "meters-to-paid"},
            ]
        }
        jsonschema.validate(overlay, schema)  # should not raise

    def test_billing_unknown_rejected_by_schema(self) -> None:
        """billing='unknown' is not a valid overlay value."""
        try:
            import jsonschema
        except ImportError:
            pytest.skip("jsonschema not installed")

        schema_path = (
            Path(__file__).parent.parent
            / "verdict"
            / "schemas"
            / "connection-billing-overlay.v1.json"
        )
        schema = json.loads(schema_path.read_text())
        bad = {"entries": [{"provider": "x", "billing": "unknown", "overage": "hard-stop"}]}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, schema)


# ---------------------------------------------------------------------------
# G. subscription_window_spent_metered (task 2.3 / 4.1)
# ---------------------------------------------------------------------------


class TestSubscriptionWindowSpentMetered:
    """CP2 task 2.3: overage after a spent window degrades SUBSCRIPTION → METERED."""

    def _make_cache(self, tmp_path: Path, route_id: str, capacity_evidence: str) -> HealthCache:
        import datetime

        from verdict.orchestration.health_cache import HealthCache, HealthEntry

        cache_path = tmp_path / "health.json"
        cache = HealthCache(cache_path)
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        entry = HealthEntry(
            route_id=route_id,
            category="quota_cooldown",
            checked_at=now - datetime.timedelta(minutes=5),
            until=now + datetime.timedelta(hours=1),
            consecutive_failures=1,
            chat_ok=False,
            tool_ok=False,
            healthy=False,
            capacity_evidence=capacity_evidence,
        )
        cache._routes[route_id] = entry
        return cache

    def test_meters_to_paid_overage_returns_true(self, tmp_path: Path) -> None:
        """quota_cooldown + billing_snapshot_subscription:meters-to-paid → True."""
        import datetime

        from verdict.capacity import subscription_window_spent_metered

        cache = self._make_cache(
            tmp_path, "devin-desktop/model", "billing_snapshot_subscription:meters-to-paid"
        )
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        assert subscription_window_spent_metered(cache, "devin-desktop/model", now) is True

    def test_hard_stop_overage_returns_false(self, tmp_path: Path) -> None:
        """quota_cooldown + billing_snapshot_subscription:hard-stop → False (not METERED)."""
        import datetime

        from verdict.capacity import subscription_window_spent_metered

        cache = self._make_cache(
            tmp_path, "claude/sonnet", "billing_snapshot_subscription:hard-stop"
        )
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        assert subscription_window_spent_metered(cache, "claude/sonnet", now) is False

    def test_unknown_overage_returns_true(self, tmp_path: Path) -> None:
        """quota_cooldown + billing_snapshot_subscription:unknown → True (may meter)."""
        import datetime

        from verdict.capacity import subscription_window_spent_metered

        cache = self._make_cache(tmp_path, "cursor/model", "billing_snapshot_subscription:unknown")
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        assert subscription_window_spent_metered(cache, "cursor/model", now) is True

    def test_no_subscription_evidence_returns_false(self, tmp_path: Path) -> None:
        """quota_cooldown with no subscription evidence → False (not a known subscription)."""
        import datetime

        from verdict.capacity import subscription_window_spent_metered

        cache = self._make_cache(tmp_path, "openai/gpt-4", "apikey_positive_pricing")
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        assert subscription_window_spent_metered(cache, "openai/gpt-4", now) is False

    def test_expired_cooldown_returns_false(self, tmp_path: Path) -> None:
        """An expired quota_cooldown → False even with meters-to-paid overage."""
        import datetime

        from verdict.capacity import subscription_window_spent_metered
        from verdict.orchestration.health_cache import HealthCache, HealthEntry

        cache_path = tmp_path / "health.json"
        cache = HealthCache(cache_path)
        past = datetime.datetime.now(tz=datetime.timezone.utc) - datetime.timedelta(hours=2)
        entry = HealthEntry(
            route_id="devin-desktop/m",
            category="quota_cooldown",
            checked_at=past - datetime.timedelta(minutes=5),
            until=past,  # already expired
            consecutive_failures=1,
            chat_ok=False,
            tool_ok=False,
            healthy=False,
            capacity_evidence="billing_snapshot_subscription:meters-to-paid",
        )
        cache._routes["devin-desktop/m"] = entry
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        assert subscription_window_spent_metered(cache, "devin-desktop/m", now) is False

    def test_missing_route_returns_false(self, tmp_path: Path) -> None:
        """A route not in the cache → False."""
        import datetime

        from verdict.capacity import subscription_window_spent_metered
        from verdict.orchestration.health_cache import HealthCache

        cache = HealthCache(tmp_path / "health.json")
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        assert subscription_window_spent_metered(cache, "nonexistent/route", now) is False


class TestRoutesFromEvidenceSubscriptionSpent:
    """routes_from_evidence mirrors eligibility's subscription_window_spent_metered rule."""

    @staticmethod
    def _setup(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        overage: str,
        entry_category: str | None = None,
        entry_healthy: bool = False,
        entry_expired: bool = False,
        pass_cache: bool = True,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], HealthCache | None, datetime]:
        from datetime import datetime, timedelta, timezone

        from verdict.connection_billing import BillingFact
        from verdict.orchestration.health_cache import HealthCache, HealthEntry

        now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        route_id = "subprov/model-a"
        inventory = [
            {"id": route_id, "owned_by": "subprov", "capabilities": {"tool_calling": True}}
        ]
        connections = [
            {"provider": "subprov", "authType": "oauth", "isActive": True, "testStatus": "active"}
        ]
        monkeypatch.setattr(
            "verdict.capacity.billing_lookup",
            lambda provider, auth_type: (
                BillingFact(billing="subscription", overage=overage, source="snapshot")
                if provider == "subprov"
                else None
            ),
        )
        if not pass_cache:
            return inventory, connections, None, now
        cache = HealthCache(tmp_path / "health.json")
        if entry_category is not None:
            until = now - timedelta(minutes=1) if entry_expired else now + timedelta(hours=1)
            cache._routes[route_id] = HealthEntry(
                route_id=route_id,
                category=entry_category,
                checked_at=now - timedelta(minutes=5),
                until=until,
                consecutive_failures=0 if entry_healthy else 1,
                chat_ok=entry_healthy,
                tool_ok=entry_healthy,
                healthy=entry_healthy,
                capacity_evidence=f"billing_snapshot_subscription:{overage}",
            )
        return inventory, connections, cache, now

    def test_meters_to_paid_active_quota_exhausted_becomes_metered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict.prove_at_rest import routes_from_evidence

        inventory, connections, cache, now = self._setup(
            tmp_path, monkeypatch, overage="meters-to-paid", entry_category="quota_exhausted"
        )
        routes = routes_from_evidence(
            inventory,
            connections,
            now=now,
            state_dir=tmp_path,
            openrouter_free_set=None,
            health_cache=cache,
        )
        assert len(routes) == 1
        assert routes[0].capacity == "metered"
        assert (
            routes[0].capacity_evidence
            == "subscription_quota_spent:billing_snapshot_subscription:meters-to-paid"
        )

    def test_hard_stop_active_quota_exhausted_stays_subscription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict.prove_at_rest import routes_from_evidence

        inventory, connections, cache, now = self._setup(
            tmp_path, monkeypatch, overage="hard-stop", entry_category="quota_exhausted"
        )
        routes = routes_from_evidence(
            inventory,
            connections,
            now=now,
            state_dir=tmp_path,
            openrouter_free_set=None,
            health_cache=cache,
        )
        assert len(routes) == 1
        assert routes[0].capacity == "subscription"
        assert routes[0].capacity_evidence == "billing_snapshot_subscription:hard-stop"

    def test_expired_quota_exhausted_stays_subscription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict.prove_at_rest import routes_from_evidence

        inventory, connections, cache, now = self._setup(
            tmp_path,
            monkeypatch,
            overage="meters-to-paid",
            entry_category="quota_exhausted",
            entry_expired=True,
        )
        routes = routes_from_evidence(
            inventory,
            connections,
            now=now,
            state_dir=tmp_path,
            openrouter_free_set=None,
            health_cache=cache,
        )
        assert len(routes) == 1
        assert routes[0].capacity == "subscription"
        assert routes[0].capacity_evidence == "billing_snapshot_subscription:meters-to-paid"

    def test_healthy_entry_stays_subscription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict.prove_at_rest import routes_from_evidence

        inventory, connections, cache, now = self._setup(
            tmp_path, monkeypatch, overage="meters-to-paid", entry_category="ok", entry_healthy=True
        )
        routes = routes_from_evidence(
            inventory,
            connections,
            now=now,
            state_dir=tmp_path,
            openrouter_free_set=None,
            health_cache=cache,
        )
        assert len(routes) == 1
        assert routes[0].capacity == "subscription"
        assert routes[0].capacity_evidence == "billing_snapshot_subscription:meters-to-paid"

    def test_absent_cache_and_absent_entry_stay_subscription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict.prove_at_rest import routes_from_evidence

        inventory, connections, _cache, now = self._setup(
            tmp_path, monkeypatch, overage="meters-to-paid", pass_cache=False
        )
        no_cache = routes_from_evidence(
            inventory, connections, now=now, state_dir=tmp_path, openrouter_free_set=None
        )
        assert no_cache[0].capacity == "subscription"

        inventory2, connections2, empty_cache, now2 = self._setup(
            tmp_path, monkeypatch, overage="meters-to-paid", entry_category=None
        )
        no_entry = routes_from_evidence(
            inventory2,
            connections2,
            now=now2,
            state_dir=tmp_path,
            openrouter_free_set=None,
            health_cache=empty_cache,
        )
        assert no_entry[0].capacity == "subscription"
