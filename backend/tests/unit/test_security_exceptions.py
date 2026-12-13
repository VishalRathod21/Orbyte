"""The image hardening and the vulnerability-scan exceptions stay narrow and reviewable."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs here

REPO = Path(__file__).resolve().parents[3]
EXCEPTIONS = REPO / "deploy" / "security" / "trivy-exceptions.yaml"
README = REPO / "deploy" / "security" / "README.md"
DOCKERFILES = [
    REPO / "deploy" / "docker" / "backend.Dockerfile",
    REPO / "deploy" / "cloud-demo" / "api.Dockerfile",
    REPO / "Dockerfile",
]
CI = REPO / ".github" / "workflows" / "ci.yml"

# The longest an exception may run before it has to be reviewed again.
MAX_VALIDITY = dt.timedelta(days=120)
SETUID_PROGRAMS = [
    "/usr/bin/chage", "/usr/bin/chfn", "/usr/bin/chsh", "/usr/bin/expiry", "/usr/bin/gpasswd",
    "/usr/bin/mount", "/usr/bin/newgrp", "/usr/bin/passwd", "/usr/bin/su", "/usr/bin/umount",
    "/usr/sbin/unix_chkpwd",
]  # fmt: skip


def _entries() -> list[dict[str, Any]]:
    document = yaml.safe_load(EXCEPTIONS.read_text(encoding="utf-8"))
    # Vulnerabilities only: no misconfiguration, secret or licence exceptions.
    assert list(document) == ["vulnerabilities"]
    entries = document["vulnerabilities"]
    assert isinstance(entries, list)
    assert entries
    return entries


def test_every_exception_is_one_cve_limited_to_named_packages() -> None:
    entries = _entries()
    ids = [entry["id"] for entry in entries]
    assert len(ids) == len(set(ids)), "one entry per CVE"
    for entry in entries:
        assert set(entry) == {"id", "purls", "expired_at", "statement"}, entry["id"]
        assert re.fullmatch(r"CVE-\d{4}-\d{4,}", str(entry["id"])), entry["id"]
        purls = entry["purls"]
        assert isinstance(purls, list), entry["id"]
        assert purls, entry["id"]
        assert len(purls) == len(set(purls)), entry["id"]
        for purl in purls:
            # An exact Debian binary package name: no wildcard, no bare type or namespace.
            assert re.fullmatch(r"pkg:deb/debian/[a-z0-9][a-z0-9+.-]+", purl), (entry["id"], purl)


def test_every_exception_expires_and_records_its_review() -> None:
    reviewed_dates = []
    for entry in _entries():
        statement = " ".join(str(entry["statement"]).split())
        for part in ("Disposition: ", "Severity: ", "Reference: https://", "Source package: ",
                     "Reported for: ", "Reason: ", "Evidence: ", "Reviewed: ",
                     "the owner must re-approve"):  # fmt: skip
            assert part in statement, (entry["id"], part)
        assert str(entry["id"]).lower() in statement, entry["id"]
        disposition = re.search(r"Disposition: ([a-z ]+)\.", statement)
        assert disposition is not None, entry["id"]
        assert disposition.group(1) in {"mitigated", "not reachable", "not applicable"}
        # Every package the entry covers is named with its reviewed version.
        for purl in entry["purls"]:
            name = purl.rsplit("/", 1)[1]
            assert re.search(rf"(?:: |; ){re.escape(name)} \S+[;.]", statement), (entry["id"], name)
        reviewed = re.search(r"Reviewed: (\d{4}-\d{2}-\d{2})\.", statement)
        assert reviewed is not None, entry["id"]
        reviewed_on = dt.date.fromisoformat(reviewed.group(1))
        expires = entry["expired_at"]
        assert isinstance(expires, dt.date), entry["id"]
        assert reviewed_on < expires <= reviewed_on + MAX_VALIDITY, entry["id"]
        reviewed_dates.append(reviewed_on)
    assert reviewed_dates


def test_the_readme_lists_exactly_the_excepted_cves() -> None:
    readme = README.read_text(encoding="utf-8")
    table = readme[readme.index("## Exceptions in force") : readme.index("## Reviewing")]
    assert sorted(set(re.findall(r"CVE-\d{4}-\d+", table))) == sorted(
        str(entry["id"]) for entry in _entries()
    )


def test_ci_keeps_the_fix_available_gate_free_of_exceptions() -> None:
    """Two scans: the first fails on anything with a fix and reads no exception file, the second
    includes findings without a fix and accepts only the reviewed exceptions."""
    ci = CI.read_text(encoding="utf-8")
    job = ci[ci.index("  image:\n") : ci.index("  frontend:\n")]
    first, second = job.split("uses: aquasecurity/trivy-action@")[1:3]
    first = first[: first.index("      - name:")]
    second = second[: second.index("      - name:")]
    for step in (first, second):
        assert "image-ref: nexus-backend:dev" in step
        assert "severity: CRITICAL,HIGH" in step
        assert 'exit-code: "1"' in step
    assert "ignore-unfixed: true" in first
    assert "trivyignores" not in first
    assert "ignore-unfixed: false" in second
    assert "trivyignores: deploy/security/trivy-exceptions.yaml" in second
    assert "ignore-policy" not in job


def test_the_images_clear_setuid_from_named_programs_and_check_for_others() -> None:
    for dockerfile in DOCKERFILES:
        text = dockerfile.read_text(encoding="utf-8")
        assert "ARG PYTHON_IMAGE=python:3.12-slim-trixie\n" in text, dockerfile.name
        step = text[text.index("RUN chmod u-s,g-s") :]
        step = step[: step.index("\n\n")]
        named = re.findall(r"/usr/s?bin/[a-z_]+", step[: step.index("&&")])
        assert named == SETUID_PROGRAMS, dockerfile.name
        # After the last package change, and still as root.
        assert text.index("apt-get upgrade") < text.index("RUN chmod u-s,g-s"), dockerfile.name
        assert text.index("RUN chmod u-s,g-s") < text.index("USER 10001:10001"), dockerfile.name
        assert r"find / -xdev -type f \( -perm -4000 -o -perm -2000 \)" in step, dockerfile.name
        assert "exit 1" in step, dockerfile.name
