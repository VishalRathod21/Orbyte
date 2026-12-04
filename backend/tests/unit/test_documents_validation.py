"""G2.1: document validation rules (pure functions, no I/O)."""

from __future__ import annotations

import uuid

import pytest

from nexus.core.storage import validate_key
from nexus.modules.documents import errors
from nexus.modules.documents.service import (
    MAX_DOCUMENT_BYTES,
    parse_content_type,
    storage_key,
    validate_content,
    validate_filename,
)

ZERO_WIDTH_SPACE = chr(0x200B)
RIGHT_TO_LEFT_OVERRIDE = chr(0x202E)
NO_BREAK_SPACE = chr(0xA0)
LINE_SEPARATOR = chr(0x2028)


# ------------------------------------------------------------------ content type


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("text/plain", "text/plain"),
        ("text/markdown", "text/markdown"),
        ("TEXT/Plain", "text/plain"),
        ("text/plain; charset=utf-8", "text/plain"),
        ("text/markdown;charset=UTF-8", "text/markdown"),
        ('text/plain; charset="utf-8"', "text/plain"),
        ("text/plain ; charset = utf8", "text/plain"),
    ],
)
def test_accepted_content_types(header: str, expected: str) -> None:
    assert parse_content_type(header) == expected


@pytest.mark.parametrize(
    "header",
    [
        None, "", "application/pdf", "application/json", "application/octet-stream", "text/html",
        "text/x-markdown", "text/plain2", "text", "multipart/form-data; boundary=x",
        "text/plain; charset=latin-1", "text/plain; charset=utf-16", "text/plain; charset=",
        "text/plain; boundary=x", "text/plain; charset=utf-8; x=y", "text/plain, text/html",
        "application/x-www-form-urlencoded", "image/png",
    ],
)  # fmt: skip
def test_refused_content_types(header: str | None) -> None:
    with pytest.raises(errors.UnsupportedContentTypeError) as exc:
        parse_content_type(header)
    assert (exc.value.status, exc.value.code) == (415, "unsupported_content_type")


# ------------------------------------------------------------------ file names


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("notes.txt", "text/plain"),
        ("NOTES.TXT", "text/plain"),
        ("README.md", "text/markdown"),
        ("design.markdown", "text/markdown"),
        ("Q3 report (final) v2.txt", "text/plain"),
        ("résumé.md", "text/markdown"),
        ("नोट्स.txt", "text/plain"),
        ("a.b.c.txt", "text/plain"),
        ("x" * 251 + ".txt", "text/plain"),
    ],
)
def test_accepted_filenames(name: str, content_type: str) -> None:
    assert validate_filename(name, content_type) == name


def test_filename_is_nfc_normalized() -> None:
    decomposed = "re" + chr(0x0301) + "sume" + chr(0x0301) + ".txt"  # e + combining acute
    assert validate_filename(decomposed, "text/plain") == "résumé.txt"


@pytest.mark.parametrize(
    "name",
    [
        "", " ", ".", "..", ".txt", ".hidden.txt", " notes.txt", "notes.txt ", "notes.txt\n",
        "../notes.txt", "../../etc/passwd", "a/b.txt", "/etc/passwd.txt", "a\\b.txt",
        "C:\\notes.txt", "C:notes.txt", "no\x00te.txt", "no\tte.txt", "no\nte.txt", "no\x7fte.txt",
        "a<b>.txt", 'a"b.txt', "a|b.txt", "a?b.txt", "a*b.txt",
        "notes", "notes.", "notes.pdf", "notes.txt.exe", "notes.html", "notes.docx",
        "x" * 252 + ".txt",
        f"no{ZERO_WIDTH_SPACE}tes.txt", f"notes{RIGHT_TO_LEFT_OVERRIDE}txt.exe.txt",
        f"no{NO_BREAK_SPACE}tes.txt", f"no{LINE_SEPARATOR}tes.txt",
    ],
)  # fmt: skip
def test_refused_filenames(name: str) -> None:
    with pytest.raises(errors.InvalidFilenameError) as exc:
        validate_filename(name, "text/plain")
    assert (exc.value.status, exc.value.code) == (422, "invalid_filename")
    # A fixed message: the submitted name is never echoed back.
    assert exc.value.message in {
        errors.InvalidFilenameError.detail,
        "The file extension does not match the content type",
    }


@pytest.mark.parametrize(
    ("name", "content_type"),
    [("notes.md", "text/plain"), ("notes.markdown", "text/plain"), ("notes.txt", "text/markdown")],
)
def test_extension_must_match_the_content_type(name: str, content_type: str) -> None:
    with pytest.raises(errors.InvalidFilenameError):
        validate_filename(name, content_type)


# ------------------------------------------------------------------ content


@pytest.mark.parametrize(
    "data",
    [b"hello", "नमस्ते दुनिया".encode(), b"# Title\n\ntext\n", b"a", b"\xef\xbb\xbfwith a BOM"],
)
def test_accepted_content(data: bytes) -> None:
    validate_content(data)


def test_content_at_the_size_limit_is_accepted_and_one_byte_more_is_not() -> None:
    validate_content(b"a" * MAX_DOCUMENT_BYTES)
    with pytest.raises(errors.DocumentTooLargeError) as exc:
        validate_content(b"a" * (MAX_DOCUMENT_BYTES + 1))
    assert (exc.value.status, exc.value.code) == (413, "document_too_large")


@pytest.mark.parametrize("data", [b"", b" ", b"\n\n\t  \r\n", "\u3000".encode()])
def test_empty_or_blank_content_is_refused(data: bytes) -> None:
    with pytest.raises(errors.EmptyDocumentError) as exc:
        validate_content(data)
    assert (exc.value.status, exc.value.code) == (422, "empty_document")


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xfe\x00h\x00i",  # UTF-16
        b"caf\xe9",  # Latin-1
        b"text\x00more",  # NUL byte
        b"%PDF-1.7\n\x00\x01\x02\xff",  # a binary file sent as text
        b"\x89PNG\r\n\x1a\n",
        b"\xed\xa0\x80",  # an encoded surrogate
    ],
)
def test_content_that_is_not_utf8_text_is_refused(data: bytes) -> None:
    with pytest.raises(errors.InvalidContentError) as exc:
        validate_content(data)
    assert (exc.value.status, exc.value.code) == (422, "invalid_content")


# ------------------------------------------------------------------ storage key


def test_storage_key_uses_only_server_generated_ids() -> None:
    tenant, document = uuid.uuid4(), uuid.uuid4()
    key = storage_key(tenant, document)
    assert key == f"tenants/{tenant}/documents/{document}/original"
    assert validate_key(key) == key
    assert storage_key(tenant, uuid.uuid4()) != key
    assert storage_key(uuid.uuid4(), document) != key


def test_error_details_are_fixed_strings() -> None:
    for cls in (
        errors.InvalidFilenameError, errors.UnsupportedContentTypeError,
        errors.EmptyDocumentError, errors.InvalidContentError, errors.DocumentTooLargeError,
        errors.DocumentNotFoundError, errors.StorageUnavailableError,
        errors.InvalidCursorResponseError,
    ):  # fmt: skip
        err = cls()
        assert err.message == cls.detail
        assert 400 <= err.status < 600
        assert err.code
