"""Read-only D09 consistency check for an offline Windows x64 + Android arm64 staging snapshot."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys
from urllib.parse import urlsplit


SCOPE = "offline-windows-x64+android-arm64"
STABLE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
SHA256 = re.compile(r"[0-9a-fA-F]{64}")


class InvalidSnapshot(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise InvalidSnapshot(reason)


def base_url(raw):
    try:
        url = urlsplit(raw)
        valid = (url.scheme == "https" and url.hostname and url.username is None
                 and url.password is None and not url.query and not url.fragment
                 and not re.search(r"[\s\\?#\x00-\x1f\x7f]", raw))
        _ = url.port  # Malformed ports must not become expected artifact locations.
    except (ValueError, TypeError):
        valid = False
    require(valid, "expected asset base must be an HTTPS URL without credentials, query, or fragment")
    return raw.rstrip("/")


def file_at(stage, *parts):
    """Only our fixed names are passed here. Never open a path from a feed or checksum line."""
    path = stage
    for part in parts:
        path = path / part
        require(not path.is_symlink(), f"{'/'.join(parts)}: symlinks are not snapshot evidence")
    try:
        regular = stat.S_ISREG(path.stat().st_mode)
    except OSError:
        regular = False
    require(regular, f"{'/'.join(parts)}: missing or not a regular file")
    return path


def text_file(path):
    # Feeds, sums, and signature metadata only. Installers are streamed below.
    with path.open("rb") as f:
        raw = f.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, f"{path.name}: metadata larger than 1 MiB")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError:
        raise InvalidSnapshot(f"{path.name}: metadata is not UTF-8") from None


def read_feed(path):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), f"{path.name}: duplicate JSON key")
        return obj

    def invalid_number(_):
        raise InvalidSnapshot(f"{path.name}: invalid JSON number")

    try:
        obj = json.loads(text_file(path), object_pairs_hook=unique, parse_constant=invalid_number)
    except InvalidSnapshot:
        raise
    except (ValueError, RecursionError):
        raise InvalidSnapshot(f"{path.name}: invalid JSON") from None
    require(isinstance(obj, dict), f"{path.name}: expected a JSON object")
    return obj


def inventory(stage):
    sums = {}
    for line in text_file(file_at(stage, "SHA256SUMS.txt")).splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        require(match, "SHA256SUMS.txt: invalid sha256sum record")
        digest, name = match.groups()
        name = name.removeprefix("./")
        require(name not in sums, "SHA256SUMS.txt: duplicate artifact entry")
        sums[name] = digest.lower()
    require(sums, "SHA256SUMS.txt: no entries")
    return sums


def bytes_proof(path, expected):
    require(expected is not None, f"{path.name}: missing from the build checksum inventory")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    require(size > 0, f"{path.name}: empty package")
    computed = digest.hexdigest()
    require(computed == expected, f"{path.name}: SHA-256 differs from the build checksum inventory")
    return {"bytes": size, "sha256": computed}


def windows(stage, version, expected_base, sums):
    name = f"Studiolo_{version}_x64-setup.exe"
    sig_name = name + ".sig"
    feed = read_feed(file_at(stage, "channel", "latest.json"))
    require(feed.get("version") == version, "latest.json: wrong version")
    platforms = feed.get("platforms")
    entry = platforms.get("windows-x86_64") if isinstance(platforms, dict) else None
    require(isinstance(entry, dict), "latest.json: missing windows-x86_64 entry")
    require(entry.get("url") == f"{expected_base}/{name}", "latest.json: wrong Windows asset URL")
    sig = file_at(stage, "release", sig_name)
    signature = text_file(sig).strip()
    require(signature and entry.get("signature") == signature, "latest.json: signature absent or differs from sidecar")
    bytes_proof(sig, sums.get(sig_name))
    package = bytes_proof(file_at(stage, "release", name), sums.get(name))
    # These are the bytes saved from the Windows feed's download URL, not another metadata claim.
    bytes_proof(file_at(stage, "channel", "windows-download.exe"), package["sha256"])
    return {"asset": name, **package, "signatureSidecar": "MATCH"}


def android(stage, version, expected_base, sums):
    name = f"Studiolo_{version}_arm64-release.apk"
    feed = read_feed(file_at(stage, "channel", "android.json"))
    require(feed.get("version") == version, "android.json: wrong version")
    require(feed.get("url") == f"{expected_base}/{name}", "android.json: wrong APK asset URL")
    require(type(feed.get("size")) is int and feed["size"] > 0, "android.json: invalid APK size")
    declared = feed.get("sha256")
    require(isinstance(declared, str) and SHA256.fullmatch(declared), "android.json: invalid APK SHA-256")
    package = bytes_proof(file_at(stage, "release", name), sums.get(name))
    require(declared.lower() == package["sha256"], "android.json: APK SHA-256 differs from package")
    require(feed["size"] == package["bytes"], "android.json: APK size differs from package")
    # Android installs bytes from the fixed /apk proxy, NOT feed.url.
    bytes_proof(file_at(stage, "channel", "android-proxy.apk"), package["sha256"])
    return {"asset": name, **package, "proxyBytes": "MATCH"}


def verify(stage, version, asset_base, android_base=None):
    """Return partial per-platform evidence. Missing inputs cannot pass."""
    result = {"scope": SCOPE, "version": version, "status": "BLOCKED",
              "windows": {"status": "NOT_RUN"}, "android": {"status": "NOT_RUN"},
              "notChecked": ["live-publication", "platform-signature-authenticity", "native-install-or-rollback", "macOS"]}
    try:
        require(isinstance(version, str) and STABLE_VERSION.fullmatch(version), "only an explicit stable X.Y.Z version is supported")
        desktop_url = base_url(asset_base)
        android_url = base_url(android_base) if android_base is not None else desktop_url
        require(stage.is_dir() and not stage.is_symlink(), "stage must be a local directory, not a symlink")
        sums = inventory(stage)
    except (InvalidSnapshot, OSError) as error:
        result["reason"] = str(error) if isinstance(error, InvalidSnapshot) else "could not read build checksum inventory"
        return result
    for key, checker, expected in (("windows", windows, desktop_url), ("android", android, android_url)):
        try:
            result[key] = {"status": "PASS", **checker(stage, version, expected, sums)}
        except (InvalidSnapshot, OSError) as error:
            result[key] = {"status": "BLOCKED", "reason": str(error) if isinstance(error, InvalidSnapshot) else "could not read snapshot files"}
    if all(result[key]["status"] == "PASS" for key in ("windows", "android")):
        result["status"] = "PASS"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True, help="local snapshot, see docs/release-candidate-preflight.md")
    parser.add_argument("--version", required=True)
    parser.add_argument("--asset-base-url", required=True, help="expected package URL directory; never fetched")
    parser.add_argument("--android-asset-base-url", help="only if APK manifest URLs use a different base")
    args = parser.parse_args()
    result = verify(args.stage, args.version, args.asset_base_url, args.android_asset_base_url)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
