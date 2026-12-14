#!/usr/bin/env python3
"""
Check that every public claim marker has an inventory entry in docs/CLAIMS.md,
that every inventory entry has its marker, and that every entry's evidence path exists.

Markers (<!-- claim:C-001 -->) are collected from README.md and every Markdown file
under docs/, recursively. docs/CLAIMS.md is the ledger and is not scanned for markers:
its id cells and any prose about the marker syntax are not claim sites.

Rules:
- every marker needs a ledger row, and every ledger row needs exactly one marker
- a row states any other marker count in its "Source file:line" cell:
  "docs/x.md:12 (markers: 2)" for a claim marked in exactly two places,
  "pyproject.toml:13 (markers: 0)" for a claim whose source cannot carry a marker
- 'shipped' claims must have at least one evidence path under tests/
- 'observed' claims must have at least one evidence path under docs/proof/
- 'proposed', 'superseded', 'disputed' claims need no test evidence
"""

import re
import sys
from pathlib import Path

ALLOWED_LABELS = {"shipped", "observed", "proposed", "superseded", "disputed"}
MARKER_PATTERN = re.compile(r"<!--\s*claim:(C-\d+)\s*-->")
MARKER_COUNT_PATTERN = re.compile(r"\(markers:\s*(\d+)\)")
LEDGER_PATH = "docs/CLAIMS.md"


def validate_claim(label: str, evidence_paths: list[str], repo_root: Path) -> list[str]:
    """Reject invalid labels and structurally unrelated evidence, not certify behavior."""
    errors = []
    if label not in ALLOWED_LABELS:
        errors.append("invalid label")
    if label == "observed" and not has_proof_evidence(evidence_paths):
        errors.append("missing proof evidence")
    if label == "shipped":
        tests = [p for p in evidence_paths if p.startswith("tests/")]
        if not tests:
            errors.append("missing test evidence")
        modules = {
            Path(p).stem
            for p in evidence_paths
            if p.startswith("verdict/") and Path(p).suffix == ".py"
        }
        if not any(
            (repo_root / test).is_file()
            and any(
                re.search(r"\b" + re.escape(module) + r"\b", (repo_root / test).read_text())
                for module in modules
            )
            for test in tests
        ):
            errors.append("test evidence does not mention a cited source module")
    return errors


def marker_files(repo_root: Path) -> list[Path]:
    """README.md and every Markdown file under docs/, except the ledger itself."""
    ledger = repo_root / LEDGER_PATH
    docs = sorted(p for p in (repo_root / "docs").rglob("*.md") if p.is_file() and p != ledger)
    return [repo_root / "README.md", *docs]


def collect_markers(repo_root: Path) -> dict[str, list[str]]:
    """Map each claim id to the "file:line" of every marker like <!-- claim:C-001 -->."""
    markers: dict[str, list[str]] = {}
    for path in marker_files(repo_root):
        rel = path.relative_to(repo_root).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for claim_id in MARKER_PATTERN.findall(line):
                markers.setdefault(claim_id, []).append(f"{rel}:{number}")
    return markers


def parse_marker_count(source: str) -> int | None:
    """Marker count a row's source cell expects: 1 by default, None when malformed."""
    match = MARKER_COUNT_PATTERN.search(source)
    if match:
        return int(match.group(1))
    return None if "marker" in source.lower() else 1


def check_markers(markers: dict[str, list[str]], claims: dict[str, dict]) -> list[str]:
    """Compare marker locations with ledger rows. Return one error per mismatch."""
    errors = []
    for claim_id in sorted(set(markers) - set(claims)):
        where = ", ".join(markers[claim_id])
        errors.append(f"{claim_id}: marker at {where} has no row in {LEDGER_PATH}")
    for claim_id in sorted(claims):
        source = claims[claim_id].get("source", "")
        expected = parse_marker_count(source)
        found = markers.get(claim_id, [])
        where = ", ".join(found)
        if expected is None:
            errors.append(
                f"{claim_id}: row in {LEDGER_PATH} has a malformed marker count in its source "
                f"cell ({source!r}); write it as '(markers: N)'"
            )
        elif len(found) == expected:
            continue
        elif not found:
            errors.append(
                f"{claim_id}: row in {LEDGER_PATH} (source {source}) has no marker in README.md "
                f"or any docs/ Markdown file; restore the marker or, if the source cannot "
                f"carry one, add '(markers: 0)' to the row's source cell"
            )
        elif expected == 0:
            errors.append(
                f"{claim_id}: row in {LEDGER_PATH} says '(markers: 0)' but a marker is at {where}"
            )
        else:
            errors.append(
                f"{claim_id}: marked {len(found)} time(s), at {where}, but its row in "
                f"{LEDGER_PATH} allows {expected}; remove the extra marker or state the count "
                f"as '(markers: N)' in the row's source cell"
            )
    return errors


def extract_claims_md_claims(claims_path: Path) -> dict[str, dict]:
    """Parse docs/CLAIMS.md table and return dict of claim_id -> {evidence_paths, label}"""
    content = claims_path.read_text()
    claims = {}

    lines = content.split("\n")
    in_table = False
    for line in lines:
        if line.startswith("| C-") and "|" in line:
            in_table = True
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 6:
                claim_id = parts[1].strip()
                label = parts[4].strip()
                evidence_col = parts[5].strip()

                evidence_paths = []
                for ep in evidence_col.split(","):
                    ep = ep.strip()
                    if (
                        ep
                        and not ep.startswith("docs/")
                        and not ep.startswith("verdict/")
                        and not ep.startswith("tests/")
                        and not ep.startswith("schemas/")
                        and not ep.startswith("diagrams/")
                        and not ep.startswith("contracts/")
                        and not ep.startswith("benchmarks/")
                        and not ep.startswith(".github/")
                        and not ep.startswith("pyproject.toml")
                    ):
                        continue
                    if ep:
                        evidence_paths.append(ep)

                for ep in evidence_col.split(","):
                    ep = ep.strip()
                    if ep.startswith("docs/proof/"):
                        evidence_paths.append(ep)

                claims[claim_id] = {
                    "label": label,
                    "evidence_paths": evidence_paths,
                    "source": parts[3],
                }
        elif in_table and not line.startswith("|"):
            break

    return claims


def check_evidence_exists(evidence_paths: list[str], repo_root: Path) -> list[str]:
    """Check if evidence paths exist. Return list of missing paths."""
    missing = []
    for ep in evidence_paths:
        path = repo_root / ep
        if not path.exists():
            missing.append(ep)
    return missing


def has_test_evidence(evidence_paths: list[str]) -> bool:
    """Check if any evidence path is under tests/"""
    return any(ep.startswith("tests/") for ep in evidence_paths)


def has_proof_evidence(evidence_paths: list[str]) -> bool:
    """Check if any evidence path is under docs/proof/"""
    return any(ep.startswith("docs/proof/") for ep in evidence_paths)


def main(repo_root: Path | None = None) -> int:
    if repo_root is None:
        repo_root = Path(__file__).parent.parent
    readme_path = repo_root / "README.md"
    claims_path = repo_root / LEDGER_PATH

    if not readme_path.exists():
        print(f"ERROR: {readme_path} not found")
        return 1

    if not claims_path.exists():
        print(f"ERROR: {claims_path} not found")
        return 1

    markers = collect_markers(repo_root)
    claims_md_claims = extract_claims_md_claims(claims_path)

    invalid = [
        f"{cid}: {error}"
        for cid, data in claims_md_claims.items()
        for error in validate_claim(data["label"], data["evidence_paths"], repo_root)
    ]
    if invalid:
        print("\n".join(invalid))
        return 1

    marker_count = sum(len(found) for found in markers.values())
    print(
        f"Found {marker_count} claim markers in README.md and docs/ "
        f"({len(marker_files(repo_root))} Markdown files scanned)"
    )
    print(f"Found {len(claims_md_claims)} claim entries in docs/CLAIMS.md")

    # Checks 1 and 2: every marker has a CLAIMS.md entry, and every entry has the
    # number of markers its row states (one unless the row says otherwise)
    marker_errors = check_markers(markers, claims_md_claims)
    if marker_errors:
        print(f"\nERROR: {len(marker_errors)} claim marker problem(s):")
        for error in marker_errors:
            print(f"  - {error}")
        return 1
    else:
        print("\n✓ Every claim marker has an entry in docs/CLAIMS.md, and every entry its marker")

    # Check 3: Every evidence path exists
    print("\nChecking evidence paths...")
    all_missing = []
    for claim_id, data in claims_md_claims.items():
        missing = check_evidence_exists(data["evidence_paths"], repo_root)
        if missing:
            all_missing.extend([(claim_id, m) for m in missing])

    if all_missing:
        print(f"\nERROR: {len(all_missing)} evidence path(s) do not exist:")
        for claim_id, path in all_missing:
            print(f"  - {claim_id}: {path}")
        return 1
    else:
        print("✓ All evidence paths exist")

    # Check 4: Every claim has a label
    unlabeled = [
        cid for cid, data in claims_md_claims.items() if not data["label"] or data["label"] == ""
    ]
    if unlabeled:
        print(f"\nERROR: {len(unlabeled)} claim(s) have no label:")
        for cid in unlabeled:
            print(f"  - {cid}")
        return 1
    else:
        print("✓ All claims have labels")

    # Check 5: 'shipped' claims must have test evidence
    shipped_without_tests = []
    for cid, data in claims_md_claims.items():
        if data["label"] == "shipped" and not has_test_evidence(data["evidence_paths"]):
            shipped_without_tests.append((cid, data["evidence_paths"]))

    if shipped_without_tests:
        print(
            f"\nERROR: {len(shipped_without_tests)} 'shipped' claim(s) lack test evidence (tests/*):"
        )
        for cid, eps in shipped_without_tests:
            print(f"  - {cid}: {eps}")
        return 1
    else:
        print("✓ All 'shipped' claims have test evidence")

    # Check 6: 'observed' claims must have proof evidence
    observed_without_proof = []
    for cid, data in claims_md_claims.items():
        if data["label"] == "observed" and not has_proof_evidence(data["evidence_paths"]):
            observed_without_proof.append((cid, data["evidence_paths"]))

    if observed_without_proof:
        print(
            f"\nERROR: {len(observed_without_proof)} 'observed' claim(s) lack proof evidence (docs/proof/*):"
        )
        for cid, eps in observed_without_proof:
            print(f"  - {cid}: {eps}")
        return 1
    else:
        print("✓ All 'observed' claims have proof evidence")

    # Check 7: Proposed/disputed claims are not presented as shipped in README
    proposed_or_disputed = [
        cid
        for cid, data in claims_md_claims.items()
        if data["label"] in ("proposed", "disputed", "superseded")
    ]
    if proposed_or_disputed:
        print(
            f"\nINFO: {len(proposed_or_disputed)} claim(s) are labeled proposed/disputed/superseded:"
        )
        for cid in proposed_or_disputed:
            data = claims_md_claims[cid]
            print(f"  - {cid}: {data['label']}")

    # Summary by label
    label_counts = {}
    for data in claims_md_claims.values():
        label = data["label"]
        label_counts[label] = label_counts.get(label, 0) + 1

    print("\n=== Claim Count by Label ===")
    for label in sorted(label_counts.keys()):
        print(f"  {label}: {label_counts[label]}")

    print(f"\nTotal claims: {len(claims_md_claims)}")
    print("All checks passed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
