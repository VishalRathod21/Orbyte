"""Certificates for the LOCAL deletion-ledger store of the Orbyte public demo.

    cd deploy/public-demo/local-ledger
    uv run --project ../../../backend python make-certs.py --out <ORBYTE_HOME>/ledger-tls

Writes a private CA certificate (ca.crt; its key is never written) and a certificate for the
internal name `ledger-store` (valid.crt, valid.key), valid for 397 days. The retention worker
trusts only that CA for the ledger and verifies the host name. Refuses to overwrite.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

NAME = "ledger-store"
DAYS = 397


def _name(cn: str) -> x509.Name:
    return x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, cn),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Orbyte local ledger (demo only)"),
        ]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    out: Path = parser.parse_args().out
    if any((out / f).exists() for f in ("ca.crt", "valid.crt", "valid.key")):
        print(f"{out} already holds certificates; not overwritten", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = (
        x509.CertificateBuilder()
        .subject_name(_name("Orbyte local ledger CA"))
        .issuer_name(_name("Orbyte local ledger CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(NAME))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=DAYS))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(NAME)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    (out / "ca.crt").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (out / "valid.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (out / "valid.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    print(
        f"wrote ca.crt, valid.crt, valid.key to {out} "
        f"(valid until {(now + dt.timedelta(days=DAYS)).date()})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
