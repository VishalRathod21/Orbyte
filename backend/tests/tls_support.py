"""Finding F-6 regression tests: throwaway certificates and a loopback HTTPS front.

Nothing here leaves 127.0.0.1. ``TlsCerts`` writes a local test CA and leaf certificates into a
temporary directory (the CA keys are never written). ``TlsFront`` terminates TLS on a random
loopback port with one of those certificates and relays the bytes unchanged to a plain-TCP
backend (a SeaweedFS or Qdrant test container, or ``StubS3``), so S3 signatures stay valid.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# Leaf certificates: name -> (issuer, subject alternative names)
LEAVES: dict[str, tuple[str, tuple[str, ...]]] = {
    "good": ("ca", ("localhost",)),  # the right host name, trusted CA
    "wrong": ("ca", ("wrong-host.invalid",)),  # trusted CA, another host name
    "rogue": ("rogue", ("localhost",)),  # the right host name, untrusted CA
    "ip": ("ca", ("127.0.0.1",)),  # an IP address SAN, trusted CA
}


@dataclass(frozen=True)
class TlsCerts:
    directory: Path

    @property
    def ca(self) -> Path:
        """The only CA a test trusts (``AWS_CA_BUNDLE`` / ``SSL_CERT_FILE``)."""
        return self.directory / "ca.crt"

    def pair(self, name: str) -> tuple[Path, Path]:
        return self.directory / f"{name}.crt", self.directory / f"{name}.key"


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _san(value: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def write_certs(directory: Path) -> TlsCerts:
    now = dt.datetime.now(dt.UTC)

    def build(cn: str, key: ec.EllipticCurvePrivateKey) -> x509.CertificateBuilder:
        return (
            x509.CertificateBuilder()
            .subject_name(_name(cn))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
        )

    cas: dict[str, tuple[ec.EllipticCurvePrivateKey, x509.Certificate]] = {}
    for label, cn in (("ca", "Nexus F-6 test CA"), ("rogue", "Untrusted F-6 test CA")):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (
            build(cn, key)
            .issuer_name(_name(cn))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256())
        )
        cas[label] = (key, cert)
    (directory / "ca.crt").write_bytes(cas["ca"][1].public_bytes(serialization.Encoding.PEM))
    for name, (issuer, sans) in LEAVES.items():
        ca_key, ca_cert = cas[issuer]
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (
            build(sans[0], key)
            .issuer_name(ca_cert.subject)
            .add_extension(x509.SubjectAlternativeName([_san(s) for s in sans]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        (directory / f"{name}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (directory / f"{name}.key").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return TlsCerts(directory)


class TlsFront:
    """Loopback TLS terminator relaying to ``backend`` (host, port). ``handshakes`` counts the
    completed TLS handshakes, ``failures`` the refused ones."""

    def __init__(self, certs: TlsCerts, cert: str, backend: tuple[str, int]) -> None:
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self._ctx.load_cert_chain(*certs.pair(cert))
        self._backend = backend
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self.handshakes = 0
        self.failures = 0
        self._closed = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self, host: str = "localhost") -> str:
        return f"https://{host}:{self.port}"

    def close(self) -> None:
        self._closed.set()
        with suppress(OSError):
            self._sock.close()

    def __enter__(self) -> TlsFront:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                raw, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        raw.settimeout(30)
        try:
            tls = self._ctx.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError):
            self.failures += 1
            raw.close()
            return
        self.handshakes += 1
        try:
            upstream = socket.create_connection(self._backend, timeout=30)
        except OSError:
            tls.close()
            return
        threading.Thread(target=_pump, args=(upstream, tls), daemon=True).start()
        _pump(tls, upstream)


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            with suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                s.close()


class _StubS3Handler(BaseHTTPRequestHandler):
    """Answers every S3 call with an empty 200 (enough for ``head_bucket``)."""

    protocol_version = "HTTP/1.1"

    def _ok(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_GET = do_PUT = _ok  # noqa: N815 - http.server handler names

    def log_message(self, *args: object) -> None:
        return


@contextmanager
def stub_s3() -> Iterator[tuple[str, int]]:
    """A plain-HTTP stand-in on 127.0.0.1 for TLS handshake tests (no container needed)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubS3Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield "127.0.0.1", server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
