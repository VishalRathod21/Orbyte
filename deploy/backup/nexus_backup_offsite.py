"""Encrypted off-machine copies of Nexus backups, to any S3-compatible store. Standard library
only, plus the `gpg` program for the encryption.

    python deploy/backup/nexus_backup_offsite.py upload --dir /var/backups/nexus \
        --endpoint https://s3.example-region.example.com --bucket my-backups \
        --credentials-file /etc/nexus/backup-store.env --passphrase-file /etc/nexus/backup.pass
    python deploy/backup/nexus_backup_offsite.py list --endpoint ... --bucket ... \
        --credentials-file ...
    python deploy/backup/nexus_backup_offsite.py fetch --endpoint ... --bucket ... \
        --credentials-file ... --passphrase-file ... --out /tmp/restore \
        [--name nexus-20261205T020000Z]

``upload`` takes the newest backup set that ``nexus_backup.py`` verified (its manifest says
``verified`` and the dump still has the recorded checksum), encrypts the dump with
``gpg --symmetric`` (AES-256, passphrase from a file), uploads the ciphertext and a small manifest,
then **downloads the ciphertext again and compares it byte for byte**. It exits non-zero unless
the copy in the store is exactly what was encrypted. A set that is already there is skipped.

``fetch`` downloads a set, checks the ciphertext against its manifest, decrypts it and checks the
plain dump against the checksum recorded when the backup was taken. Restore that file with the
normal procedure (deploy/backup/README.md); ``nexus_backup.py verify`` works on it.

What never happens:
  * nothing is uploaded unencrypted, and the passphrase and keys are never arguments, never
    printed and never written anywhere by this tool;
  * nothing is deleted from the store. Use a key that cannot delete, and let the store's own
    lifecycle rule expire old sets (30 days, the approved policy). A stolen key then cannot
    destroy the backups.

Credentials file: two lines, ``ACCESS_KEY_ID=...`` and ``SECRET_ACCESS_KEY=...`` (or the
environment variables ``NEXUS_BACKUP_STORE_ACCESS_KEY_ID`` and
``NEXUS_BACKUP_STORE_SECRET_ACCESS_KEY``).
Requests are signed with AWS Signature Version 4 and use path-style addresses; nothing but HTTPS
is accepted unless ``--allow-http`` is given (local tests only).

``gpg`` is taken from the PATH, or from the environment variable ``NEXUS_GPG`` (a full path; on
Windows for example the gpg.exe that comes with Git).

If the passphrase is lost, the copies cannot be read by anyone. Keep it where the server's
secrets are kept, and not only on the server.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

NAME = re.compile(r"^nexus-\d{8}T\d{6}Z$")
SUFFIX_CIPHER = ".dump.gpg"
SUFFIX_MANIFEST = ".offsite.json"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class OffsiteError(Exception):
    """A failure the operator must see. The message never contains a secret."""


@dataclass(frozen=True)
class Store:
    endpoint: str
    bucket: str
    region: str
    access_key_id: str
    secret_access_key: str
    cafile: str | None = None
    allow_http: bool = False
    prefix: str = ""


# ------------------------------------------------------------------------------- signature v4


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def sign(
    method: str,
    host: str,
    path: str,
    query: dict[str, str],
    headers: dict[str, str],
    payload_sha256: str,
    *,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    now: dt.datetime,
) -> dict[str, str]:
    """Return ``headers`` plus x-amz-date, x-amz-content-sha256, Host and Authorization (SigV4)."""
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    out = {**headers, "Host": host, "x-amz-date": amz_date, "x-amz-content-sha256": payload_sha256}
    canon_headers = {k.lower(): " ".join(str(v).split()) for k, v in out.items()}
    signed = ";".join(sorted(canon_headers))
    canon_query = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in sorted(query.items())
    )
    canonical = "\n".join(
        [
            method,
            urllib.parse.quote(path, safe="/-_.~"),
            canon_query,
            "".join(f"{k}:{canon_headers[k]}\n" for k in sorted(canon_headers)),
            signed,
            payload_sha256,
        ]
    )
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = _hmac(
        _hmac(_hmac(_hmac(("AWS4" + secret_access_key).encode(), day), region), "s3"),
        "aws4_request",
    )
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )
    return out


# --------------------------------------------------------------------------------- S3 requests


def _request(
    store: Store,
    method: str,
    key: str = "",
    query: dict[str, str] | None = None,
    body: bytes = b"",
    content_type: str | None = None,
) -> tuple[int, bytes]:
    url = urllib.parse.urlsplit(store.endpoint)
    if url.scheme != "https" and not (store.allow_http and url.scheme == "http"):
        raise OffsiteError("the endpoint must be https")
    host = url.netloc
    path = "/" + store.bucket + ("/" + key if key else "")
    headers = {"Content-Type": content_type} if content_type else {}
    if method == "PUT":
        headers["Content-Length"] = str(len(body))
    signed = sign(
        method,
        host,
        path,
        query or {},
        headers,
        hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256,
        region=store.region,
        access_key_id=store.access_key_id,
        secret_access_key=store.secret_access_key,
        now=dt.datetime.now(dt.UTC),
    )
    if url.scheme == "https":
        ctx = ssl.create_default_context(
            cafile=store.cafile
        )  # verifies the certificate and the host name
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, timeout=120, context=ctx
        )
    else:
        conn = http.client.HTTPConnection(host, timeout=120)
    target = urllib.parse.quote(path, safe="/-_.~")
    if query:
        target += "?" + urllib.parse.urlencode(sorted(query.items()), quote_via=urllib.parse.quote)
    try:
        conn.request(method, target, body=body or None, headers=signed)
        resp = conn.getresponse()
        return resp.status, resp.read()
    except ssl.SSLError as exc:
        raise OffsiteError(
            f"TLS failure talking to the store: {exc.reason or type(exc).__name__}"
        ) from exc
    except OSError as exc:
        raise OffsiteError(f"the store could not be reached: {type(exc).__name__}") from exc
    finally:
        conn.close()


def _error_code(body: bytes) -> str:
    m = re.search(rb"<Code>([^<]{1,80})</Code>", body)
    return m.group(1).decode(errors="replace") if m else "no error code"


def put(store: Store, key: str, data: bytes, content_type: str) -> None:
    status, body = _request(store, "PUT", store.prefix + key, body=data, content_type=content_type)
    if status != 200:
        raise OffsiteError(f"upload of {key} refused: HTTP {status} ({_error_code(body)})")


def get(store: Store, key: str) -> bytes | None:
    status, body = _request(store, "GET", store.prefix + key)
    if status == 404:
        return None
    if status != 200:
        raise OffsiteError(f"download of {key} refused: HTTP {status} ({_error_code(body)})")
    return body


def list_keys(store: Store) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    token = ""
    while True:
        query = {"list-type": "2", "prefix": store.prefix + "nexus-"}
        if token:
            query["continuation-token"] = token
        status, body = _request(store, "GET", query=query)
        if status != 200:
            raise OffsiteError(f"listing refused: HTTP {status} ({_error_code(body)})")
        root = ET.fromstring(body)  # noqa: S314 - the store's listing
        ns = root.tag.partition("}")[0] + "}" if root.tag.startswith("{") else ""
        for item in root.findall(f"{ns}Contents"):
            out.append(
                (
                    (item.findtext(f"{ns}Key") or "")[len(store.prefix) :],
                    int(item.findtext(f"{ns}Size") or 0),
                )
            )
        token = root.findtext(f"{ns}NextContinuationToken") or ""
        if (root.findtext(f"{ns}IsTruncated") or "false") != "true" or not token:
            return sorted(out)


def remote_sets(keys: list[tuple[str, int]]) -> dict[str, dict[str, int]]:
    """Set name -> {"cipher": size, "manifest": size} for names that look like ours."""
    sets: dict[str, dict[str, int]] = {}
    for key, size in keys:
        for suffix, kind in ((SUFFIX_CIPHER, "cipher"), (SUFFIX_MANIFEST, "manifest")):
            if key.endswith(suffix) and NAME.match(key[: -len(suffix)]):
                sets.setdefault(key[: -len(suffix)], {})[kind] = size
    return sets


# ------------------------------------------------------------------------------------ local side


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def newest_verified(directory: Path) -> tuple[Path, dict[str, object]] | None:
    """The newest dump whose manifest says verified and whose bytes still match it."""
    for manifest in sorted(directory.glob("nexus-*.json"), reverse=True):
        if not NAME.match(manifest.stem):
            continue
        dump = manifest.with_suffix(".dump")
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("verified") and dump.exists() and data.get("sha256") == sha256_file(dump):
            return dump, data
    return None


def _gpg(args: list[str], passphrase_file: Path) -> None:
    cmd = [
        os.environ.get("NEXUS_GPG", "gpg"),
        "--batch",
        "--yes",
        "--quiet",
        "--no-tty",
        "--pinentry-mode",
        "loopback",
        "--passphrase-file",
        str(passphrase_file),
        *args,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=3600)  # noqa: S603
    except FileNotFoundError as exc:
        raise OffsiteError("gpg was not found on this machine") from exc
    if r.returncode != 0:
        reason = (
            "wrong passphrase or damaged data"
            if "decrypt" in r.stderr.lower() or "bad" in r.stderr.lower()
            else "gpg failed"
        )
        raise OffsiteError(f"{reason} (gpg exit {r.returncode})")


def encrypt(dump: Path, out: Path, passphrase_file: Path) -> None:
    _gpg(
        [
            "--symmetric",
            "--cipher-algo",
            "AES256",
            "--s2k-digest-algo",
            "SHA512",
            "--compress-algo",
            "none",
            "--output",
            str(out),
            str(dump),
        ],
        passphrase_file,
    )


def decrypt(cipher: Path, out: Path, passphrase_file: Path) -> None:
    _gpg(["--decrypt", "--output", str(out), str(cipher)], passphrase_file)


def read_credentials(path: Path | None) -> tuple[str, str]:
    values = {
        "ACCESS_KEY_ID": os.environ.get("NEXUS_BACKUP_STORE_ACCESS_KEY_ID", ""),
        "SECRET_ACCESS_KEY": os.environ.get("NEXUS_BACKUP_STORE_SECRET_ACCESS_KEY", ""),
    }
    if path is not None:
        for line in path.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() in values:
                values[k.strip()] = v.strip()
    if not all(values.values()):
        raise OffsiteError(
            "no credentials: give --credentials-file (ACCESS_KEY_ID=, SECRET_ACCESS_KEY=) "
            "or the two environment variables"
        )
    return values["ACCESS_KEY_ID"], values["SECRET_ACCESS_KEY"]


# -------------------------------------------------------------------------------------- commands


def upload(store: Store, directory: Path, passphrase_file: Path) -> dict[str, object]:
    found = newest_verified(directory)
    if found is None:
        raise OffsiteError(f"no verified backup in {directory}")
    dump, manifest = found
    name = dump.stem
    if remote_sets(list_keys(store)).get(name, {}).keys() >= {"cipher", "manifest"}:
        return {"name": name, "uploaded": False, "reason": "already in the store"}
    with tempfile.TemporaryDirectory(prefix="nexus-offsite-") as tmp:
        cipher = Path(tmp) / (name + SUFFIX_CIPHER)
        encrypt(dump, cipher, passphrase_file)
        data = cipher.read_bytes()
    if data[:64] == dump.read_bytes()[:64]:
        raise OffsiteError("the encrypted file equals the plain dump; nothing was uploaded")
    cipher_sha = hashlib.sha256(data).hexdigest()
    side = {
        "name": name,
        "cipher_sha256": cipher_sha,
        "cipher_bytes": len(data),
        "plain_sha256": manifest["sha256"],
        "plain_bytes": manifest.get("size_bytes"),
        "alembic_revision": manifest.get("alembic_revision"),
        "created_at": manifest.get("created_at"),
        "encryption": "gpg symmetric AES256",
        "uploaded_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    put(store, name + SUFFIX_CIPHER, data, "application/octet-stream")
    back = get(store, name + SUFFIX_CIPHER)
    if back is None or back != data:  # byte for byte
        raise OffsiteError(
            f"read-back of {name} does not match what was uploaded; the manifest was NOT written"
        )
    put(store, name + SUFFIX_MANIFEST, json.dumps(side, indent=2).encode(), "application/json")
    return {
        "name": name,
        "uploaded": True,
        "cipher_bytes": len(data),
        "cipher_sha256": cipher_sha,
        "read_back": "identical",
    }


def fetch(
    store: Store, out_dir: Path, passphrase_file: Path, name: str | None
) -> dict[str, object]:
    sets = {
        n: s for n, s in remote_sets(list_keys(store)).items() if s.keys() >= {"cipher", "manifest"}
    }
    if not sets:
        raise OffsiteError("the store holds no complete backup set")
    name = name or sorted(sets)[-1]
    if name not in sets:
        raise OffsiteError(f"{name} is not a complete set in the store")
    raw_manifest, data = get(store, name + SUFFIX_MANIFEST), get(store, name + SUFFIX_CIPHER)
    if raw_manifest is None or data is None:
        raise OffsiteError(f"{name} disappeared from the store")
    try:
        side = json.loads(raw_manifest)
    except ValueError as exc:
        raise OffsiteError(
            f"{name}: its manifest in the store is unreadable (damaged or replaced)"
        ) from exc
    if not isinstance(side, dict):
        raise OffsiteError(f"{name}: its manifest in the store is not a manifest")
    if hashlib.sha256(data).hexdigest() != side.get("cipher_sha256"):
        raise OffsiteError(
            f"{name}: the stored ciphertext does not match its manifest (damaged or replaced)"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    plain = out_dir / (name + ".dump")
    with tempfile.TemporaryDirectory(prefix="nexus-offsite-") as tmp:
        cipher = Path(tmp) / (name + SUFFIX_CIPHER)
        cipher.write_bytes(data)
        decrypt(cipher, plain, passphrase_file)
    if sha256_file(plain) != side.get("plain_sha256"):
        plain.unlink(missing_ok=True)
        raise OffsiteError(
            f"{name}: the decrypted dump does not match the checksum taken at backup time"
        )
    (out_dir / (name + ".sha256")).write_text(
        f"{side['plain_sha256']}  {plain.name}\n", encoding="utf-8"
    )
    return {
        "name": name,
        "file": str(plain),
        "plain_sha256": side["plain_sha256"],
        "alembic_revision": side.get("alembic_revision"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("upload", "list", "fetch"):
        p = sub.add_parser(name)
        p.add_argument("--endpoint", required=True, help="https URL of the S3-compatible store")
        p.add_argument("--bucket", required=True)
        p.add_argument("--region", default="us-east-1")
        p.add_argument("--prefix", default="", help="optional key prefix inside the bucket")
        p.add_argument("--credentials-file", type=Path)
        p.add_argument("--cafile", help="CA bundle, for a store with a private CA")
        p.add_argument("--allow-http", action="store_true", help="local tests only")
        if name != "list":
            p.add_argument("--passphrase-file", type=Path, required=True)
        if name == "upload":
            p.add_argument("--dir", type=Path, required=True, help="directory of nexus_backup.py")
        if name == "fetch":
            p.add_argument("--out", type=Path, required=True)
            p.add_argument("--name", help="set to fetch (default: the newest)")
    ns = parser.parse_args(argv)
    try:
        key_id, secret = read_credentials(ns.credentials_file)
        store = Store(
            ns.endpoint.rstrip("/"),
            ns.bucket,
            ns.region,
            key_id,
            secret,
            ns.cafile,
            ns.allow_http,
            ns.prefix,
        )
        if ns.command == "upload":
            result: object = upload(store, ns.dir, ns.passphrase_file)
        elif ns.command == "fetch":
            result = fetch(store, ns.out, ns.passphrase_file, ns.name)
        else:
            sets = remote_sets(list_keys(store))
            result = [
                {"name": n, **s, "complete": s.keys() >= {"cipher", "manifest"}}
                for n, s in sorted(sets.items())
            ]
    except OffsiteError as exc:
        print(f"nexus_backup_offsite: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
