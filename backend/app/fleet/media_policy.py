"""Shared file type and credential-path policy for Fleet media."""

from pathlib import Path, PureWindowsPath

MAX_PREVIEW_BYTES = 50 * 1024 * 1024
SANDBOX_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'"

EXPLICIT_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".html": "text/html",
    ".htm": "text/html",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
FORCE_ATTACHMENT_MIMES = frozenset(EXPLICIT_MEDIA_TYPES[suffix] for suffix in (".zip", ".docx", ".xlsx", ".pptx"))
INLINE_PREVIEW_MIMES = frozenset(EXPLICIT_MEDIA_TYPES.values()) - FORCE_ATTACHMENT_MIMES
SANDBOX_CSP_MIMES = frozenset({"text/html", "image/svg+xml"})


def resolve_media_type(filename: str) -> str:
    return EXPLICIT_MEDIA_TYPES.get(PureWindowsPath(filename).suffix.lower(), "application/octet-stream")


# Keep these rules in sync with the other independently deployed Fleet package.
_SENSITIVE_DIRS = frozenset({
    ".git", ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".studiolo-core", "secrets",
})
_ENV_EXAMPLES = frozenset({".env.example", ".env.sample", ".env.template"})
_KEY_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk")
_SENSITIVE_NAMES = frozenset({
    ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials.json",
    "application_default_credentials.json", "auth.json", "secrets.json", "token.json",
})


def is_sensitive_path(path: Path) -> bool:
    name = path.name.lower()
    return (
        any(part.lower() in _SENSITIVE_DIRS for part in path.parts)
        or name == ".env"
        or (name.startswith(".env.") and name not in _ENV_EXAMPLES)
        or name.endswith(_KEY_SUFFIXES)
        or ".keychain" in name
        or name.startswith(("id_rsa", "id_ed25519", "id_ecdsa"))
        or name in _SENSITIVE_NAMES
        or (name.endswith(".json") and (name.startswith("service-account") or "client_secret" in name))
    )
