/**
 * Client-side checks before an upload, mirroring the backend
 * (backend/src/nexus/modules/documents/service.py: CONTENT_TYPES, validate_filename,
 * MAX_DOCUMENT_BYTES). They save a round trip; the backend stays authoritative.
 */

export const MAX_DOCUMENT_BYTES = 10 * 1024 * 1024; // 10 MiB
export const MAX_FILENAME_CHARS = 255;

export type DocumentContentType = "text/plain" | "text/markdown";

/** Extension → the content type the backend accepts for it. */
export const EXTENSION_TYPES: Readonly<Record<string, DocumentContentType>> = {
  ".txt": "text/plain",
  ".md": "text/markdown",
  ".markdown": "text/markdown",
};

export const ACCEPT_ATTRIBUTE = Object.keys(EXTENSION_TYPES).join(",");

export type FileRejection = "unsupported_type" | "too_large" | "empty" | "invalid_name";

export type FileCheck =
  | { ok: true; filename: string; contentType: DocumentContentType }
  | { ok: false; reason: FileRejection; message: string };

const FORBIDDEN = /[/\\<>:"|?*]/;
// Cc control, Cf format (bidi overrides, zero-width), Cs surrogates, Co private use, Cn unassigned.
const INVISIBLE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}]/u;
// Any separator other than a plain space (non-breaking space, line separator, …).
const ODD_SPACE = /[^\P{Z} ]/u;

export function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot <= 0 ? "" : name.slice(dot).toLowerCase();
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function checkFile(file: { name: string; size: number }): FileCheck {
  const name = file.name.normalize("NFC");
  const extension = extensionOf(name);
  const contentType = EXTENSION_TYPES[extension];
  if (!contentType) {
    return {
      ok: false,
      reason: "unsupported_type",
      message: `Unsupported type${extension ? ` (${extension})` : ""}. Use .txt, .md or .markdown.`,
    };
  }
  if (
    name.length < 1 ||
    name.length > MAX_FILENAME_CHARS ||
    name !== name.trim() ||
    name.startsWith(".") ||
    FORBIDDEN.test(name) ||
    INVISIBLE.test(name) ||
    ODD_SPACE.test(name)
  ) {
    return {
      ok: false,
      reason: "invalid_name",
      message: "Invalid file name. Rename it and try again.",
    };
  }
  if (file.size === 0) return { ok: false, reason: "empty", message: "Empty file." };
  if (file.size > MAX_DOCUMENT_BYTES) {
    return {
      ok: false,
      reason: "too_large",
      message: `Too large (${formatBytes(file.size)}, max 10 MB).`,
    };
  }
  return { ok: true, filename: name, contentType };
}
