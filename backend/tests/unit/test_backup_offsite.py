"""Milestone 7.3 (deployment preparation): deploy/backup/nexus_backup_offsite.py, offline parts.

The upload, read-back and fetch paths are exercised against a local S3-compatible store in the
rehearsal (docs/reports/milestone-7-3, section 14); here: request signing, set selection, the
listing logic, credentials and the refusals that need no network.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "backup" / "nexus_backup_offsite.py"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("nexus_backup_offsite", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["nexus_backup_offsite"] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def _set(directory: Path, stamp: str, *, verified: bool = True, body: bytes = b"dump") -> Path:
    dump = directory / f"nexus-{stamp}.dump"
    dump.write_bytes(body)
    manifest = {
        "verified": verified,
        "sha256": hashlib.sha256(body).hexdigest(),
        "size_bytes": len(body),
    }
    (directory / f"nexus-{stamp}.json").write_text(json.dumps(manifest), encoding="utf-8")
    return dump


def test_signature_matches_the_published_aws_example(tool: ModuleType) -> None:
    # "GET Object" from the Amazon S3 Signature Version 4 examples (public test credentials).
    signed = tool.sign(
        "GET",
        "examplebucket.s3.amazonaws.com",
        "/test.txt",
        {},
        {"Range": "bytes=0-9"},
        hashlib.sha256(b"").hexdigest(),
        region="us-east-1",
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        now=dt.datetime(2013, 5, 24, tzinfo=dt.UTC),
    )
    assert signed["x-amz-date"] == "20130524T000000Z"
    assert signed["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_the_newest_verified_and_intact_set_is_chosen(tool: ModuleType, tmp_path: Path) -> None:
    assert tool.newest_verified(tmp_path) is None
    old = _set(tmp_path, "20261201T020000Z", body=b"old")
    _set(tmp_path, "20261203T020000Z", verified=False)  # a failed run is never uploaded
    damaged = _set(tmp_path, "20261204T020000Z", body=b"good")
    damaged.write_bytes(b"changed after the backup")  # no longer matches its manifest
    (tmp_path / "nexus-notes.json").write_text("{}", encoding="utf-8")  # not one of ours
    found = tool.newest_verified(tmp_path)
    assert found is not None
    assert found[0] == old
    newest = _set(tmp_path, "20261202T020000Z", body=b"newer")
    assert tool.newest_verified(tmp_path)[0] == newest


def test_remote_sets_need_both_objects_and_our_names(tool: ModuleType) -> None:
    keys = [
        ("nexus-20261204T020000Z.dump.gpg", 900),
        ("nexus-20261204T020000Z.offsite.json", 300),
        ("nexus-20261205T020000Z.dump.gpg", 910),  # upload interrupted before its manifest
        ("nexus-20261205T020000Z.dump", 5),  # never ours: nothing plain is uploaded
        ("nexus-other.dump.gpg", 1),
    ]
    sets = tool.remote_sets(keys)
    assert sets == {
        "nexus-20261204T020000Z": {"cipher": 900, "manifest": 300},
        "nexus-20261205T020000Z": {"cipher": 910},
    }


def test_credentials_come_from_a_file_or_the_environment_never_arguments(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NEXUS_BACKUP_STORE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("NEXUS_BACKUP_STORE_SECRET_ACCESS_KEY", raising=False)
    with pytest.raises(tool.OffsiteError, match="no credentials"):
        tool.read_credentials(None)
    creds = tmp_path / "store.env"
    creds.write_text(
        "# comment\nACCESS_KEY_ID = abc\nSECRET_ACCESS_KEY=s3cr3t=with=equals\n", encoding="utf-8"
    )
    assert tool.read_credentials(creds) == ("abc", "s3cr3t=with=equals")
    monkeypatch.setenv("NEXUS_BACKUP_STORE_ACCESS_KEY_ID", "env-id")
    monkeypatch.setenv("NEXUS_BACKUP_STORE_SECRET_ACCESS_KEY", "env-secret")
    assert tool.read_credentials(None) == ("env-id", "env-secret")
    options = [
        a for p in ("upload", "list", "fetch") for a in ("--secret", "--passphrase", "--access-key")
    ]
    for option in options:
        with pytest.raises(SystemExit):
            tool.main(["list", "--endpoint", "https://s3.invalid", "--bucket", "b", option, "x"])


def test_plain_http_is_refused_and_errors_carry_no_secret(
    tool: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    store = tool.Store("http://127.0.0.1:1", "bucket", "us-east-1", "id", "top-secret-value")
    with pytest.raises(tool.OffsiteError, match="must be https"):
        tool.list_keys(store)
    creds = tmp_path / "store.env"
    creds.write_text("ACCESS_KEY_ID=id\nSECRET_ACCESS_KEY=top-secret-value\n", encoding="utf-8")
    # Nothing listens on this port: the failure is reported without the key or the secret.
    code = tool.main(
        [
            "list",
            "--endpoint",
            "https://127.0.0.1:1",
            "--bucket",
            "b",
            "--credentials-file",
            str(creds),
        ]
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "could not be reached" in err
    assert "top-secret-value" not in err


def test_upload_refuses_when_there_is_nothing_verified(tool: ModuleType, tmp_path: Path) -> None:
    _set(tmp_path, "20261204T020000Z", verified=False)
    store = tool.Store("https://127.0.0.1:1", "bucket", "us-east-1", "id", "secret")
    with pytest.raises(tool.OffsiteError, match="no verified backup"):
        tool.upload(store, tmp_path, tmp_path / "pass.txt")


def test_fetch_refuses_a_damaged_manifest_or_ciphertext_without_a_traceback(
    tool: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Found in the local rehearsal (Milestone 7.3): a store that returned an altered manifest made
    # the tool crash with a JSON error instead of refusing.
    name = "nexus-20261204T020000Z"
    cipher = b"ciphertext bytes"
    good = json.dumps(
        {"cipher_sha256": hashlib.sha256(cipher).hexdigest(), "plain_sha256": "0" * 64}
    )
    objects = {name + ".dump.gpg": cipher, name + ".offsite.json": good.encode()}
    monkeypatch.setattr(tool, "list_keys", lambda _store: [(k, len(v)) for k, v in objects.items()])
    monkeypatch.setattr(tool, "get", lambda _store, key: objects.get(key))
    store = tool.Store("https://store.invalid", "bucket", "us-east-1", "id", "secret")
    passphrase = tmp_path / "pass.txt"
    passphrase.write_text("x\n", encoding="utf-8")

    objects[name + ".offsite.json"] = good.encode()[:-1] + b"x"  # one byte changed
    with pytest.raises(tool.OffsiteError, match="manifest in the store is unreadable"):
        tool.fetch(store, tmp_path / "out", passphrase, None)
    objects[name + ".offsite.json"] = b"[1, 2]"
    with pytest.raises(tool.OffsiteError, match="not a manifest"):
        tool.fetch(store, tmp_path / "out", passphrase, None)
    objects[name + ".offsite.json"] = good.encode()
    objects[name + ".dump.gpg"] = cipher[:-1] + b"X"
    with pytest.raises(tool.OffsiteError, match="does not match its manifest"):
        tool.fetch(store, tmp_path / "out", passphrase, None)
    assert not (tmp_path / "out").exists() or not list(
        (tmp_path / "out").iterdir()
    )  # nothing written
    with pytest.raises(tool.OffsiteError, match="not a complete set"):
        tool.fetch(store, tmp_path / "out", passphrase, "nexus-20260101T000000Z")
    assert capsys.readouterr().err == ""
