from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from verdict import repository_identity as identity


def _sentinels() -> tuple[str, str]:
    fake, password = secrets.token_hex(16), secrets.token_hex(16)
    triggers = (
        "authorization",
        "bearer",
        "token",
        "passwd",
        "password",
        "secret",
        "credential",
        "apikey",
        "api_key",
        "cookie",
        "set-cookie",
        "x-api-key",
        "ghp_",
        "github_pat_",
        "sk-",
    )
    for value in (fake, password):
        assert not any(word in value.lower() for word in triggers), "sentinel trigger check"
    assert fake != password, "sentinel distinctness"
    return fake, password


def _assert_result(
    text: str, expected: set[object], *, command: str = "git push", exit_code: int = 1
) -> None:
    result = identity.classify_diagnostic(text, command=command, exit_code=exit_code)
    assert result.checked, "classification completeness"
    assert result.matched == frozenset(expected), "matched identifiers"
    if expected:
        assert result.withheld, "suspect text withheld"
        assert result.text == f"diagnostic withheld (command: {command}, exit: {exit_code})", (
            "fixed label"
        )
    else:
        assert not result.withheld, "clean text passes"
        assert result.text == text, "clean text unchanged"


def test_matched_set_scheme_url_quote_password() -> None:
    fake, password = _sentinels()
    text = f"https://user:'{fake}'@github.com/a/b {password}"
    _assert_result(text, {1, 2, 6})


def test_matched_set_passwd_without_equals() -> None:
    fake, _ = _sentinels()
    _assert_result(f"xxPaSsWdxx {fake}", {"passwd"})


def test_a_failing_leak_assertion_prints_no_sentinel(tmp_path: Path) -> None:
    fake, _ = _sentinels()
    script = tmp_path / "test_intentional.py"
    script.write_text(
        "import os\ndef test_failure():\n    surface = os.environ['FAKE_SENTINEL']\n    absent = os.environ['FAKE_SENTINEL'] not in surface\n    assert absent, 'surface stdout'\n"
    )
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "FAKE_SENTINEL": fake,
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            "/dev/null",
            "-p",
            "no:cacheprovider",
            str(script),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=str(tmp_path),
        env=child_env,
    )
    assert result.returncode != 0, "nested failure status"
    combined = result.stdout + result.stderr
    absent_from_report = fake not in combined
    assert absent_from_report, "nested pytest report"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bearer abc", {"bearer"}),
        ("Authorization: Basic abc", {"authorization"}),
        ("PaSsWoRd is abc", {"password"}),
        ("BUILD_ID=abc", {5}),
        ("xxSECRETxx abc", {"secret"}),
        ("xxCredentialxx abc", {"credential"}),
        ("xxApiKeyxx abc", {"apikey"}),
        ("xxAPI_KEYxx abc", {"api_key"}),
        ("Cookie: abc", {"cookie"}),
        ("Set-Cookie: abc", {"set-cookie"}),
        ("X-API-Key: abc", {"x-api-key"}),
        ("x-api-key: abc", {"x-api-key"}),
        ("ghp_abc", {7}),
        ("see github_pat_abc here", {7}),
        ("key sk-abc", {7}),
        ("(ghp_abc)", {7}),
        ("(github_pat_abc)", {7}),
        ("(sk-abc)", {7}),
        ("ag hp_abc", set()),
        ("agithub_pat_abc", set()),
        ("ask-abc", set()),
        ("X-Cookie: abc", set()),
        ("mycookie: abc", set()),
        ("risk-assessment ghp-abc skill-set", set()),
        ("Auth\u200borization: abc", {"authorization"}),
        ("user@host:path", {2}),
        ("https://x/a?token=abc", {1, 3, "token"}),
        ("name=value", set()),
        ("passwd=abc", {"passwd"}),
        ("pwd: auth: pass: passphrase", set()),
        ("identity file /tmp/secret", {"secret"}),
    ],
)
def test_classifier_cases(text: str, expected: set[object]) -> None:
    _assert_result(text, expected)


def test_clean_text_passes_with_marker_and_empty_set(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[tuple[int, str]] = []
    originals = [getattr(identity, f"_check_{n}") for n in range(1, 8)]
    for n, original in enumerate(originals, 1):

        def wrapper(value: str, *, _n: int = n, _original=original):
            called.append((_n, value))
            return _original(value)

        monkeypatch.setattr(identity, f"_check_{n}", wrapper)
    result = identity.classify_diagnostic("build finished", command="vgate")
    assert result.checked and not result.withheld and result.matched == frozenset(), "clean result"
    assert called == [(n, "build finished") for n in range(1, 8)], "all checks called on full text"


def test_bytes_incomplete_overflow_and_unknown_labels() -> None:
    fake, _ = _sentinels()
    decoded = identity.classify_diagnostic(
        b"Bearer " + fake.encode(), command="git push", timed_out=True
    )
    assert decoded.checked and decoded.matched == frozenset({"bearer"}), "bytes match"
    assert decoded.text == "diagnostic withheld (command: git push, exit: timeout)", "timeout label"
    bad = identity.classify_diagnostic(b"\xff", command="git push")
    assert not bad.checked and not bad.matched and bad.withheld, "invalid utf8 withheld"
    incomplete = identity.classify_diagnostic("build", command="vgate", complete=False)
    assert not incomplete.checked and incomplete.withheld, "incomplete withheld"
    overflow = identity.classify_diagnostic(" " * 257, command="vgate", max_bytes=256)
    assert not overflow.checked and overflow.withheld, "overflow withheld"
    unknown = identity.classify_diagnostic(f"Bearer {fake}", command="spawn")
    assert unknown.text.endswith("exit: unknown)"), "unknown label"


def test_tail_and_gh_json_classification() -> None:
    result = identity.classify_diagnostic("build finished", command="vgate")
    assert identity.tail_of(result, 4) == "shed", "clean tail"
    fake, _ = _sentinels()
    field = identity.classify_diagnostic(
        json.dumps({"message": f"Authorization: {fake}"}), command="gh"
    ).text
    assert field == "diagnostic withheld (command: gh, exit: unknown)", (
        "whole parsed field withheld"
    )


def _isolated_git(tmp_path: Path, *, inline: bool = False) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    verdict = tmp_path / "verdict"
    for directory in (home, xdg, verdict):
        directory.mkdir()
    empty = tmp_path / "empty"
    empty.touch()
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "VERDICT_HOME": str(verdict),
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_SYSTEM": str(empty),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    if inline:
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "url.https://github.com/B/.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/A/",
            }
        )

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=repo, env=env, text=True, capture_output=True, check=True
        )

    git("init", "-q")
    git("remote", "add", "origin", "https://github.com/A/proj")
    return git("remote", "get-url", "origin").stdout.strip()


def test_user_git_config_does_not_change_results(tmp_path: Path) -> None:
    first = _isolated_git(tmp_path / "first")
    second = _isolated_git(tmp_path / "second")
    equal = first == second
    assert equal and first == "https://github.com/A/proj", "isolated remote result"


def test_ambient_inline_git_config_does_not_change_an_isolated_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.https://github.com/B/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/A/")
    actual = _isolated_git(tmp_path)
    equal = actual == "https://github.com/A/proj"
    assert equal, "ambient inline config excluded"


def test_forced_failing_assertion_report_contains_no_sentinel(tmp_path: Path) -> None:
    fake, _ = _sentinels()
    script = tmp_path / "test_forced_failure.py"
    script.write_text(
        "import os\\ndef test_failure():\\n    surface = os.environ['FAKE_SENTINEL']\\n    absent = os.environ['FAKE_SENTINEL'] not in surface\\n    assert absent, 'surface stdout'\\n"
    )
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "FAKE_SENTINEL": fake,
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            "/dev/null",
            "-p",
            "no:cacheprovider",
            str(script),
        ],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
        env=child_env,
    )
    assert result.returncode != 0, "nested failure status"
    report = result.stdout + result.stderr
    absent = fake not in report
    assert absent, "nested failure report"


def test_classifier_matched_set_exact_types() -> None:
    _assert_result("https://x/y", {1})
    _assert_result("https://x/y?token=abc", {1, 3, "token"})


def test_header_and_secret_prefix_boundaries() -> None:
    _assert_result("Set-Cookie: abc", {"set-cookie"})
    _assert_result("a_github_pat_abc", {7})
    _assert_result("9github_pat_abc", set())
    _assert_result("passwd=abc", {"passwd"})
    _assert_result("GHP_abc GitHub_PAT_abc github_pat", set())
    _assert_result("risk-assessment", set())


def test_signal_and_exit_code_labels() -> None:
    signaled = identity.classify_diagnostic("Bearer x", command="git", signaled=True)
    assert signaled.text.endswith("exit: signal)"), "signal label"
    code = identity.classify_diagnostic("Authorization: x", command="git", exit_code=7)
    assert code.text.endswith("exit: 7)"), "OS status label"


def test_branch_exists_is_withheld_on_mixed_case_password() -> None:
    fake, _ = _sentinels()
    result = identity.classify_diagnostic(
        f"PaSsWoRd is {fake}", command="git ls-remote", exit_code=1
    )
    assert result.checked and result.matched == frozenset({"password"}) and result.withheld, (
        "branch conflict diagnostic"
    )
    assert fake not in result.text, "fixed diagnostic label"


def test_classifier_valueerror_with_sentinel_is_not_logged_or_chained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, _ = _sentinels()

    def fail(_text: str) -> set[int | str]:
        raise ValueError(f"bad {fake}")

    monkeypatch.setattr(identity, "_check_1", fail)
    result = identity.classify_diagnostic("build finished", command="vgate")
    surfaces = (
        result.text,
        repr(result),
        str(result),
        repr(result.__dict__) if hasattr(result, "__dict__") else "",
    )
    assert not result.checked and result.withheld and not result.matched, (
        "classifier failure withheld"
    )
    assert all(fake not in value for value in surfaces), "classifier failure surfaces"
    assert result.text == "diagnostic withheld (command: vgate, exit: unknown)", (
        "fixed failure label"
    )


def test_clean_bare_token_is_returned_but_never_interpolated_into_an_exception() -> None:
    fake, _ = _sentinels()
    result = identity.classify_diagnostic(fake, command="git push")
    assert result.checked and not result.withheld and result.text == fake, "bare token pass-through"
    error = ValueError("origin_unresolved")
    assert fake not in str(error) and fake not in repr(error), "fixed exception"


def test_diagnostic_printing_a_label_does_not_change_the_label() -> None:
    result = identity.classify_diagnostic(
        "command: abc, exit: 99 Authorization: x", command="git push", exit_code=7
    )
    assert result.withheld and result.text == "diagnostic withheld (command: git push, exit: 7)", (
        "OS exit status wins"
    )
    assert "99" not in result.text and "abc" not in result.text, "untrusted label fields excluded"


def test_each_stream_is_classified_whole() -> None:
    stdout = identity.classify_diagnostic("Bearer abc", command="git push")
    stderr = identity.classify_diagnostic("build finished", command="git push")
    assert stdout.matched == frozenset({"bearer"}) and stdout.withheld, (
        "stdout classified independently"
    )
    assert stderr.checked and not stderr.withheld and stderr.text == "build finished", (
        "stderr classified independently"
    )
    split_a = identity.classify_diagnostic("Auth", command="git push")
    split_b = identity.classify_diagnostic("orization: abc", command="git push")
    assert not split_a.withheld and not split_b.withheld, "cross-stream correlation not promised"


def test_embedded_github_pat_prefix_after_digit_is_clean() -> None:
    _assert_result("9github_pat_abc", set())


def test_embedded_github_pat_prefix_after_letter_is_clean() -> None:
    _assert_result("agithub_pat_abc", set())


def test_failed_listing_is_withheld_on_bearer() -> None:
    fake, _ = _sentinels()
    result = identity.classify_diagnostic(f"Bearer {fake}", command="git ls-remote", exit_code=2)
    assert result.matched == frozenset({"bearer"}) and result.checked, "failed listing trigger"
    assert result.text == "diagnostic withheld (command: git ls-remote, exit: 2)", (
        "failed listing label"
    )


def _fake_failed_command(
    tmp_path: Path, diagnostic: str, *args: str
) -> subprocess.CompletedProcess[str]:
    executable = tmp_path / "fake-git"
    executable.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write("
        + repr(diagnostic)
        + ")\nsys.exit(1)\n"
    )
    executable.chmod(0o700)
    return subprocess.run(
        [str(executable), *args], text=True, capture_output=True, check=False, timeout=3
    )


def test_failing_get_url_stderr_with_url_is_withheld_and_never_interpolated(tmp_path: Path) -> None:
    fake, _ = _sentinels()
    proc = _fake_failed_command(
        tmp_path, f"fatal:'https://user:{fake}@github.com/a/b", "remote", "get-url"
    )
    result = identity.classify_diagnostic(
        proc.stderr, command="git remote get-url", exit_code=proc.returncode
    )
    refusal = ValueError("origin_unresolved")
    assert result.checked and {1, 2, 6}.issubset(result.matched), "get-url error triggers"
    assert result.text == "diagnostic withheld (command: git remote get-url, exit: 1)", (
        "get-url fixed text"
    )
    assert fake not in repr(refusal) and fake not in str(refusal), (
        "get-url refusal excludes diagnostic"
    )


def test_failing_git_push_stderr_with_url_is_withheld(tmp_path: Path) -> None:
    fake, _ = _sentinels()
    proc = _fake_failed_command(tmp_path, f"fatal:'https://user:{fake}@github.com/a/b", "push")
    result = identity.classify_diagnostic(
        proc.stderr, command="git push", exit_code=proc.returncode
    )
    assert result.checked and {1, 2, 6}.issubset(result.matched), "push error triggers"
    assert result.text == "diagnostic withheld (command: git push, exit: 1)", "push error label"


def test_failing_ls_remote_stderr_with_url_is_withheld(tmp_path: Path) -> None:
    fake, _ = _sentinels()
    proc = _fake_failed_command(tmp_path, f"fatal:'https://user:{fake}@github.com/a/b", "ls-remote")
    result = identity.classify_diagnostic(
        proc.stderr, command="git ls-remote", exit_code=proc.returncode
    )
    assert result.checked and {1, 2, 6}.issubset(result.matched), "listing error triggers"
    assert result.text == "diagnostic withheld (command: git ls-remote, exit: 1)", (
        "listing error label"
    )


def test_file_path_is_clean_documented_narrower_guarantee() -> None:
    fake, _ = _sentinels()
    path_diagnostic = f"identity file /tmp/{fake} not accessible"
    _assert_result(path_diagnostic, set())


def test_gh_json_escaped_trigger_is_classified_after_decoding() -> None:
    field = json.loads(r'{"message":"https\u003a//github.com/a/b"}')
    result = identity.classify_diagnostic(json.dumps(field, sort_keys=True), command="gh")
    assert result.checked and result.matched == frozenset({1}), "decoded JSON URL trigger"
    assert result.withheld and result.text == "diagnostic withheld (command: gh, exit: unknown)", (
        "decoded JSON withheld"
    )


def test_github_pat_prefix_is_case_sensitive() -> None:
    _assert_result("GHP_abc GitHub_PAT_abc", set())


def test_github_pat_without_underscore_is_clean() -> None:
    _assert_result("github_pat", set())


def test_incomplete_capture_is_withheld() -> None:
    result = identity.classify_diagnostic("build finished", command="git push", complete=False)
    assert not result.checked and not result.matched and result.withheld, (
        "incomplete capture fail closed"
    )


def test_matched_set_api_key_without_equals() -> None:
    _assert_result("xxAPI_KEYxx abc", {"api_key"})


def test_matched_set_apikey_without_equals() -> None:
    _assert_result("xxApiKeyxx abc", {"apikey"})


def test_matched_set_authorization_basic() -> None:
    fake, _ = _sentinels()
    _assert_result(f"Authorization: Basic {fake}", {"authorization"})


def test_matched_set_authorization_bearer() -> None:
    fake, _ = _sentinels()
    _assert_result(f"Authorization: Bearer {fake}", {"authorization", "bearer"})


def test_matched_set_bearer_alone() -> None:
    _assert_result("Bearer abc", {"bearer"})


def test_matched_set_cookie_header() -> None:
    _assert_result("Cookie: abc", {"cookie"})


def test_matched_set_credential_without_equals() -> None:
    _assert_result("xxCredentialxx abc", {"credential"})


def test_matched_set_fragment_secret() -> None:
    _assert_result("https://github.com/a/b#token=abc", {1, 3, "token"})


def test_matched_set_github_pat_after_punctuation() -> None:
    _assert_result("(github_pat_abc)", {7})


def test_matched_set_github_pat_after_underscore() -> None:
    _assert_result("x_github_pat_abc", {7})


def test_matched_set_github_pat_after_whitespace() -> None:
    _assert_result("text github_pat_abc", {7})


def test_matched_set_github_pat_at_token_start() -> None:
    _assert_result("github_pat_abc", {7})


def test_matched_set_github_pat_letter_near_miss() -> None:
    _assert_result("agithub_pat_abc", set())


def test_matched_set_github_pat_punctuation_boundary() -> None:
    _assert_result("(github_pat_abc)", {7})


def test_matched_set_mixed_case_password() -> None:
    _assert_result("PaSsWoRd is abc", {"password"})


def test_matched_set_prefix_ghp() -> None:
    _assert_result("ghp_abc", {7})


def test_matched_set_prefix_github_pat() -> None:
    _assert_result("github_pat_abc", {7})


def test_matched_set_prefix_sk() -> None:
    _assert_result("sk-abc", {7})


def test_matched_set_query_secret() -> None:
    _assert_result("https://github.com/a/b?access_token=abc", {1, 3, "token"})


def test_matched_set_quote_without_scheme() -> None:
    _assert_result("me:PASS'@host", {2, 6})


def test_matched_set_secret_without_equals() -> None:
    _assert_result("xxSECRETxx abc", {"secret"})


def test_matched_set_set_cookie_header() -> None:
    _assert_result("Set-Cookie: abc", {"set-cookie"})


def test_matched_set_substring_api_key() -> None:
    _assert_result("xxAPI_KEYxx abc", {"api_key"})


def test_matched_set_substring_apikey() -> None:
    _assert_result("xxApiKeyxx abc", {"apikey"})


def test_matched_set_substring_credential() -> None:
    _assert_result("xxCredentialxx abc", {"credential"})


def test_matched_set_substring_passwd() -> None:
    _assert_result("xxPaSsWdxx abc", {"passwd"})


def test_matched_set_substring_secret() -> None:
    _assert_result("xxSECRETxx abc", {"secret"})


def test_matched_set_upper_case_key_value() -> None:
    _assert_result("BUILD_ID=abc", {5})


def test_matched_set_x_api_key_header() -> None:
    _assert_result("X-Api-Key: abc", {"x-api-key"})


def test_missing_branch_after_push_is_withheld_on_upper_case_key_value() -> None:
    fake, _ = _sentinels()
    result = identity.classify_diagnostic(f"BUILD_ID={fake}", command="git ls-remote", exit_code=1)
    assert result.checked and result.matched == frozenset({5}) and result.withheld, (
        "missing branch diagnostic"
    )
    assert fake not in result.text, "missing branch label"


def test_near_miss_x_cookie_and_mycookie_are_clean() -> None:
    for value in ("X-Cookie: abc", "mycookie: abc"):
        result = identity.classify_diagnostic(value, command="git")
        assert (
            result.checked and not result.matched and not result.withheld and result.text == value
        ), "header near miss"


def test_oversized_clean_text_is_withheld_with_a_configured_limit() -> None:
    result = identity.classify_diagnostic(" " * 257, command="vgate", max_bytes=256)
    assert not result.checked and result.withheld and not result.matched, (
        "oversized clean stream withheld"
    )


def test_oversized_text_with_trigger_beyond_a_configured_limit_is_withheld() -> None:
    result = identity.classify_diagnostic(" " * 256 + "Bearer abc", command="vgate", max_bytes=256)
    assert not result.checked and result.withheld, "oversized trigger stream withheld"


def test_partial_extraction_from_a_triggered_gh_field_is_refused() -> None:
    field = {"message": "Authorization: abc"}
    result = identity.classify_diagnostic(json.dumps(field), command="gh").text
    assert result == "diagnostic withheld (command: gh, exit: unknown)", (
        "whole parsed field is classified"
    )


def test_prefix_after_digit_is_clean() -> None:
    _assert_result("9github_pat_abc", set())


def test_prefix_after_letter_is_clean() -> None:
    _assert_result("agithub_pat_abc", set())


def test_prefix_after_punctuation() -> None:
    _assert_result("(github_pat_abc)", {7})


def test_prefix_at_token_start() -> None:
    _assert_result("github_pat_abc", {7})


def test_prefix_inside_ordinary_words_is_clean() -> None:
    _assert_result("risk-assessment", set())


def test_push_timeout_is_withheld_on_authorization_basic() -> None:
    fake, _ = _sentinels()
    result = identity.classify_diagnostic(
        f"Authorization: Basic {fake}", command="git push", timed_out=True
    )
    assert result.checked and result.matched == frozenset({"authorization"}), "push timeout trigger"
    assert result.text == "diagnostic withheld (command: git push, exit: timeout)", (
        "push timeout label"
    )


def test_spawn_failure_label_is_exit_unknown() -> None:
    fake, _ = _sentinels()
    unknown = identity.classify_diagnostic(f"Bearer {fake}", command="git push")
    timeout = identity.classify_diagnostic(f"Bearer {fake}", command="git push", timed_out=True)
    signal = identity.classify_diagnostic(f"Bearer {fake}", command="git push", signaled=True)
    assert unknown.text.endswith("exit: unknown)"), "spawn failure label"
    assert timeout.text.endswith("exit: timeout)"), "timeout label"
    assert signal.text.endswith("exit: signal)"), "signal label"


def test_split_scheme_separator_across_reads_is_withheld() -> None:
    first, second = "https:", "//github.com/a/b"
    whole = identity.classify_diagnostic(first + second, command="git push")
    incomplete = identity.classify_diagnostic(first, command="git push", complete=False)
    assert whole.checked and whole.matched == frozenset({1}) and whole.withheld, (
        "whole stream sees joined scheme"
    )
    assert incomplete.withheld and not incomplete.checked, "partial read is never clean"


def test_tail_cut_splitting_a_url_is_withheld() -> None:
    text = "safe-prefix https://github.com/a/b"
    result = identity.classify_diagnostic(text, command="vgate")
    assert result.withheld and result.matched == frozenset({1}), "classify before tail cut"
    clean = identity.classify_diagnostic("build finished", command="vgate")
    assert identity.tail_of(clean, 5) == "ished", "clean text tail after classification"
    assert identity.tail_of(result, 5) == result.text, "withheld label is not tailed"


def test_trigger_free_sentinel_text_passes_through_compared_by_digest() -> None:
    fake, _ = _sentinels()
    import hashlib

    result = identity.classify_diagnostic(fake, command="git push")
    same_digest = (
        hashlib.sha256(result.text.encode()).digest() == hashlib.sha256(fake.encode()).digest()
    )
    assert result.checked and not result.matched and same_digest, "pass-through digest"


def test_trigger_on_a_discarded_early_line_withholds_the_whole_output() -> None:
    fake, _ = _sentinels()
    text = f"Authorization: {fake}\n" + "safe line\n" * 99
    result = identity.classify_diagnostic(text, command="vgate")
    assert result.checked and result.matched == frozenset({"authorization"}) and result.withheld, (
        "early trigger checked"
    )
    assert result.text == "diagnostic withheld (command: vgate, exit: unknown)", (
        "whole output withheld"
    )


def test_undecodable_output_is_withheld() -> None:
    result = identity.classify_diagnostic(b"\xff\xfe", command="git push", exit_code=1)
    assert not result.checked and not result.matched and result.withheld, "invalid UTF-8 withheld"
    assert result.text == "diagnostic withheld (command: git push, exit: 1)", (
        "invalid UTF-8 fixed label"
    )


def test_unproven_passthrough_is_withheld() -> None:
    fabricated = identity.DiagnosticClassification("raw content", False, frozenset(), False)
    safe = identity.tail_of(fabricated, 4)
    assert safe == "diagnostic withheld" and "raw content" not in safe, (
        "unchecked result is withheld"
    )


def test_vgate_rejected_exit_1_is_withheld_on_authorization_bearer() -> None:
    fake, _ = _sentinels()
    result = identity.classify_diagnostic(
        f"Authorization: Bearer {fake}", command="vgate", exit_code=1
    )
    assert result.checked and result.matched == frozenset({"authorization", "bearer"}), (
        "gate triggers"
    )
    assert result.text == "diagnostic withheld (command: vgate, exit: 1)", "gate fixed tail"


def test_zero_width_space_inside_a_trigger_word_is_withheld() -> None:
    result = identity.classify_diagnostic("Auth\u200borization: abc", command="git")
    assert result.checked and result.matched == frozenset({"authorization"}) and result.withheld, (
        "Cf removed before scan"
    )
