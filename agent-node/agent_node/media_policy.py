"""Credential-path policy shared by Hermes and workspace reads."""

from pathlib import Path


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
