"""Integration test shards: list one shard's files, or check the manifest.

    uv run --project backend python scripts/integration_shards.py files 3
    uv run --project backend python scripts/integration_shards.py check

The integration suite is too long for one CI job, so CI runs it as several jobs. The manifest
backend/tests/integration/ci_shards.toml assigns every test file to exactly one shard.

`files N` prints the files of shard N, one per line, in manifest order (paths relative to
backend/).

`check` fails when:

  * a tests/integration/**/test_*.py file is in no shard, or in more than one;
  * the manifest names a file that does not exist;
  * the number of shards differs from --expect-shards (when given);
  * the shards together do not collect exactly the tests that `pytest tests/integration`
    collects (compared per test function, so nothing can be lost or run twice).

`check --no-collect` skips the last comparison; it needs only the standard library.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
SUITE = "tests/integration"
MANIFEST = BACKEND / SUITE / "ci_shards.toml"


def load() -> dict[int, list[str]]:
    data = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
    return {int(name): list(body["files"]) for name, body in data["shards"].items()}


def collect(targets: list[str]) -> list[str]:
    """Tests pytest would run for these targets, with the options the CI job uses.

    One entry per collected test, named file::function without the parameter id: a few tests
    are parametrized with values generated at import, so their full ids differ on every
    collection, while the number of cases per function does not.
    """
    result = subprocess.run(  # noqa: S603 - fixed command, arguments from the manifest
        [sys.executable, "-m", "pytest", *targets, "-m", "integration", "--collect-only", "-q",
         "-p", "no:cacheprovider"],
        cwd=BACKEND, capture_output=True, text=True, check=False,
    )  # fmt: skip
    if result.returncode != 0:
        sys.stderr.write(result.stdout[-4000:] + result.stderr[-4000:])
        raise SystemExit(
            f"pytest collection failed for {targets[0]} ... (exit {result.returncode})"
        )
    return [line.split("[", 1)[0] for line in result.stdout.splitlines() if "::" in line]


def check(expect_shards: int | None, with_collection: bool) -> int:
    shards = load()
    problems: list[str] = []

    if sorted(shards) != list(range(1, len(shards) + 1)):
        problems.append(f"shards must be numbered 1..N without gaps, found {sorted(shards)}")
    if expect_shards is not None and len(shards) != expect_shards:
        problems.append(f"the workflow runs {expect_shards} shards, the manifest has {len(shards)}")

    listed = Counter(path for files in shards.values() for path in files)
    on_disk = {p.relative_to(BACKEND).as_posix() for p in (BACKEND / SUITE).rglob("test_*.py")}
    problems += [f"listed {n} times: {path}" for path, n in sorted(listed.items()) if n > 1]
    problems += [f"in no shard: {path}" for path in sorted(on_disk - set(listed))]
    problems += [f"listed but missing: {path}" for path in sorted(set(listed) - on_disk)]
    problems += [f"shard {n} is empty" for n, files in sorted(shards.items()) if not files]

    if problems:
        print("\n".join(problems))
        return 1
    print(f"{len(listed)} test files, each in exactly one of {len(shards)} shards")

    if with_collection:
        whole = collect([SUITE])
        split: list[str] = []
        for number, files in sorted(shards.items()):
            ids = collect(files)
            print(f"shard {number}: {len(files)} files, {len(ids)} tests")
            split += ids
        if Counter(split) != Counter(whole):
            lost = sorted((Counter(whole) - Counter(split)).elements())
            extra = sorted((Counter(split) - Counter(whole)).elements())
            print(f"the shards collect {len(split)} tests, the whole suite {len(whole)}")
            print("\n".join([f"not in any shard: {t}" for t in lost[:20]]))
            print("\n".join([f"collected twice or unknown: {t}" for t in extra[:20]]))
            return 1
        print(f"the shards collect the same {len(whole)} tests as the whole suite")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    files = commands.add_parser("files", help="print the files of one shard")
    files.add_argument("shard", type=int)
    checker = commands.add_parser("check", help="check the manifest")
    checker.add_argument("--expect-shards", type=int, default=None)
    checker.add_argument("--no-collect", action="store_true")
    args = parser.parse_args()

    if args.command == "files":
        shards = load()
        if args.shard not in shards:
            raise SystemExit(f"no shard {args.shard}; the manifest has {sorted(shards)}")
        print("\n".join(shards[args.shard]))
        return 0
    return check(args.expect_shards, with_collection=not args.no_collect)


if __name__ == "__main__":
    sys.exit(main())
