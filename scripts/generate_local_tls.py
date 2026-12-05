"""Create a private CA and the certificates a local production-like deployment needs.

    uv run --project backend python scripts/generate_local_tls.py --out <dir> [--host localhost]

Writes (and never overwrites, unless --force):

    <dir>/ca.crt            the CA certificate: trusted by the api and workers for Qdrant
    <dir>/web/tls.crt|key   the site certificate for --host (also valid for 127.0.0.1 and ::1)
    <dir>/qdrant/tls.crt|key  the certificate for the internal name `qdrant`

For LOCAL evaluation and tests only. The CA's private key is deliberately not kept, so nothing
else can ever be signed with it; run the script again (--force) to replace everything. Browsers
will warn about the site certificate unless you import ca.crt. A real deployment uses a
certificate from your own or a public CA for `web`: see docs/deployment.md.

Keep <dir> outside the repository. The private keys are written unencrypted (the servers read
them at startup) and are readable by the container users (uids 101 and 1000).
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

VALID_DAYS = 90


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write(path: Path, data: bytes, *, private: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    # World-readable keys are needed for the unprivileged container users on a bind mount; the
    # directory itself is the protection. On Windows chmod only toggles the read-only flag.
    path.chmod(0o644)


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _leaf(
    ca_key: ec.EllipticCurvePrivateKey,
    ca_cert: x509.Certificate,
    common_name: str,
    names: list[x509.GeneralName],
    now: dt.datetime,
) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=True,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM), _pem_key(key)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="directory to write into")
    parser.add_argument("--host", default="localhost", help="host name of the site certificate")
    parser.add_argument("--force", action="store_true", help="replace existing files")
    args = parser.parse_args()

    out: Path = args.out.resolve()
    targets = [
        out / "ca.crt",
        out / "web" / "tls.crt",
        out / "web" / "tls.key",
        out / "qdrant" / "tls.crt",
        out / "qdrant" / "tls.key",
    ]
    existing = [str(path) for path in targets if path.exists()]
    if existing and not args.force:
        print("refusing to overwrite (use --force):\n  " + "\n  ".join(existing), file=sys.stderr)
        return 1

    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Nexus local evaluation CA"))
        .issuer_name(_name("Nexus local evaluation CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)

    site_names: list[x509.GeneralName] = [x509.DNSName(args.host)]
    if args.host == "localhost":
        site_names += [
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            x509.IPAddress(ipaddress.ip_address("::1")),
        ]
    web_cert, web_key = _leaf(ca_key, ca_cert, args.host, site_names, now)
    qdrant_cert, qdrant_key = _leaf(ca_key, ca_cert, "qdrant", [x509.DNSName("qdrant")], now)

    _write(out / "ca.crt", ca_pem, private=False)
    # The site certificate file carries the chain, as nginx expects.
    _write(out / "web" / "tls.crt", web_cert + ca_pem, private=False)
    _write(out / "web" / "tls.key", web_key, private=True)
    _write(out / "qdrant" / "tls.crt", qdrant_cert + ca_pem, private=False)
    _write(out / "qdrant" / "tls.key", qdrant_key, private=True)

    print(
        f"wrote a {VALID_DAYS}-day local CA and certificates for '{args.host}' "
        f"and 'qdrant' to {out}"
    )
    print("the CA private key was not kept; local evaluation only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
