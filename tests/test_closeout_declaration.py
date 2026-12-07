"""Closeout declarations (D1): schema, loader checks and per-story results."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from verdict.closeout import declaration, execute
from verdict.closeout.declaration import LoadResult

_SECRET = "api_key=sk0123456789abcdef"


def _item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "criterion": "doctor reports the gateway ready",
        "argv": ["doctor", "--json"],
        "expect": '"gateway": "ready"',
        "expect_exit_code": 0,
        "real_state_marker": "gateway http://127.0.0.1:8765",
        "timeout_seconds": 180,
    }
    item.update(overrides)
    return item


def _valid(story: str = "story-one", **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "story": story,
        "kind": "product",
        "author": "verdict-builder",
        "pr": 1308,
        "freshness_window_hours": 1,
        "stays_true_job": "verdict-acceptance",
        "openspec": {"change": "dod-closeout-command"},
        "live": False,
        "acceptance": [_item()],
    }
    data.update(overrides)
    return data


def _write(directory: Path, data: Any, stem: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    name = stem if stem is not None else str(data["story"])
    path = directory / f"{name}.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _load(tmp_path: Path, data: Any, stem: str | None = None) -> LoadResult:
    return declaration.load_declaration(_write(tmp_path, data, stem))


def _fields(result: LoadResult) -> list[str]:
    return [refusal.field for refusal in result.refusals]


class TestDeclaration:
    def test_valid_declaration_is_accepted(self, tmp_path: Path) -> None:
        result = _load(tmp_path, _valid())
        assert result.refusals == ()
        assert result.ok
        decl = result.declaration
        assert decl is not None
        assert decl.story == "story-one"
        assert decl.pr == 1308
        assert decl.freshness_window_hours == 1
        assert decl.openspec_change == "dod-closeout-command"
        assert decl.live is False
        (item,) = decl.acceptance
        assert item.argv == ("doctor", "--json")
        assert item.expect_exit_code == 0
        assert item.timeout_seconds == 180

    def test_window_below_one_hour_is_refused(self, tmp_path: Path) -> None:
        for window in (0.25, 0.99, 0, -1):
            result = _load(tmp_path, _valid(freshness_window_hours=window))
            assert not result.ok, window
            assert result.declaration is None
            assert _fields(result) == ["freshness_window_hours"], window

    @pytest.mark.parametrize(
        "window", [float("nan"), float("inf"), float("-inf"), 8761, 1e9, 1e300, 2**70]
    )
    def test_window_that_is_not_finite_or_representable_is_refused(
        self, tmp_path: Path, window: float
    ) -> None:
        result = _load(tmp_path, _valid(freshness_window_hours=window))

        assert not result.ok
        assert result.declaration is None
        assert _fields(result) == ["freshness_window_hours"]

    @pytest.mark.parametrize("window", [1, 1.5, 24, 8760])
    def test_window_within_bounds_is_a_usable_timedelta(
        self, tmp_path: Path, window: float
    ) -> None:
        from datetime import datetime, timedelta, timezone

        result = _load(tmp_path, _valid(freshness_window_hours=window))

        assert result.ok
        assert result.declaration is not None
        end = datetime(9000, 1, 1, tzinfo=timezone.utc) + timedelta(
            hours=result.declaration.freshness_window_hours
        )
        assert end > datetime(9000, 1, 1, tzinfo=timezone.utc)

    @pytest.mark.parametrize("key", ["shell", "env", "cwd", "binary", "surprise"])
    def test_unknown_key_is_refused(self, tmp_path: Path, key: str) -> None:
        story_level = _load(tmp_path / "a", _valid(**{key: "x"}))
        assert _fields(story_level) == [key]
        data = _valid()
        data["acceptance"][0][key] = "x"
        item_level = _load(tmp_path / "b", data)
        assert _fields(item_level) == [f"acceptance[0].{key}"]
        assert story_level.declaration is None
        assert item_level.declaration is None

    @pytest.mark.parametrize(
        "argv", ["doctor --json", "", [], [1], ["doctor", 3], ["doctor", None], None]
    )
    def test_argv_given_as_a_string_is_refused(self, tmp_path: Path, argv: Any) -> None:
        data = _valid()
        data["acceptance"][0]["argv"] = argv
        result = _load(tmp_path, data)
        assert result.declaration is None
        assert _fields(result) == ["acceptance[0].argv"]

    @pytest.mark.parametrize(
        ("stem", "story"),
        [
            ("story-one", "story-two"),
            ("story-one", "a/b"),
            ("story-one", ".."),
            ("story-one", "../story-one"),
            ("Story-One", "Story-One"),
            ("story-one", "Story-One"),
            ("story-one", ""),
            ("story-one", 7),
        ],
    )
    def test_story_name_must_be_a_plain_name_equal_to_the_file_name(
        self, tmp_path: Path, stem: str, story: Any
    ) -> None:
        result = _load(tmp_path, _valid(story=story), stem=stem)
        assert result.story == stem
        assert result.declaration is None
        assert "story" in _fields(result)

    def test_live_declaration_is_refused(self, tmp_path: Path) -> None:
        for live in (True, "false", 0, None):
            result = _load(tmp_path, _valid(live=live))
            assert result.declaration is None, live
            assert _fields(result) == ["live"], live
        missing = _valid()
        del missing["live"]
        assert _fields(_load(tmp_path, missing)) == ["live"]

    @pytest.mark.parametrize("field", ["expect", "real_state_marker"])
    @pytest.mark.parametrize(
        "text",
        [
            "ready in /home/alice/.verdict",
            "/home/bob",
            _SECRET,
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789",
            "AKIAABCDEFGHIJKLMNOP",
            "HOMEPATH/state-root/gateway",
        ],
    )
    def test_host_path_or_secret_in_the_expectation_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, text: str
    ) -> None:
        monkeypatch.setenv("HOME", "/srv/operator-home")
        text = text.replace("HOMEPATH", "/srv/operator-home")
        data = _valid()
        data["acceptance"][0][field] = text
        result = _load(tmp_path, data)
        assert result.declaration is None
        assert _fields(result) == [f"acceptance[0].{field}"]
        reason = result.refusals[0].reason
        assert "alice" not in reason
        assert "sk0123456789abcdef" not in reason
        assert "operator-home" not in reason

    def test_one_bad_declaration_stops_only_its_own_story(self, tmp_path: Path) -> None:
        _write(tmp_path, _valid("alpha-bad", live=True))
        _write(tmp_path, _valid("beta-good"))
        (tmp_path / "gamma-broken.yaml").write_text("story: [unclosed\n", encoding="utf-8")
        results = declaration.load_declarations(tmp_path)
        by_story = {result.story: result for result in results}
        assert [result.story for result in results] == ["alpha-bad", "beta-good", "gamma-broken"]
        assert by_story["alpha-bad"].declaration is None
        assert _fields(by_story["alpha-bad"]) == ["live"]
        assert by_story["beta-good"].ok
        assert by_story["gamma-broken"].declaration is None
        assert not by_story["gamma-broken"].ok
        assert sum(1 for result in results if not result.ok) == 2


class TestLoaderChecks:
    """Checks beyond the eight scenarios: the allowlist, the shape of the file."""

    def test_argv_the_allowlist_refuses_is_named(self, tmp_path: Path) -> None:
        for argv in (["route"], ["doctor", "--fix"], ["doctor", "--no-ref"], ["orchestrate"]):
            data = _valid()
            data["acceptance"][0]["argv"] = argv
            result = _load(tmp_path, data)
            assert result.declaration is None, argv
            assert _fields(result) == ["acceptance[0].argv"], argv
            assert argv[-1] in result.refusals[0].reason

    def test_eligibility_argv_is_accepted(self, tmp_path: Path) -> None:
        data = _valid()
        data["acceptance"][0]["argv"] = ["eligibility", "--no-refresh", "--json"]
        assert _load(tmp_path, data).ok

    def test_second_item_is_named_by_index(self, tmp_path: Path) -> None:
        data = _valid()
        data["acceptance"].append(_item(timeout_seconds=601))
        result = _load(tmp_path, data)
        assert _fields(result) == ["acceptance[1].timeout_seconds"]

    @pytest.mark.parametrize("timeout", [0, 601, 1.5, "60"])
    def test_timeout_outside_one_to_600_is_refused(self, tmp_path: Path, timeout: Any) -> None:
        data = _valid()
        data["acceptance"][0]["timeout_seconds"] = timeout
        assert _fields(_load(tmp_path, data)) == ["acceptance[0].timeout_seconds"]

    def test_timeout_of_600_is_accepted(self, tmp_path: Path) -> None:
        data = _valid()
        data["acceptance"][0]["timeout_seconds"] = 600
        assert _load(tmp_path, data).ok

    @pytest.mark.parametrize("kind", ["repo-tooling", "Product", None])
    def test_only_product_kind_is_accepted(self, tmp_path: Path, kind: Any) -> None:
        assert _fields(_load(tmp_path, _valid(kind=kind))) == ["kind"]

    def test_missing_field_is_named(self, tmp_path: Path) -> None:
        for field in ("author", "pr", "stays_true_job", "openspec", "acceptance"):
            data = _valid()
            del data[field]
            assert _fields(_load(tmp_path, data)) == [field], field
        data = _valid()
        del data["acceptance"][0]["real_state_marker"]
        assert _fields(_load(tmp_path, data)) == ["acceptance[0].real_state_marker"]

    def test_empty_acceptance_is_refused(self, tmp_path: Path) -> None:
        assert _fields(_load(tmp_path, _valid(acceptance=[]))) == ["acceptance"]

    def test_not_applicable_openspec_is_accepted(self, tmp_path: Path) -> None:
        data = _valid(openspec={"status": "not_applicable", "reason": "no behaviour changed"})
        decl = _load(tmp_path, data).declaration
        assert decl is not None
        assert decl.openspec_change is None
        assert decl.openspec_not_applicable == "no behaviour changed"

    def test_openspec_with_both_forms_is_refused(self, tmp_path: Path) -> None:
        data = _valid(openspec={"change": "x-y", "status": "not_applicable", "reason": "r" * 12})
        assert _fields(_load(tmp_path, data)) == ["openspec"]

    @pytest.mark.parametrize("pr", [0, -3, "1308", 1.5, True])
    def test_pr_must_be_a_positive_integer(self, tmp_path: Path, pr: Any) -> None:
        assert _fields(_load(tmp_path, _valid(pr=pr))) == ["pr"]

    def test_duplicate_key_is_refused_naming_the_key(self, tmp_path: Path) -> None:
        text = yaml.safe_dump(_valid()) + "pr: 1\n"
        path = tmp_path / "story-one.yaml"
        path.write_text(text, encoding="utf-8")
        result = declaration.load_declaration(path)
        assert result.declaration is None
        assert _fields(result) == ["pr"]

    @pytest.mark.parametrize("text", ["", "- a\n- b\n", "just text\n", "story: [unclosed\n"])
    def test_file_that_is_not_a_mapping_is_refused(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "story-one.yaml"
        path.write_text(text, encoding="utf-8")
        result = declaration.load_declaration(path)
        assert result.declaration is None
        assert _fields(result) == ["file"]

    def test_undecodable_file_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "story-one.yaml"
        path.write_bytes(b"story: \xff\xfe\n")
        result = declaration.load_declaration(path)
        assert _fields(result) == ["file"]

    def test_python_object_tags_are_not_constructed(self, tmp_path: Path) -> None:
        path = tmp_path / "story-one.yaml"
        path.write_text("story: !!python/object/apply:os.getcwd []\n", encoding="utf-8")
        result = declaration.load_declaration(path)
        assert result.declaration is None
        assert _fields(result) == ["file"]

    def test_missing_directory_has_no_stories(self, tmp_path: Path) -> None:
        assert declaration.load_declarations(tmp_path / "absent") == []

    def test_only_yaml_files_are_stories(self, tmp_path: Path) -> None:
        _write(tmp_path, _valid())
        (tmp_path / "notes.txt").write_text("not a story", encoding="utf-8")
        assert [r.story for r in declaration.load_declarations(tmp_path)] == ["story-one"]

    def test_refusal_does_not_echo_a_secret_from_a_wrong_typed_field(self, tmp_path: Path) -> None:
        data = _valid(author=_SECRET * 1, pr=_SECRET)
        result = _load(tmp_path, data)
        for refusal in result.refusals:
            assert "sk0123456789abcdef" not in refusal.reason
            assert "sk0123456789abcdef" not in refusal.field

    def test_loaded_declaration_is_immutable_and_not_aliased(self, tmp_path: Path) -> None:
        data = _valid()
        decl = _load(tmp_path, copy.deepcopy(data)).declaration
        assert decl is not None
        with pytest.raises(AttributeError):
            decl.pr = 2  # type: ignore[misc]
        assert isinstance(decl.acceptance, tuple)
        assert isinstance(decl.acceptance[0].argv, tuple)

    def test_schema_requires_the_same_fields_the_loader_builds(self) -> None:
        schema = dict(declaration._schema())
        assert schema["additionalProperties"] is False
        item = schema["properties"]["acceptance"]["items"]
        assert item["additionalProperties"] is False
        assert schema["properties"]["freshness_window_hours"]["minimum"] == 1
        assert item["properties"]["timeout_seconds"]["maximum"] == 600
        assert schema["properties"]["live"]["const"] is False
        assert schema["properties"]["kind"]["const"] == "product"


class TestOneScrub:
    """Load-time refusal and run-time judging use the same function (task 6.2 owns it)."""

    def test_declaration_keeps_no_second_scrub(self) -> None:
        assert not hasattr(declaration, "scrub")
        assert not hasattr(declaration, "_HOME_PATH")

    @pytest.mark.parametrize(
        "text",
        [
            "see foo/home/x",  # embedded paths are rewritten at run time too
            "xx/srv/operator-home/y",
            "/home/alice/.verdict",
            "/srv/operator-home/state",
            "plain words",
            "AKIAABCDEFGHIJKLMNOP",
        ],
    )
    def test_refusal_agrees_with_the_run_time_scrub(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
    ) -> None:
        monkeypatch.setenv("HOME", "/srv/operator-home")
        data = _valid()
        data["acceptance"][0]["expect"] = text
        refused = _load(tmp_path, data).declaration is None
        assert refused == (execute.scrub_text(text) != text)

    def test_loader_calls_the_executors_function(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Looked up on the module at call time, so a replacement is seen by the loader.
        monkeypatch.setattr(
            execute, "scrub_text", lambda text, home=None: text.replace("MAGIC-marker", "x")
        )
        data = _valid()
        data["acceptance"][0]["real_state_marker"] = "MAGIC-marker"
        result = _load(tmp_path, data)
        assert result.declaration is None
        assert _fields(result) == ["acceptance[0].real_state_marker"]
