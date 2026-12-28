"""The built wheel ships only runtime package files.

Test fixtures, the TypeScript client SDK and stray docs once shipped inside
``verdict/`` because hatch packages the whole directory. This test builds the
wheel the way ``tests/test_flagship_demo.py`` does and checks every entry
against an allowlist of roots and file types, and then against a deny-list.
"""

from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).parents[1]

ALLOWED_PACKAGE_SUFFIXES = {".py", ".json", ".typed", ".md"}

# The ai-memory lifecycle client ships inside the root wheel as ``verdict_memory``
# (force-included from packages/verdict-memory). It is the only source of that
# import name; nothing in ``verdict/`` imports it yet.
ALLOWED_VERDICT_MEMORY_ROOTS = {"verdict_memory"}

# Exact non-suffix package data the runtime reads from the installed package.
ALLOWED_PACKAGE_FILES: set[str] = {
    # RS1 stop rule is YAML (D18 shape) and ships with the default bench fixtures.
    "verdict/data/benchmarks/fixtures/research-pack-stop-rule.yaml"
}

# Each shipped demo module must be a documented entry point or a runtime import of one.
ALLOWED_DEMO_MODULES = {
    # `verdict quickstart` (README quickstart block).
    "verdict/flagship_demo.py",
    # `python -m verdict.routing_demo` (docs/benchmarks/routing-demo.md).
    "verdict/routing_demo.py",
    # Imported by verdict.routing_demo for its --recorded and --mock modes.
    "verdict/routing_demo_capture.py",
    "verdict/routing_demo_mock.py",
}

DENY_RULES: dict[str, Callable[[PurePosixPath], bool]] = {
    "TypeScript source (*.ts)": lambda path: path.suffix == ".ts",
    "ES module script (*.mjs)": lambda path: path.suffix == ".mjs",
    "tests/ directory": lambda path: "tests" in path.parts[:-1],
    "TypeScript client SDK (npm package)": lambda path: path.parts[:2] == ("verdict", "client-sdk"),
    "Markdown outside verdict/data/ and verdict_memory/vectors/": lambda path: (
        path.suffix == ".md"
        and path.parts[:2] != ("verdict", "data")
        and path.parts[:2] != ("verdict_memory", "vectors")
    ),
}


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("uv") is None:
        pytest.skip("uv is required to build the wheel")
    out_dir = tmp_path_factory.mktemp("wheel")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir), str(ROOT)],
        check=True,
        capture_output=True,
        text=True,
    )
    (wheel,) = out_dir.glob("verdict_core-*.whl")
    return wheel


@pytest.fixture(scope="module")
def wheel_entries(built_wheel: Path) -> list[PurePosixPath]:
    with zipfile.ZipFile(built_wheel) as archive:
        return [PurePosixPath(name) for name in archive.namelist() if not name.endswith("/")]


def test_wheel_entries_match_the_allowlist(wheel_entries: list[PurePosixPath]) -> None:
    unexpected = [
        str(path)
        for path in wheel_entries
        if not fnmatch.fnmatch(path.parts[0], "verdict_core-*.dist-info")
        and path.parts[0] not in ALLOWED_VERDICT_MEMORY_ROOTS
        and not (path.parts[0] == "verdict" and path.suffix in ALLOWED_PACKAGE_SUFFIXES)
        and str(path) not in ALLOWED_PACKAGE_FILES
    ]
    assert not unexpected, f"wheel ships files outside the allowlist: {unexpected}"


@pytest.mark.parametrize("rule", sorted(DENY_RULES))
def test_wheel_has_no_denied_entries(wheel_entries: list[PurePosixPath], rule: str) -> None:
    denied = [str(path) for path in wheel_entries if DENY_RULES[rule](path)]
    assert not denied, f"wheel ships {rule}: {denied}"


def test_installed_wheel_reads_the_ocr_pin_without_a_checkout(
    built_wheel: Path, tmp_path: Path
) -> None:
    """``verdict doctor`` and ``verdict setup`` read the ocr pin from the installed package."""
    from tests.test_ocr_release import read_pin_from
    from verdict import ocr_release

    site = tmp_path / "site-packages"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(site)
    assert not (site / ".github").exists()
    where, pin = read_pin_from(site, cwd=tmp_path)
    assert where == site / "verdict" / "ocr_release.py"
    assert pin == ocr_release.ocr_pin()


# Runs the doctor ocr row and the setup ocr action from the extracted wheel. The
# HostEnvironment is the one ``from_host()`` builds; only ``which`` (no ocr on
# PATH) and ``fetch`` (bytes that cannot match the pin; no network) are replaced.
_OCR_HOST_STEPS = """
import dataclasses, json, sys
sys.path.insert(0, sys.argv[1])
from verdict import setup_host
fetched = []
def fetch(url):
    fetched.append(url)
    return b"not the pinned asset"
env = dataclasses.replace(
    setup_host.HostEnvironment.from_host(), which=lambda name: None, fetch=fetch
)
problems = setup_host._observe(env, setup_host.OCR)
result = setup_host.run_host_action(setup_host._action(setup_host.OCR, problems), env)
print(json.dumps({
    "module": setup_host.__file__,
    "row": setup_host._ocr_row(env),
    "problems": problems,
    "fetched": fetched,
    "result": {"status": result["status"], "note": result["note"]},
}))
"""


def test_installed_wheel_runs_the_ocr_doctor_row_and_setup_action(
    built_wheel: Path, tmp_path: Path
) -> None:
    """Live defect, end to end: doctor and setup run from the wheel with no checkout."""
    import json
    import os
    import sys

    from verdict import ocr_release

    version, digest = ocr_release.ocr_pin()
    site = tmp_path / "site-packages"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(site)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OMNIROUTE", "VERDICT_OMNIROUTE", "XDG_"))
    }
    env.update(HOME=str(home), VERDICT_HOME=str(home / "state"), VERDICT_RECEIPTS_DB=":memory:")
    run = subprocess.run(
        [sys.executable, "-I", "-c", _OCR_HOST_STEPS, str(site)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    seen = json.loads(run.stdout.splitlines()[-1])
    assert Path(seen["module"]) == site / "verdict" / "setup_host.py"
    missing = f"not on PATH; verdict.ocr_release pins {version}"
    assert seen["row"]["status"] == "failed"
    assert seen["row"]["detail"] == f"{missing}; repair: verdict setup --apply --allow host.ocr"
    assert seen["problems"] == [missing]
    assert seen["fetched"] == [ocr_release.OCR_ASSET_URL.format(version=version)]
    assert seen["result"]["status"] == "failed"
    assert digest in seen["result"]["note"] and "nothing installed" in seen["result"]["note"]
    assert not ocr_release.install_target(home).exists()


def test_wheel_demo_modules_are_documented_entry_points(wheel_entries: list[PurePosixPath]) -> None:
    demos = {str(path) for path in wheel_entries if fnmatch.fnmatch(path.name, "*_demo*.py")}
    assert demos == ALLOWED_DEMO_MODULES, (
        "a *_demo*.py module ships without being a documented entry point; move test-only "
        "fixtures under tests/, or update ALLOWED_DEMO_MODULES with the documented command"
    )


def test_installed_wheel_imports_verdict_memory_without_a_checkout(
    built_wheel: Path, tmp_path: Path
) -> None:
    """The ai-memory client must import from the installed wheel alone.

    ``verdict_memory`` is force-included from ``packages/verdict-memory``; a
    missing or partial include would leave the mandatory memory backend
    unreachable on an installed control plane. This test extracts the wheel to
    a temp site-packages and imports every public module from it with a clean
    interpreter (no PYTHONPATH, no source checkout on sys.path).
    """
    import json
    import os
    import sys

    site = tmp_path / "site-packages"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(site)

    env = {
        key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    script = f"""
import sys, json
sys.path.insert(0, {str(site)!r})
import verdict_memory
import verdict_memory.client
import verdict_memory.contracts
import verdict_memory.fake
import verdict_memory.mirror
import verdict_memory.outbox
import verdict_memory.policy
import verdict_memory.provider
print(json.dumps({{
    "module": verdict_memory.__file__,
    "client": verdict_memory.client.AiMemoryClient.__name__,
    "contracts": verdict_memory.contracts.LifecycleEvent.__name__,
}}))
"""
    run = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    seen = json.loads(run.stdout.splitlines()[-1])
    assert Path(seen["module"]).is_relative_to(site)
    assert seen["client"] == "AiMemoryClient"
    assert seen["contracts"] == "LifecycleEvent"


def test_wheel_ships_verdict_memory_parity_vectors(wheel_entries: list[PurePosixPath]) -> None:
    """The same-byte golden vectors and generator must ship for parity consumers."""
    names = {str(path) for path in wheel_entries}
    required = {
        "verdict_memory/vectors/golden/lifecycle-event-v1/manifest.json",
        "verdict_memory/vectors/golden/lifecycle-event-v1/SHA256SUMS",
        "verdict_memory/vectors/golden/lifecycle-event-v1/README.md",
        "verdict_memory/scripts/gen_golden_vectors.py",
        "verdict_memory/vectors/lifecycle_event_v1_minimal.json",
        "verdict_memory/vectors/lifecycle_event_v1_numeric.json",
        "verdict_memory/vectors/lifecycle_event_v1_unicode_optional.json",
        "verdict_memory/py.typed",
    }
    missing = required - names
    assert not missing, f"wheel missing verdict_memory parity data: {sorted(missing)}"


# A literal operator home directory (``/home/<name>``) in shipped code or data
# leaks the build host's layout and makes path logic look at another user's home.
_HOST_HOME = re.compile(rb"/home/[A-Za-z0-9_][A-Za-z0-9_.-]*")


def test_wheel_package_files_have_no_host_home_paths(built_wheel: Path) -> None:
    with zipfile.ZipFile(built_wheel) as archive:
        leaks = [
            name
            for name in archive.namelist()
            if name.startswith(("verdict/", "verdict_memory/"))
            and _HOST_HOME.search(archive.read(name))
        ]
    assert not leaks, f"wheel files contain a /home/<name>/ literal: {leaks}"


# The sdist holds the package and the sources the wheel force-includes, plus the
# readme, license and changelog. Everything else is repository-only.
ALLOWED_SDIST_ROOTS = {
    "verdict",
    "benchmarks",
    "packages",
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "pyproject.toml",
    ".gitignore",
    "PKG-INFO",
}
ALLOWED_SDIST_PREFIXES = (
    "benchmarks/fixtures/",
    "packages/verdict-memory/src/verdict_memory/",
    "packages/verdict-memory/vectors/golden/",
    "packages/verdict-memory/scripts/gen_golden_vectors.py",
)
# Today the sdist unpacks to about 7.6 MB; it once shipped 150 MB of repository content.
MAX_SDIST_UNPACKED_BYTES = 15_000_000


@pytest.fixture(scope="module")
def built_sdist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("uv") is None:
        pytest.skip("uv is required to build the sdist")
    out_dir = tmp_path_factory.mktemp("sdist")
    subprocess.run(
        ["uv", "build", "--sdist", "--out-dir", str(out_dir), str(ROOT)],
        check=True,
        capture_output=True,
        text=True,
    )
    (sdist,) = out_dir.glob("verdict_core-*.tar.gz")
    return sdist


def test_sdist_ships_only_package_sources(built_sdist: Path) -> None:
    with tarfile.open(built_sdist) as archive:
        members = [m for m in archive.getmembers() if m.isfile()]
    paths = [PurePosixPath(*PurePosixPath(m.name).parts[1:]) for m in members]
    unexpected = [
        str(path)
        for path in paths
        if path.parts[0] not in ALLOWED_SDIST_ROOTS
        or (
            path.parts[0] in {"benchmarks", "packages"}
            and not str(path).startswith(ALLOWED_SDIST_PREFIXES)
        )
        or path.parts[:2] == ("verdict", "client-sdk")
    ]
    assert not unexpected, f"sdist ships repository-only files: {unexpected[:20]}"
    total = sum(m.size for m in members)
    assert total < MAX_SDIST_UNPACKED_BYTES, f"sdist unpacks to {total} bytes"


def test_wheel_built_from_the_sdist_matches_the_direct_wheel(
    built_sdist: Path, wheel_entries: list[PurePosixPath], tmp_path: Path
) -> None:
    """The sdist must carry every source the wheel force-includes."""
    out_dir = tmp_path / "from-sdist"
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir), str(built_sdist)],
        check=True,
        capture_output=True,
        text=True,
    )
    (wheel,) = out_dir.glob("verdict_core-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        from_sdist = sorted(name for name in archive.namelist() if not name.endswith("/"))
    assert from_sdist == sorted(str(path) for path in wheel_entries)
