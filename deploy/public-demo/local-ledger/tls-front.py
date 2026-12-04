"""The HTTPS front of the LOCAL deletion-ledger store (deploy/public-demo/local-ledger/README.md).

Demo use only: the ledger then lives on the same machine as the documents, so it is NOT the
independent store that production needs. This is the front used in the Milestone 7.2 and 7.3
rehearsals, unchanged in behaviour; its fault-injection modes are for those rehearsals and stay
off unless a /control/mode file is mounted (none is, in local-ledger.override.yml).

Original description:

Terminates TLS on :8443 with the rehearsal's local certificates and forwards every S3 request,
unchanged (method, path, headers including Host, body), to the separate SeaweedFS ledger store
(``M72_BACKEND``, plain HTTP on the rehearsal's internal network). Signatures stay valid because
nothing in the request is changed.

The mode is read from /control/mode for every new connection (every response closes the
connection, so a mode change takes effect on the next request):

  pass          normal, certificate valid.crt (SAN ledger-store, signed by the rehearsal CA)
  bad-ca        certificate badca.crt (SAN ledger-store, signed by an untrusted CA)
  bad-host      certificate badhost.crt (SAN wrong-host, signed by the rehearsal CA)
  deny-put      PUT answers 403 AccessDenied (the ledger refuses the write); reads pass
  corrupt-get   GET of a purge intent returns the stored bytes with one byte changed, and the
                checksum headers removed (a read-back that does not match what was written)

One JSON line per request or TLS failure on stdout: mode, method, object path (no query string,
no headers, no body), status and byte counts. Never a secret. Python standard library only.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

TLS = Path("/front/tls")
CONTROL = Path("/control/mode")
BACKEND = urlsplit(os.environ.get("M72_BACKEND", "http://ledger-backend:8333"))
CERTS = {"bad-ca": "badca", "bad-host": "badhost"}
HOP = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "expect",
}


def mode() -> str:
    try:
        return CONTROL.read_text(encoding="utf-8").strip() or "pass"
    except OSError:
        return "pass"


def context(name: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    stem = CERTS.get(name, "valid")
    ctx.load_cert_chain(TLS / f"{stem}.crt", TLS / f"{stem}.key")
    return ctx


def emit(**data: object) -> None:
    print(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **data}), flush=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):  # type: ignore[no-untyped-def]
        sock, addr = self.socket.accept()
        current = mode()
        wrapped = context(current).wrap_socket(
            sock, server_side=True, do_handshake_on_connect=False
        )
        wrapped.m72_mode = current  # type: ignore[attr-defined]
        return wrapped, addr


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        self.conn_mode = getattr(self.request, "m72_mode", "pass")
        try:
            self.request.settimeout(60)
            self.request.do_handshake()
        except (ssl.SSLError, OSError) as exc:
            emit(event="tls_handshake_failed", mode=self.conn_mode, error=str(exc)[:160])
            self.handshake_ok = False
            super().setup()
            return
        self.handshake_ok = True
        super().setup()

    def handle(self) -> None:
        if self.handshake_ok:
            super().handle()

    def log_message(self, fmt: str, *args: object) -> None:  # silence the default access log
        return

    def _body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    return bytes(out)
                out += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _payload(self, body: bytes) -> bytes:
        """The object bytes inside an aws-chunked upload (botocore's checksum framing)."""
        if "aws-chunked" not in self.headers.get("Content-Encoding", ""):
            return body
        out, pos = bytearray(), 0
        while pos < len(body):
            end = body.index(b"\r\n", pos)
            size = int(body[pos:end].split(b";")[0] or b"0", 16)
            if size == 0:
                break
            out += body[end + 2 : end + 2 + size]
            pos = end + 2 + size + 2
        return bytes(out)

    def _reply(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _forward(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/m72-front-healthz":
            self._reply(200, [("Content-Type", "text/plain")], b"ok")
            return
        body = self._body()
        current = self.conn_mode
        if current == "deny-put" and self.command == "PUT":
            err = (
                b'<?xml version="1.0" encoding="UTF-8"?><Error><Code>AccessDenied</Code>'
                b"<Message>Access Denied (M7.2 rehearsal: ledger write refused)</Message></Error>"
            )
            self._reply(403, [("Content-Type", "application/xml")], err)
            emit(
                mode=current,
                method=self.command,
                path=path,
                status=403,
                req_bytes=len(body),
                resp_bytes=len(err),
                refused=True,
            )
            return
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        conn = http.client.HTTPConnection(BACKEND.hostname, BACKEND.port or 80, timeout=60)
        try:
            conn.request(self.command, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            out_headers = [
                (k, v)
                for k, v in resp.getheaders()
                if k.lower() not in HOP and k.lower() != "content-length"
            ]
        finally:
            conn.close()
        altered = False
        if (
            current == "corrupt-get"
            and self.command == "GET"
            and "/purge.intent/" in path
            and resp.status == 200
            and data
        ):
            changed = data.replace(b'"v": 1', b'"v": 9', 1)
            if changed == data:
                changed = data[:-1] + (b" " if data[-1:] != b" " else b"x")
            data, altered = changed, True
            out_headers = [
                (k, v)
                for k, v in out_headers
                if not k.lower().startswith("x-amz-checksum") and k.lower() != "content-md5"
            ]
        self._reply(resp.status, out_headers, data)
        extra: dict[str, object] = {}
        if "/purge.intent/" in path:
            if self.command == "PUT":
                payload = self._payload(body)
                extra = {
                    "object_bytes": len(payload),
                    "object_sha256": hashlib.sha256(payload).hexdigest(),
                }
            elif self.command == "GET":
                extra = {
                    "object_bytes": len(data),
                    "object_sha256": hashlib.sha256(data).hexdigest(),
                }
        emit(
            mode=current,
            method=self.command,
            path=path,
            status=resp.status,
            req_bytes=len(body),
            resp_bytes=len(data),
            altered=altered,
            **extra,
        )

    do_GET = do_PUT = do_HEAD = do_POST = do_DELETE = _forward


def main() -> int:
    emit(event="front_started", backend=f"{BACKEND.hostname}:{BACKEND.port}", mode=mode())
    Server(("0.0.0.0", 8443), Handler).serve_forever()  # noqa: S104 - container network only
    return 0


if __name__ == "__main__":
    sys.exit(main())
