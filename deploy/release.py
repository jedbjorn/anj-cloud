#!/usr/bin/env python3
"""Client releases (spec #37 U-core, U-publish; decision #159; spec #63). Runs on the VM host, standard
library plus the `openssl` command (3.0+); never builds anything.

A normal release is `assemble`, the publish step of the public repository, then `confirm`
(spec #63): the public release is the one publication place, and every household's server fetches
it from there. `publish` stays for dev and review stacks, and as the manual way into production
when GitHub cannot be used.

    release.py keygen [--key-dir DIR] [--public-out FILE]
        Once per household: create the Ed25519 release key. The private key goes to
        ~/.local/share/anj-cloud/release-key/release-key.pem (directory 0700, file 0600) and never
        leaves the VM host; the public key is written to the client's built-in key file
        (apps/client/assets/release/household-release-key.pub) for a reviewed commit. Refuses
        when a key already exists. Prints the key id and the public key's SHA-256 fingerprint
        (for the decision log), never the private key.

    release.py publish --target linux-x86_64 --artifact <anj-cloud-linux-x86_64-*.tar.gz>
    release.py publish --target macos-arm64 --artifact <anj-cloud-macos-arm64-*.zip>
    release.py publish --target windows-x64 --artifact <anj-cloud-*-windows-x86_64.zip>
                       [--min-client-version-code N] [--dry-run]
                       [--ssh-host anj-prod] [--ssh-config FILE]
                       | --local-project NAME [--port N] [--source-ref REF]
        Takes an artifact apps/client/tool/package_linux.py built (macOS: tool/macos/release_macos.sh;
        Windows: tool/windows/package.ps1 with -VersionCode and -Version) and publishes it signed:
          - its receipt's source commit must be in origin/main (fetched first) and its
            version_code must be that commit's apps/client/release-version.json;
          - its built-in release key must be the key that signs it (a release that trusts another
            key could never update itself again);
          - its version_code must be above the release the target serves now;
          - the manifest {version, version_code, size, sha256, key_id, signature} is signed with
            the VM host key over services/access/release_manifest.py signed_message;
          - it is published through the operator's release-publish: by default over
            `ssh -F ~/.local/share/anj-cloud/prod-vm/ssh_config anj-prod` in the production VM
            (the files are copied to a private temporary directory there and removed after);
            with --local-project, against a dev or review stack on this host (only there may
            --source-ref name another ref than origin/main, for disposable test builds).
        --dry-run checks and signs but publishes nothing.

    release.py publish --target android-arm64 --artifact <anj-cloud-android-*.apk> [--dry-run]
                       [--ssh-host anj-prod] [--ssh-config FILE]
                       | --local-project NAME [--port N] [--source-ref REF] [--signer-sha256 HEX]
        Publishes a signed release APK apps/client/tool/android/release_android.py built (spec #40
        R1). The same rules, with Android's own trust (decision #108 Q6): no household key; the
        APK must be cloud.anj.anj_cloud signed by exactly one certificate, the one pinned in
        apps/client/android/release-signer.sha256 (a rotated key is a reviewed change there); its
        cloud.anj.source_head commit must be in origin/main and its versionCode that commit's
        committed release number, above the served release's. The manifest {version, version_code,
        size, sha256, signer_sha256} is not signed: Android trusts the APK's certificate.
        --signer-sha256 (local stacks only) pins another certificate, for test keys.

    release.py assemble --version VERSION --public-repo CLONE --out DIR
                        --linux FILE --macos FILE --android FILE
                        [--min-client-version-code N] [--key-dir DIR] [--android-signing FILE]
                        [--stand-in-repo DIR]
        Prepares one public release from the four packages built for the tag v<VERSION> in the
        public repository (spec #63). It writes the release directory DIR (absolute, absent) and
        sends nothing to GitHub. It reads the tag and main (git), release numbers and the
        Windows build artifacts (gh) from the deployment profile's [repo] github. CLONE is any full clone: it only holds
        the objects, and its own `origin`, branches and tags are neither asked nor trusted.
        --stand-in-repo (tests and review stacks) names a local git repository to read instead of
        GitHub, for the tag, main and the release numbers alike; any other address is refused,
        because the tag and the numbers would then come from two repositories.
          1. the tag v<VERSION> exists in the public repository and names a commit on its main;
          2. the three supplied packages and the Windows package downloaded from the successful
             tag run name that commit, VERSION and release number. The setup carries that zip;
          3. the Android package (built unsigned in public) is signed with the keystore of
             --android-signing (default ~/.local/share/anj-cloud/signing/android/key.properties)
             and its certificate equals the deployment profile's;
          4. each desktop package trusts the release key, which is the profile's [release] key_id;
          5. the release number is above every release of that same repository;
          6. the four manifests are signed with the release key (Android with the same lines as
             desktop) and carry `asset` and `requires_server`, the server level of the tagged commit
             (services/access/server_level.py);
          7. DIR receives the four packages, a .sha256 for each, release-<target>.json for each,
             AnJ-Cloud-Setup.exe with its .sha256, and SHA256SUMS.
        A refused run writes nothing. Nothing private is written to DIR.

    release.py confirm --dir DIR [--ssh-host anj-prod] [--ssh-config FILE] | --local-project NAME [--port N]
        After the public release is published: fetches the four manifest addresses without sign-in
        and compares them with DIR, runs `release-fetch` on the server, and compares what the
        gateway now serves with DIR's manifests less their server-only fields.
"""

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path, PurePosixPath
import secrets
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlencode

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from deploy import deployment_profile, client_version  # noqa: E402
from services.access.release_manifest import (SIGNED, TARGETS, ManifestError, manifest_from, public_manifest_from,  # noqa: E402
                                              public_name, served_manifest, signed_message)

# The Linux manager's standard-library Ed25519 (one implementation of the curve checks).
_MANAGER_SOURCE = Path(__file__).resolve().parent.parent / "apps/client/tool/linux_install.py"
_spec = importlib.util.spec_from_file_location("anj_linux_install_for_release", _MANAGER_SOURCE)
_manager = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_manager)

KEY_DIR = Path.home() / ".local/share/anj-cloud/release-key"
KEY_NAME = "release-key.pem"
PUBLIC_KEY_FILE = REPO / "apps/client/assets/release/household-release-key.pub"
KEY_PAYLOAD = "data/flutter_assets/assets/release/household-release-key.pub"
PUBLIC_HEADER = ("# AnJ Cloud household release key (spec #37 U-core, decision #159).\n"
                 "# The Ed25519 public key desktop builds trust for in-app updates. The private key lives on\n"
                 "# The VM host only (~/.local/share/anj-cloud/release-key/). Written by `deploy/release.py keygen`.\n")
SSH_HOST = "anj-prod"
SSH_CONFIG = Path.home() / ".local/share/anj-cloud/prod-vm/ssh_config"
PROD_OPERATOR = ("cd /srv/anj-cloud/release/current && python3 -m deploy.access_operator "
                 "--project anj-cloud-prod --state-root /srv/anj-cloud/state")
# The production ssh target is the one VM; a local stack is a dev or review stack on this host.
SOURCE_REF = "origin/main"
# Ed25519 SubjectPublicKeyInfo DER: this fixed prefix, then the 32-byte key.
SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


class Refused(Exception):
    pass


def run(argv, runner=subprocess.run, **kwargs):
    kwargs.setdefault("check", False)
    kwargs.setdefault("capture_output", True)
    return runner(argv, **kwargs)


# Keys ------------------------------------------------------------------------------------------

def key_id(raw):
    return hashlib.sha256(raw).hexdigest()[:16]


def public_line(raw):
    return "ed25519 " + base64.b64encode(raw).decode()


def parse_public(text):
    """The raw 32-byte key from a built-in key file's text, or None when it holds no key."""
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not lines:
        return None
    if len(lines) != 1 or not lines[0].startswith("ed25519 "):
        raise Refused("Malformed release key file")
    try:
        raw = base64.b64decode(lines[0][len("ed25519 "):], validate=True)
    except ValueError:
        raise Refused("Malformed release key file") from None
    if not _manager.usable_public_key(raw):
        raise Refused("Malformed release key file (not a usable Ed25519 public key)")
    return raw


def private_key_path(key_dir):
    """The private key, after checking it is ours and private (directory 0700, file 0600)."""
    directory = Path(key_dir)
    path = directory / KEY_NAME
    try:
        info, file_info = directory.lstat(), path.lstat()
    except FileNotFoundError:
        raise Refused(f"No release key at {path}. Create it once with: deploy/release.py keygen") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Refused(f"{directory} must be a private directory (0700) owned by you")
    if not stat.S_ISREG(file_info.st_mode) or file_info.st_uid != os.geteuid() or file_info.st_mode & 0o077:
        raise Refused(f"{path} must be a private file (0600) owned by you")
    return path


def public_from_private(path, runner=subprocess.run):
    done = run(["openssl", "pkey", "-in", str(path), "-pubout", "-outform", "DER"], runner)
    if done.returncode or not done.stdout.startswith(SPKI_PREFIX) or len(done.stdout) != len(SPKI_PREFIX) + 32:
        raise Refused("The release key is not an Ed25519 key openssl can read")
    return done.stdout[len(SPKI_PREFIX):]


def keygen(key_dir=KEY_DIR, public_out=PUBLIC_KEY_FILE, runner=subprocess.run):
    key_dir = Path(key_dir)
    path = key_dir / KEY_NAME
    # Nothing is created or written through a symlink (review L6): the key must land where named.
    if key_dir.is_symlink() or (key_dir.exists() and not key_dir.is_dir()):
        raise Refused(f"{key_dir} is a symlink or not a directory; nothing was written.")
    if path.exists() or path.is_symlink():
        raise Refused(f"A release key already exists at {path}; nothing was changed. Rotation is a new key and a manual reinstall (spec #37 rule 2).")
    public_out = Path(public_out)
    if public_out.exists() and parse_public(public_out.read_text()) is not None:
        raise Refused(f"{public_out} already holds a key; nothing was changed.")
    previous = os.umask(0o077)
    try:
        key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        key_dir.chmod(0o700)
        done = run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(path)], runner)
        if done.returncode:
            path.unlink(missing_ok=True)
            raise Refused("openssl could not create the key: " + done.stderr.decode(errors="replace").strip())
        path.chmod(0o600)
    finally:
        os.umask(previous)
    raw = public_from_private(private_key_path(key_dir), runner)
    public_out.parent.mkdir(parents=True, exist_ok=True)
    public_out.write_text(PUBLIC_HEADER + public_line(raw) + "\n")
    return {"private_key": str(path), "public_key_file": str(public_out), "key_id": key_id(raw),
            "public_key_sha256": hashlib.sha256(raw).hexdigest(), "public_key": public_line(raw),
            "next": "Put public_key and key_id in your deployment profile ([release] in profile.toml; the public "
                    "key file is generated from it by apps/client/tool/apply_profile.py); keep an offline copy of "
                    "the private key."}


def sign(path, message, runner=subprocess.run):
    with tempfile.TemporaryDirectory(prefix="anj-release-sign-") as temporary:
        source, target = Path(temporary) / "message", Path(temporary) / "signature"
        source.write_bytes(message)
        done = run(["openssl", "pkeyutl", "-sign", "-inkey", str(path), "-rawin", "-in", str(source), "-out", str(target)], runner)
        if done.returncode or not target.exists() or target.stat().st_size != 64:
            raise Refused("openssl could not sign the release manifest")
        signature = target.read_bytes()
        verify = run(["openssl", "pkeyutl", "-verify", "-inkey", str(path), "-rawin", "-in", str(source), "-sigfile", str(target)], runner)
        if verify.returncode:
            raise Refused("The signature did not verify with the release key")
    return signature


# Artifacts -------------------------------------------------------------------------------------

def artifact_facts(path):
    """(receipt, built-in public key or None, size, sha256) of a Linux release archive."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise Refused("The artifact must be a regular file")
    checksum, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            checksum.update(chunk)
            size += len(chunk)
    receipt = key = None
    tops = set()
    try:
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                parts = PurePosixPath(member.name).parts
                if not parts:
                    continue
                tops.add(parts[0])
                relative = "/".join(parts[1:])
                if member.isreg() and relative == "bundle-receipt.json" and member.size < 4 << 20:
                    receipt = json.loads(tar.extractfile(member).read())
                elif member.isreg() and relative == KEY_PAYLOAD and member.size < 64 << 10:
                    key = parse_public(tar.extractfile(member).read().decode())
    except (tarfile.TarError, OSError, ValueError, UnicodeError) as error:
        raise Refused(f"The artifact is not a readable release archive ({error})") from None
    if not isinstance(receipt, dict) or len(tops) != 1:
        raise Refused("The artifact has no release receipt (build it with apps/client/tool/package_linux.py)")
    source, code = receipt.get("source_head"), receipt.get("version_code")
    if (receipt.get("platform") != "Linux x86_64" or not isinstance(source, str) or len(source) != 40
            or type(code) is not int or code < 1 or not isinstance(receipt.get("version"), str)):
        raise Refused("The artifact's receipt has no source commit, version or version_code "
                      "(package it with a package_linux.py that stamps them)")
    if tops.pop() != f"anj-cloud-linux-x86_64-{source[:12]}":
        raise Refused("The artifact's directory does not match its source commit")
    return receipt, key, size, checksum.hexdigest()


MACOS_APP = "AnJ Cloud.app"
MACOS_RECEIPT = MACOS_APP + "/Contents/Resources/bundle-receipt.json"
MACOS_KEY = MACOS_APP + "/Contents/Frameworks/App.framework/Versions/A/Resources/flutter_assets/assets/release/household-release-key.pub"


def macos_artifact_facts(path):
    """(receipt, built-in public key or None, size, sha256) of a macOS release archive (spec #40
    R2): the zip apps/client/tool/macos/release_macos.sh fetches, holding one AnJ Cloud.app whose
    Contents/Resources/bundle-receipt.json package_release.sh stamped."""
    import zipfile
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise Refused("The artifact must be a regular file")
    checksum, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            checksum.update(chunk)
            size += len(chunk)
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            tops = {PurePosixPath(name).parts[0] for name in names if PurePosixPath(name).parts} - {"__MACOSX"}
            receipt = json.loads(archive.read(MACOS_RECEIPT)) if MACOS_RECEIPT in names else None
            key = parse_public(archive.read(MACOS_KEY).decode()) if MACOS_KEY in names else None
    except (zipfile.BadZipFile, OSError, ValueError, UnicodeError, KeyError) as error:
        raise Refused(f"The artifact is not a readable macOS release archive ({error})") from None
    if tops != {MACOS_APP} or not isinstance(receipt, dict):
        raise Refused("The artifact has no release receipt (build it with apps/client/tool/macos/release_macos.sh)")
    source, code = receipt.get("source_head"), receipt.get("version_code")
    if (receipt.get("target") != "macos-arm64" or not isinstance(source, str) or len(source) != 40
            or type(code) is not int or code < 1 or not isinstance(receipt.get("version"), str)):
        raise Refused("The artifact's receipt has no source commit, version or version_code "
                      "(package it with tool/macos/release_macos.sh)")
    if not path.name.endswith(f"-{source[:12]}.zip"):
        raise Refused("The artifact's name does not match its source commit")
    return receipt, key, size, checksum.hexdigest()


# What the Windows manager's own ZIP reader and release check refuse (apps/client/tool/windows_manager/zip.dart,
# manager.dart `validRelative`): an archive published past these would be downloaded by every client and
# refused by each of them, on every check.
WINDOWS_MAX_MEMBERS = 10000
WINDOWS_MAX_UNPACKED = 2 * 1024 * 1024 * 1024
# manager.dart `requiredFiles`: what every Windows release must carry (tests/test_release_tool.py
# reads the Dart list and compares).
WINDOWS_REQUIRED = frozenset({
    "anj_cloud.exe", "flutter_windows.dll", "anj_rootfs.dll", "anj-cloud-manager.exe", "data/app.so",
    "data/icudtl.dat", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"})
WINDOWS_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$)")


def windows_member_refusal(info):
    """Why the Windows manager would refuse this ZIP member; None when it would not."""
    import stat as stat_module
    import zipfile
    if info.flag_bits & 0x1:
        return "is encrypted"
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return "uses a compression other than stored or deflate"
    if info.file_size >= 0xFFFFFFFF or info.compress_size >= 0xFFFFFFFF or info.header_offset >= 0xFFFFFFFF:
        return "needs ZIP64"
    extra = info.extra
    while len(extra) >= 4:   # the manager reads sizes from the fixed fields only
        kind, length = struct.unpack("<HH", extra[:4])
        if kind == 0x0001:
            return "carries a ZIP64 extra field"
        extra = extra[4 + length:]
    kind = stat_module.S_IFMT(info.external_attr >> 16)
    if info.create_system == 3 and kind not in (0, stat_module.S_IFREG, stat_module.S_IFDIR):
        return "is a link or special file"
    name = info.orig_filename
    if not info.flag_bits & 0x800 and not name.isascii():
        return "has a name that is not UTF-8"
    directory = name.endswith("/")
    if directory and info.file_size:
        return "is a directory with data"
    name = name[:-1] if directory else name
    if not name or name.startswith("/") or "\\" in name:
        return "has an absolute or backslash name"
    for part in name.split("/"):
        if (not part or part in (".", "..") or len(part) > 255 or part.endswith((".", " "))
                or any(ord(c) < 0x20 or c in '<>:"|?*' for c in part)
                or WINDOWS_RESERVED.fullmatch(part.split(".")[0].rstrip().upper())):
            return "has a name Windows cannot hold"
    return None


def windows_payload_refusal(archive, members, top, receipt):
    """Why the manager's release check (manager.dart `_validate`) would refuse this payload; None when it
    would not: the files are exactly those the receipt lists, each with its hash, and the required ones
    are there. Reading every member also checks its CRC-32, as the manager's extraction does."""
    hashes = receipt.get("files_sha256")
    if not isinstance(hashes, dict) or not WINDOWS_REQUIRED <= hashes.keys():
        return "its receipt does not list every file a release must carry"
    files = {info.orig_filename[len(top) + 1:]: info for info in members if not info.orig_filename.endswith("/")}
    if files.keys() != hashes.keys() | {"bundle-receipt.json"}:
        return "its files are not exactly those its receipt lists"
    for name, expected in hashes.items():
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            return "its receipt has an invalid hash"
        if hashlib.sha256(archive.read(files[name])).hexdigest() != expected:
            return f"{name} does not match its receipt hash"
    return None


def windows_artifact_facts(path):
    """(receipt, built-in public key or None, size, sha256) of a Windows release archive:
    the zip apps/client/tool/windows/package.ps1 writes, holding one
    anj-cloud-windows-x86_64-<source12> directory whose bundle-receipt.json carries the version
    (-VersionCode, -Version)."""
    import zipfile
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise Refused("The artifact must be a regular file")
    checksum, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            checksum.update(chunk)
            size += len(chunk)
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            names = archive.namelist()
            if len(members) > WINDOWS_MAX_MEMBERS or sum(info.file_size for info in members) > WINDOWS_MAX_UNPACKED:
                raise Refused("The artifact has more members or bytes than the Windows manager accepts")
            # The manager believes the end record's entry count; Python reads the central directory to its end.
            tail = path.read_bytes()[-(22 + 65535):]
            end = tail.rfind(b"PK\x05\x06")
            if end < 0 or struct.unpack("<H", tail[end + 10:end + 12])[0] != len(members):
                raise Refused("The Windows manager would refuse this artifact: its end record miscounts the members")
            # Python tolerates bytes in front of an archive and adjusts every offset; the manager does not.
            if members and min(info.header_offset for info in members) != 0:
                raise Refused("The Windows manager would refuse this artifact: bytes precede the archive")
            seen = set()
            for info in members:
                refusal = windows_member_refusal(info)
                folded = info.orig_filename.rstrip("/").lower()
                if refusal is None and folded in seen:
                    refusal = "repeats a name (Windows names ignore case)"
                if refusal:
                    raise Refused(f"The Windows manager would refuse this artifact: a member {refusal}")
                seen.add(folded)
            tops = {PurePosixPath(name).parts[0] for name in names if PurePosixPath(name).parts}
            top = next(iter(tops)) if len(tops) == 1 else ""
            # As text in UTF-8, as the manager reads it (json.loads on bytes would also take UTF-16).
            receipt = (json.loads(archive.read(f"{top}/bundle-receipt.json").decode("utf-8-sig"))
                       if f"{top}/bundle-receipt.json" in names else None)
            key = parse_public(archive.read(f"{top}/{KEY_PAYLOAD}").decode()) if f"{top}/{KEY_PAYLOAD}" in names else None
            payload = windows_payload_refusal(archive, members, top, receipt) if isinstance(receipt, dict) else None
    except (zipfile.BadZipFile, OSError, ValueError, UnicodeError, KeyError) as error:
        raise Refused(f"The artifact is not a readable Windows release archive ({error})") from None
    if not isinstance(receipt, dict):
        raise Refused("The artifact has no release receipt (build it with apps/client/tool/windows/package.ps1)")
    if payload:
        raise Refused(f"The Windows manager would refuse this artifact: {payload}")
    source, code = receipt.get("source_head"), receipt.get("version_code")
    if (receipt.get("platform") != "Windows x86_64" or not isinstance(source, str) or len(source) != 40
            or type(code) is not int or code < 1 or not isinstance(receipt.get("version"), str)):
        raise Refused("The artifact's receipt has no source commit, version or version_code "
                      "(package it with tool/windows/package.ps1 -VersionCode <n> -Version <v>)")
    if top != f"anj-cloud-windows-x86_64-{source[:12]}":
        raise Refused("The artifact's directory does not match its source commit")
    return receipt, key, size, checksum.hexdigest()


# Desktop targets this tool publishes, and how each artifact is read.
ARTIFACT_FACTS = {"linux-x86_64": artifact_facts, "macos-arm64": macos_artifact_facts,
                  "windows-x64": windows_artifact_facts}


# The files whose code decides what is signed and how (review L5): a local edit could sign bytes
# no client accepts.
SIGNING_PATHS = ("deploy/release.py", "deploy/client_version.py", "apps/client/release-version.json", "services/access/release_manifest.py", "apps/client/tool/linux_install.py")


def check_checkout(runner=subprocess.run):
    """A full clone for ancestry verification, with the signing code as committed."""
    git = ["git", "-C", str(REPO)]
    shallow = run([*git, "rev-parse", "--is-shallow-repository"], runner)
    if shallow.returncode or shallow.stdout.decode().strip() != "false":
        raise Refused("Publish from a full clone: this checkout is shallow (or not a git checkout), so source ancestry "
                      "cannot be verified. Run `git fetch --unshallow` or use the main checkout.")
    dirty = run([*git, "status", "--porcelain", "--", *SIGNING_PATHS], runner)
    if dirty.returncode or dirty.stdout.strip():
        raise Refused("The signing code has local changes (" + ", ".join(SIGNING_PATHS) + "); commit or discard them "
                      "before publishing.")


def check_source(receipt, ref=SOURCE_REF, *, fetch=True, runner=subprocess.run):
    """The receipt's commit is in `ref` and carries the allocated release number."""
    check_checkout(runner)
    git = ["git", "-C", str(REPO)]
    if fetch:
        done = run([*git, "fetch", "--quiet", "origin", "main"], runner)
        if done.returncode:
            raise Refused("git fetch origin main failed: " + done.stderr.decode(errors="replace").strip())
    source = receipt["source_head"]
    if run([*git, "cat-file", "-e", source + "^{commit}"], runner).returncode:
        raise Refused(f"Commit {source[:12]} is not known to this checkout")
    if run([*git, "merge-base", "--is-ancestor", source, ref], runner).returncode:
        raise Refused(f"Commit {source[:12]} is not in {ref}; only merged commits are published")
    try:
        expected = client_version.version_code(REPO, source, runner)
    except ValueError as error:
        raise Refused(str(error)) from error
    if expected != receipt["version_code"]:
        raise Refused(f"The artifact's version_code {receipt['version_code']} is not its commit's "
                      f"allocated release number ({expected})")



# Targets ---------------------------------------------------------------------------------------

class SshTarget:
    """The production VM through halo-vm.sh's ssh_config; the operator CLI runs there as anj."""

    def __init__(self, host=SSH_HOST, config=None, runner=subprocess.run):
        self.host, self.runner = host, runner
        config = Path(config).expanduser() if config is not None else SSH_CONFIG
        if not config.is_file():
            raise Refused(f"ssh_config not found: {config}")
        self.config = config

    def ssh(self, command, **kwargs):
        argv = ["ssh", "-F", str(self.config), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", self.host, "--", command]
        return run(argv, self.runner, **kwargs)

    production = True

    def releases(self):
        done = self.ssh(PROD_OPERATOR + " releases")
        if done.returncode:
            raise Refused("Could not read the served releases: " + done.stderr.decode(errors="replace").strip()[-300:])
        return json.loads(done.stdout)

    def release_fetch(self):
        done = self.ssh(PROD_OPERATOR + " release-fetch")
        if done.returncode:
            raise Refused("release-fetch failed: " + done.stderr.decode(errors="replace").strip()[-300:])
        return json.loads(done.stdout)

    def publish(self, target, artifact, manifest):
        made = self.ssh("umask 077 && mktemp -d /var/tmp/anj-release.XXXXXXXX")
        directory = made.stdout.decode().strip()
        if made.returncode or not directory.startswith("/var/tmp/anj-release."):
            raise Refused("Could not create a private directory in the VM")
        remote_dir = shlex.quote(directory)
        try:
            with Path(artifact).open("rb") as stream:
                copied = self.ssh(f"cat > {remote_dir}/package", stdin=stream)
            if copied.returncode:
                raise Refused("Copying the package into the VM failed")
            written = self.ssh(f"cat > {remote_dir}/manifest.json", input=json.dumps(manifest).encode())
            if written.returncode:
                raise Refused("Copying the manifest into the VM failed")
            done = self.ssh(f"{PROD_OPERATOR} release-publish {shlex.quote(target)} {remote_dir}/package "
                            f"--manifest {remote_dir}/manifest.json")
        finally:
            self.ssh(f"rm -rf -- {remote_dir}")
        if done.returncode:
            raise Refused("release-publish refused: " + done.stderr.decode(errors="replace").strip()[-500:])
        return json.loads(done.stdout)


class LocalTarget:
    """A dev or review stack on this host (deploy/dev.py), through the same operator CLI."""

    def __init__(self, project, port=None, runner=subprocess.run, python=sys.executable):
        self.runner = runner
        self.base = [python, "-m", "deploy.access_operator", "--project", project, *(["--port", str(port)] if port else [])]

    def operator(self, *argv):
        return run([*self.base, *argv], self.runner, cwd=REPO)

    production = False

    def releases(self):
        done = self.operator("releases")
        if done.returncode:
            raise Refused("Could not read the served releases: " + done.stderr.decode(errors="replace").strip()[-300:])
        return json.loads(done.stdout)

    def release_fetch(self):
        done = self.operator("release-fetch")
        if done.returncode:
            raise Refused("release-fetch failed: " + done.stderr.decode(errors="replace").strip()[-300:])
        return json.loads(done.stdout)

    def publish(self, target, artifact, manifest):
        with tempfile.TemporaryDirectory(prefix="anj-release-") as temporary:
            path = Path(temporary) / "manifest.json"
            path.write_text(json.dumps(manifest))
            done = self.operator("release-publish", target, str(artifact), "--manifest", str(path))
        if done.returncode:
            raise Refused("release-publish refused: " + done.stderr.decode(errors="replace").strip()[-500:])
        return json.loads(done.stdout)


# Android (spec #40 R1) ---------------------------------------------------------------------------

ANDROID_TARGET = "android-arm64"
ANDROID_PACKAGE = "cloud.anj.anj_cloud"
ANDROID_PIN_FILE = REPO / "apps/client/android/release-signer.sha256"
# The files that decide what an Android release is checked against.
ANDROID_PATHS = ("apps/client/android/release-signer.sha256",)
ANDROID_TOOLCHAIN = Path.home() / ".local/share/anj-cloud/toolchains/android"


def android_pin(path=None, profile=None):
    """The pinned release certificate SHA-256 (lowercase hex): the named pin file, else the deployment
    profile's [release] android_signer_sha256, else the untracked pin file next to the sources."""
    if path is None:
        profile = profile or deployment_profile.load()
        value = (profile["release"].get("android_signer_sha256") or "").strip()
        if value:
            return _checked_pin(value)
        if not Path(ANDROID_PIN_FILE).is_file():
            raise Refused("No Android signer pin: set [release] android_signer_sha256 in the deployment profile "
                          "(deploy/profile.example.toml) or provide apps/client/android/release-signer.sha256")
    lines = [line.strip() for line in Path(path or ANDROID_PIN_FILE).read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if len(lines) != 1:
        raise Refused("The Android signer pin file must hold one lowercase SHA-256")
    return _checked_pin(lines[0])


def _checked_pin(value):
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise Refused("The Android signer pin file must hold one lowercase SHA-256")
    return value


def android_tools():
    """(aapt2, apksigner, environment) from the Android SDK's newest build-tools."""
    sdk = Path(os.environ.get("ANDROID_HOME") or ANDROID_TOOLCHAIN / "sdk")
    versions = sorted((sdk / "build-tools").glob("*"), key=lambda p: [int(x) if x.isdigit() else x for x in p.name.split(".")])
    if not versions:
        raise Refused(f"No Android build-tools under {sdk}")
    env = dict(os.environ)
    if not env.get("JAVA_HOME") and (ANDROID_TOOLCHAIN / "jdk-21").is_dir():
        env["JAVA_HOME"] = str(ANDROID_TOOLCHAIN / "jdk-21")
    if env.get("JAVA_HOME"):  # apksigner runs the `java` it finds on PATH
        env["PATH"] = str(Path(env["JAVA_HOME"]) / "bin") + os.pathsep + env.get("PATH", "")
    return versions[-1] / "aapt2", versions[-1] / "apksigner", env


def android_facts(path, runner=subprocess.run, tools=None, signed=True):
    """{package, version_code, version, source_head, signers, size, sha256} of a release APK, read
    with the SDK's aapt2 and apksigner (which also verifies the APK's signatures). signed=False
    reads a package that is not signed yet (built unsigned in public, spec #63): no signers."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise Refused("The artifact must be a regular file")
    checksum, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            checksum.update(chunk)
            size += len(chunk)
    aapt2, apksigner, env = tools or android_tools()
    badging = run([str(aapt2), "dump", "badging", str(path)], runner, env=env)
    if badging.returncode:
        raise Refused("The artifact is not a readable Android package")
    head = badging.stdout.decode(errors="replace").splitlines()[0] if badging.stdout else ""
    fields = dict(re.findall(r"(\w+)='([^']*)'", head)) if head.startswith("package:") else {}
    tree = run([str(aapt2), "dump", "xmltree", "--file", "AndroidManifest.xml", str(path)], runner, env=env)
    text = tree.stdout.decode(errors="replace") if not tree.returncode else ""
    stamp = re.search(r'A: http://schemas.android.com/apk/res/android:name\(0x[0-9a-f]+\)="cloud\.anj\.source_head"'
                      r'[^\n]*\n\s*A: http://schemas.android.com/apk/res/android:value\(0x[0-9a-f]+\)="([0-9a-f]*)"', text)
    signers = []
    if signed:
        certs = run([str(apksigner), "verify", "--print-certs", str(path)], runner, env=env)
        if certs.returncode:
            raise Refused("apksigner does not verify the artifact's signature")
        signers = re.findall(r"Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})", certs.stdout.decode(errors="replace"))
    try:
        code = int(fields.get("versionCode", ""))
    except ValueError:
        code = None
    return {"package": fields.get("name"), "version_code": code, "version": fields.get("versionName"),
            "source_head": stamp.group(1) if stamp else None, "signers": signers, "size": size,
            "sha256": checksum.hexdigest()}


EDITOR_DIAGNOSTIC_SUFFIX = "-editor-diagnostic"


def check_android_identity(facts, *, allow_editor_diagnostic=False):
    """The release-APK rules that need no signature: the app, its commit stamp and its version."""
    if facts["package"] != ANDROID_PACKAGE:
        raise Refused(f"The APK is {facts['package']!r}, not the release app {ANDROID_PACKAGE}")
    source, code = facts["source_head"], facts["version_code"]
    if not source or len(source) != 40 or not isinstance(code, int) or code < 1 or not facts["version"]:
        raise Refused("The APK has no source commit stamp, version or versionCode "
                      "(build it with apps/client/tool/android/release_android.py build)")
    if facts["version"].endswith(EDITOR_DIAGNOSTIC_SUFFIX) and not allow_editor_diagnostic:
        raise Refused("Private Android editor diagnostic builds cannot be published")


def check_android(facts, pin, *, allow_editor_diagnostic=False):
    """The release-APK rules that need no git or server: identity, one signer, the pin."""
    check_android_identity(facts, allow_editor_diagnostic=allow_editor_diagnostic)
    if len(facts["signers"]) != 1:
        raise Refused(f"The APK must have exactly one signing certificate (it has {len(facts['signers'])})")
    if facts["signers"][0] != pin:
        raise Refused(f"The APK is signed by {facts['signers'][0][:16]}…, not the pinned release certificate "
                      f"{pin[:16]}…; installed apps would refuse it")


def publish_android(artifact, destination, *, source_ref=SOURCE_REF, fetch=True, signer_sha256=None,
                    dry_run=False, runner=subprocess.run, tools=None):
    if signer_sha256 is None:
        dirty = run(["git", "-C", str(REPO), "status", "--porcelain", "--", *ANDROID_PATHS], runner)
        if dirty.returncode or dirty.stdout.strip():
            raise Refused("The Android signer pin has local changes; commit or discard them before publishing.")
    pin = (signer_sha256 or android_pin()).lower()
    facts = android_facts(artifact, runner, tools)
    check_android(facts, pin)
    check_source(facts, source_ref, fetch=fetch, runner=runner)
    current = (destination.releases().get(ANDROID_TARGET) or {}).get("current")
    if current and facts["version_code"] <= current["version_code"]:
        raise Refused(f"version_code {facts['version_code']} is not above the served release's ({current['version_code']})")
    try:
        manifest = manifest_from({"target": ANDROID_TARGET, "version": facts["version"],
                                  "version_code": facts["version_code"], "size": facts["size"],
                                  "sha256": facts["sha256"], "signer_sha256": pin}, ANDROID_TARGET)
    except ManifestError as error:
        raise Refused(str(error)) from None
    result = {"manifest": manifest, "source_head": facts["source_head"],
              "replaces": current["version_code"] if current else None}
    if dry_run:
        return {**result, "state": "dry-run: nothing published"}
    return {**result, "published": destination.publish(ANDROID_TARGET, artifact, manifest)}


def publish(target, artifact, destination, *, key_dir=KEY_DIR, source_ref=SOURCE_REF, fetch=True,
            min_client_version_code=None, dry_run=False, runner=subprocess.run, signer_sha256=None,
            expected_key_id=None):
    if target == ANDROID_TARGET:
        if min_client_version_code is not None:
            raise Refused("--min-client-version-code applies to desktop releases only")
        return publish_android(artifact, destination, source_ref=source_ref, fetch=fetch,
                               signer_sha256=signer_sha256, dry_run=dry_run, runner=runner)
    if signer_sha256 is not None:
        raise Refused("--signer-sha256 applies to android-arm64 only")
    if target not in ARTIFACT_FACTS:
        raise Refused(f"Only {', '.join(sorted(ARTIFACT_FACTS))} artifacts can be published by this tool yet"
                      if target in SIGNED
                      else "Not a desktop target; Android releases use release-publish with their APK signer")
    receipt, built_in, size, sha256 = ARTIFACT_FACTS[target](artifact)
    check_source(receipt, source_ref, fetch=fetch, runner=runner)
    key_path = private_key_path(key_dir)
    public = public_from_private(key_path, runner)
    if expected_key_id is not None and key_id(public) != expected_key_id:
        raise Refused(f"The release key is {key_id(public)}, not the deployment profile's [release] key_id "
                      f"({expected_key_id or 'empty'}); nothing was published")
    if built_in != public:
        raise Refused("The artifact's built-in release key is not the VM host release key "
                      + ("(it has none)" if built_in is None else f"(it trusts {key_id(built_in)})")
                      + "; a release must trust the key that signs it")
    current = (destination.releases().get(target) or {}).get("current")
    if current and receipt["version_code"] <= current["version_code"]:
        raise Refused(f"version_code {receipt['version_code']} is not above the served release's ({current['version_code']})")
    manifest = {"target": target, "version": receipt["version"], "version_code": receipt["version_code"],
                "size": size, "sha256": sha256, "key_id": key_id(public)}
    manifest["signature"] = base64.b64encode(sign(key_path, signed_message(manifest), runner)).decode()
    if min_client_version_code is not None:
        manifest["min_client_version_code"] = min_client_version_code
    try:
        manifest = manifest_from(manifest, target)
    except ManifestError as error:
        raise Refused(str(error)) from None
    result = {"manifest": manifest, "source_head": receipt["source_head"],
              "replaces": current["version_code"] if current else None}
    if dry_run:
        return {**result, "state": "dry-run: nothing published"}
    return {**result, "published": destination.publish(target, artifact, manifest)}


# A public release (spec #63) ----------------------------------------------------------------------

ANDROID_SIGNING = Path.home() / ".local/share/anj-cloud/signing/android/key.properties"
WINDOWS_SETUP = "AnJ-Cloud-Setup.exe"          # spec #64: the name never changes
WINDOWS_WORKFLOW = "windows-release.yml"
WINDOWS_RUN_ARTIFACT = "windows-release"
SERVER_LEVEL_PATH = "services/access/server_level.py"
SERVER_LEVEL_LINE = re.compile(r"^SERVER_LEVEL = ([0-9]{1,7})$", re.M)
CHECKSUMS = "SHA256SUMS"


GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A release's tag, as client_version.check_github_version reads tag names.
RELEASE_TAG = re.compile(r"refs/tags/(?:v|android-)(?:[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}\.)?([0-9]+)")


def public_remote(repository, stand_in=None):
    """The one address the public repository is read at, for the tag and main: GitHub, for the
    repository the deployment profile names; or a local directory standing in for it (tests and
    review stacks), which then also answers for the release numbers."""
    if stand_in is None:
        if not GITHUB_REPOSITORY.fullmatch(repository):
            raise Refused("The deployment profile's [repo] github must be <owner>/<name>")
        return f"https://github.com/{repository}.git"
    path = Path(str(stand_in))
    if "://" in str(stand_in) or not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise Refused("--stand-in-repo must be an absolute local directory that holds a git repository. The tag and "
                      "the release numbers must come from one repository: with any other address the tag would be "
                      "read there and the numbers in the deployment profile's [repo] github")
    return str(path)


def public_tag(clone, version, remote, runner=subprocess.run):
    """The commit the tag v<version> names in the public repository at `remote` (public_remote):
    the tag exists there and its commit is on that repository's main. `clone` only holds the
    objects; its own origin, branches and tags are neither asked nor trusted. Reads only."""
    git = ["git", "-C", str(clone)]
    quiet = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}      # a public repository asks for no sign-in
    shallow = run([*git, "rev-parse", "--is-shallow-repository"], runner)
    if shallow.returncode or shallow.stdout.decode().strip() != "false":
        raise Refused(f"{clone} must be a full clone")
    tag = "refs/tags/v" + version
    listed = run([*git, "ls-remote", remote, tag, "refs/heads/main"], runner, env=quiet)
    if listed.returncode:
        raise Refused("Could not read the public repository: " + listed.stderr.decode(errors="replace").strip()[-300:])
    refs = dict(reversed(line.split("\t", 1)) for line in listed.stdout.decode().splitlines() if "\t" in line)
    if tag not in refs:
        raise Refused(f"Tag v{version} does not exist in the public repository. The publish step pushes it; "
                      "this tool never creates a tag")
    if "refs/heads/main" not in refs:
        raise Refused("The public repository has no main branch")
    # Objects only (FETCH_HEAD): the clone's own branches and tags are neither trusted nor changed.
    fetched = run([*git, "fetch", "--quiet", "--no-tags", remote, "refs/heads/main", tag], runner, env=quiet)
    if fetched.returncode:
        raise Refused("Could not fetch the tag from the public repository: " + fetched.stderr.decode(errors="replace").strip()[-300:])
    peeled = run([*git, "rev-parse", "--verify", "--quiet", refs[tag] + "^{commit}"], runner)
    commit = peeled.stdout.decode().strip()
    if peeled.returncode or len(commit) != 40:
        raise Refused(f"Tag v{version} does not name a commit")
    if run([*git, "merge-base", "--is-ancestor", commit, refs["refs/heads/main"]], runner).returncode:
        raise Refused(f"Tag v{version} names commit {commit[:12]}, which is not on the public repository's main")
    return commit


def check_stand_in_version(clone, remote, version, code, runner=subprocess.run):
    """The number check against a local stand-in: above the number of every other release tag of
    that same repository. GitHub is not asked."""
    listed = run(["git", "-C", str(clone), "ls-remote", "--tags", "--refs", remote], runner)
    if listed.returncode:
        raise Refused("Cannot read the stand-in repository's tags; nothing was written")
    highest = 0
    for line in listed.stdout.decode().splitlines():
        name = line.partition("\t")[2]
        match = RELEASE_TAG.fullmatch(name)
        if match and name != "refs/tags/v" + version:
            highest = max(highest, int(match[1]))
    if code <= highest:
        raise Refused(f"version_code {code} is not above the stand-in repository's highest release tag ({highest}); "
                      "releases are never replaced or reused")


def server_level(clone, commit, runner=subprocess.run):
    """The server level the source of `commit` states (spec #63, Compatibility Hold)."""
    shown = run(["git", "-C", str(clone), "show", f"{commit}:{SERVER_LEVEL_PATH}"], runner)
    levels = SERVER_LEVEL_LINE.findall(shown.stdout.decode(errors="replace")) if not shown.returncode else []
    if len(levels) != 1 or int(levels[0]) < 1:
        raise Refused(f"Commit {commit[:12]} does not state one server level in {SERVER_LEVEL_PATH}")
    return int(levels[0])


def android_signing(properties):
    """(keystore, alias, store password, key password) from Gradle's key.properties
    (apps/client/tool/android/release_android.py keygen), after checking the file is private."""
    path = Path(properties)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise Refused(f"No Android signing properties at {path} (apps/client/tool/android/release_android.py keygen)") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Refused(f"{path} must be a private file (0600) owned by you")
    values = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line and not line.startswith("#"))
    try:
        store, alias = Path(values["storeFile"]), values["keyAlias"]
        passwords = values["storePassword"], values.get("keyPassword") or values["storePassword"]
    except KeyError as error:
        raise Refused(f"{path} lacks {error.args[0]}") from None
    if store.is_symlink() or not store.is_file():
        raise Refused("The Android keystore named by the signing properties is not a regular file")
    return store, alias, *passwords


def sign_android(unsigned, signed, properties, runner=subprocess.run, tools=None):
    """Sign the unsigned package into `signed` with the keystore. The passwords travel in the
    environment of apksigner only, never on a command line."""
    store, alias, store_password, key_password = android_signing(properties)
    _aapt2, apksigner, env = tools or android_tools()
    env = {**env, "ANJ_ANDROID_STORE_PASSWORD": store_password, "ANJ_ANDROID_KEY_PASSWORD": key_password}
    done = run([str(apksigner), "sign", "--ks", str(store), "--ks-type", "PKCS12", "--ks-key-alias", alias,
                "--ks-pass", "env:ANJ_ANDROID_STORE_PASSWORD", "--key-pass", "env:ANJ_ANDROID_KEY_PASSWORD",
                "--v4-signing-enabled", "false", "--out", str(signed), str(unsigned)], runner, env=env)
    if done.returncode or not Path(signed).is_file():
        raise Refused("apksigner could not sign the Android package")


def file_sha256(path):
    checksum, size = hashlib.sha256(), 0
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            checksum.update(chunk)
            size += len(chunk)
    return size, checksum.hexdigest()


def public_asset_names(version, code, commit, macos_name):
    if not re.fullmatch(rf"anj-cloud-macos-arm64-[0-9A-Za-z._]+\+{code}-{commit[:12]}\.zip", macos_name):
        raise Refused("The macOS package must be named anj-cloud-macos-arm64-<bundle version>+<release number>-<commit12>.zip")
    return {"linux-x86_64": f"anj-cloud-linux-x86_64-{commit[:12]}.tar.gz",
            "windows-x64": f"anj-cloud-{commit[:12]}-windows-x86_64.zip",
            "macos-arm64": macos_name, ANDROID_TARGET: f"anj-cloud-{version}.apk"}


def download_windows_release(repository, tag, commit, directory, runner):
    """Read the exact Windows tag run and download its immutable artifact to a private directory."""
    query = urlencode({"branch": tag, "event": "push", "head_sha": commit, "per_page": 100})
    endpoint = f"repos/{repository}/actions/workflows/{WINDOWS_WORKFLOW}/runs?{query}"
    try:
        response = run(["gh", "api", "--hostname", "github.com", endpoint], runner, timeout=30)
        if response.returncode:
            raise ValueError()
        records = json.loads(response.stdout)["workflow_runs"]
        candidates = [record for record in records
                      if record["head_sha"] == commit and record["head_branch"] == tag
                      and record["event"] == "push"
                      and record["head_repository"]["full_name"].lower() == repository.lower()]
        latest = max(candidates, key=lambda record: record["id"])
        run_id = latest["id"]
        if type(run_id) is not int or run_id < 1:
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        raise Refused("Could not verify the Windows release workflow run for the tag") from None
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise Refused("The latest Windows release workflow run for the tag has not succeeded")

    try:
        response = run(["gh", "run", "download", str(run_id), "--repo", f"github.com/{repository}", "--name", WINDOWS_RUN_ARTIFACT,
                        "--dir", str(directory)], runner, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise Refused("Could not download the Windows release run artifact") from None
    if response.returncode:
        raise Refused("Could not download the Windows release run artifact")

    package = directory / f"anj-cloud-{commit[:12]}-windows-x86_64.zip"
    setup = directory / WINDOWS_SETUP
    expected = {package, setup, *(file.with_suffix(file.suffix + ".sha256") for file in (package, setup))}
    if set(directory.iterdir()) != expected or any(file.is_symlink() or not file.is_file() for file in expected):
        raise Refused("The Windows release run must contain the zip, the setup and their two checksum files")
    for file in (package, setup):
        checksum = file.with_suffix(file.suffix + ".sha256")
        if checksum.stat().st_size > 256:
            raise Refused(f"The Windows release artifact checksum is invalid for {file.name}")
        record = checksum.read_text(encoding="ascii").strip()
        match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+(\S+)", record)
        if not match or match[2] != file.name or match[1].lower() != file_sha256(file)[1]:
            raise Refused(f"The Windows release artifact checksum is invalid for {file.name}")
    return package, setup


def verify_setup_payload(setup, archive_facts, directory, runner):
    try:
        done = run(["innoextract", "--extract", "--silent", "--collisions=error", "--include", "release.zip",
                    "--output-dir", str(directory), str(setup)], runner, timeout=120)
    except FileNotFoundError:
        raise Refused("Install innoextract with support for Inno Setup 6.4.0 to verify the Windows setup") from None
    except (OSError, subprocess.SubprocessError):
        raise Refused("Could not extract the zip from the Windows setup") from None
    payloads = list(directory.rglob("release.zip"))
    if done.returncode or len(payloads) != 1 or payloads[0].is_symlink() or not payloads[0].is_file():
        raise Refused("Could not extract one release zip from the Windows setup (Inno Setup 6.4.0)")
    if file_sha256(payloads[0]) != archive_facts:
        raise Refused("The Windows setup carries a different zip from the Windows release package")


def assemble(version, packages, out, *, public_repo, windows_setup=None, key_dir=KEY_DIR, signing=ANDROID_SIGNING,
             min_client_version_code=None, profile=None, runner=subprocess.run, tools=None, stand_in=None):
    """The release directory of one public release (spec #63, Release Tool). `packages` maps each
    of the four targets to its package file. Refuses, writing nothing, unless every check passes.
    The tag, main and the release numbers are read from one repository: the profile's [repo] github,
    or the local `stand_in` directory (tests and review stacks). `public_repo` only holds objects."""
    out = Path(out)
    if not out.is_absolute() or out.exists() or out.is_symlink() or not out.parent.is_dir():
        raise Refused("--out must be an absolute directory that does not exist yet, in a directory that does")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}", version):
        raise Refused("--version must be the release's version, as in its tag v<version>")
    profile = profile or deployment_profile.load()
    repository, expected_key = profile["repo"].get("github", ""), profile["release"].get("key_id", "")
    if profile.get("placeholder") or not repository or not expected_key:
        raise Refused("assemble needs the deployment profile: [repo] github and [release] key_id")
    remote = public_remote(repository, stand_in)
    pin = android_pin(profile=profile)
    required = TARGETS if stand_in is not None else set(TARGETS) - {"windows-x64"}
    missing = [target for target in sorted(required) if not packages.get(target)]
    if missing:
        raise Refused("A release is all four platforms or nothing; missing: " + ", ".join(missing))
    if stand_in is not None and (windows_setup is None or Path(windows_setup).is_symlink()
                                 or not Path(windows_setup).is_file()):
        raise Refused(f"A stand-in release carries the Windows setup; give --windows-setup <{WINDOWS_SETUP}>")
    check_checkout(runner)
    # 1. The tag, in the public repository (never the clone's own origin).
    commit = public_tag(public_repo, version, remote, runner)
    try:
        code = client_version.version_code(public_repo, commit, runner)
    except ValueError as error:
        raise Refused(str(error)) from error
    level = server_level(public_repo, commit, runner)
    with tempfile.TemporaryDirectory(prefix="anj-windows-release-") as directory:
        scratch = Path(directory)
        if stand_in is None:
            incoming = scratch / "artifact"
            incoming.mkdir()
            zip_path, setup_path = download_windows_release(repository, "v" + version, commit, incoming, runner)
            for supplied, official in ((packages.get("windows-x64"), zip_path), (windows_setup, setup_path)):
                if supplied is not None and file_sha256(supplied) != file_sha256(official):
                    raise Refused(f"The supplied {official.name} differs from the Windows tag run artifact")
            packages = {**packages, "windows-x64": zip_path}
            windows_setup = setup_path
        # 2. The set: all four name the tagged commit, the version and the commit's release number.
        facts = {}
        for target in sorted(TARGETS):
            if target == ANDROID_TARGET:
                found = android_facts(packages[target], runner, tools, signed=False)
                check_android_identity(found)
                facts[target] = {"source_head": found["source_head"], "version": found["version"],
                                 "version_code": found["version_code"]}
            else:
                receipt, built_in, size, sha256 = ARTIFACT_FACTS[target](packages[target])
                facts[target] = {"source_head": receipt["source_head"], "version": receipt["version"],
                                 "version_code": receipt["version_code"], "key": built_in, "size": size, "sha256": sha256}
            for name, wanted in (("source_head", commit), ("version", version), ("version_code", code)):
                if facts[target][name] != wanted:
                    shown = facts[target][name][:12] if name == "source_head" else facts[target][name]
                    raise Refused(f"The {target} package names {name} {shown}, not the tagged release's "
                                  f"{wanted[:12] if name == 'source_head' else wanted}; all four must be built from tag v{version}")
        names = public_asset_names(version, code, commit, Path(packages["macos-arm64"]).name)
        windows_facts = facts["windows-x64"]
        setup_digest = file_sha256(windows_setup)
        verify_setup_payload(windows_setup, (windows_facts["size"], windows_facts["sha256"]), scratch / "payload", runner)
        # 4. Each desktop package trusts the key that signs it, and that key is the profile's.
        key_path = private_key_path(key_dir)
        public = public_from_private(key_path, runner)
        if key_id(public) != expected_key:
            raise Refused(f"The release key is {key_id(public)}, not the deployment profile's [release] key_id ({expected_key})")
        for target in sorted(SIGNED):
            built_in = facts[target]["key"]
            if built_in != public:
                raise Refused(f"The {target} package's built-in release key is not the release key "
                              + ("(it has none)" if built_in is None else f"(it trusts {key_id(built_in)})")
                              + "; a release must trust the key that signs it")
        if min_client_version_code is not None and not 1 <= min_client_version_code <= code:
            raise Refused("--min-client-version-code must be a whole number from 1 to the release number")
        # 5. The number, against every release of the same repository the tag was read from.
        if stand_in is None:
            try:
                client_version.check_github_version(repository, code, runner)
            except ValueError as error:
                raise Refused(str(error).replace("nothing was published", "nothing was written")) from error
        else:
            check_stand_in_version(public_repo, remote, version, code, runner)
        staging = out.with_name(f".{out.name}.{secrets.token_hex(4)}.assembling")
        staging.mkdir(mode=0o755)
        try:
            # 3. The Android package: signed here, by the certificate the profile names.
            sign_android(packages[ANDROID_TARGET], staging / names[ANDROID_TARGET], signing, runner, tools)
            (staging / (names[ANDROID_TARGET] + ".idsig")).unlink(missing_ok=True)
            signed = android_facts(staging / names[ANDROID_TARGET], runner, tools)
            check_android(signed, pin)
            if any(signed[name] != facts[ANDROID_TARGET][name] for name in ("source_head", "version", "version_code")):
                raise Refused("The signed Android package no longer carries the commit and version it was built with")
            facts[ANDROID_TARGET].update(size=signed["size"], sha256=signed["sha256"])
            for target in sorted(SIGNED):
                shutil.copyfile(packages[target], staging / names[target])
                if file_sha256(staging / names[target]) != (facts[target]["size"], facts[target]["sha256"]):
                    raise Refused(f"The {target} package changed while it was copied")
            shutil.copyfile(windows_setup, staging / WINDOWS_SETUP)
            if file_sha256(staging / WINDOWS_SETUP) != setup_digest:
                raise Refused("The Windows setup changed while it was copied")
            # 6. The four manifests, signed by the release key over the same lines.
            manifests = {}
            for target in sorted(TARGETS):
                manifest = {"target": target, "version": version, "version_code": code, "size": facts[target]["size"],
                            "sha256": facts[target]["sha256"], "key_id": key_id(public)}
                manifest["signature"] = base64.b64encode(sign(key_path, signed_message(manifest), runner)).decode()
                if target == ANDROID_TARGET:
                    manifest["signer_sha256"] = pin
                elif min_client_version_code is not None:
                    manifest["min_client_version_code"] = min_client_version_code
                manifest.update(asset=names[target], requires_server=level)
                try:
                    manifests[target] = public_manifest_from(manifest, target)
                except ManifestError as error:
                    raise Refused(f"{target}: {error}") from None
                (staging / public_name(target)).write_text(json.dumps(manifests[target], indent=2) + "\n")
            # 7. Checksums: one beside each package and the setup, and one list of everything.
            sums = {}
            for entry in sorted(staging.iterdir()):
                sums[entry.name] = file_sha256(entry)[1]
            for name in (*names.values(), WINDOWS_SETUP):
                (staging / (name + ".sha256")).write_text(f"{sums[name]}  {name}\n")
            (staging / CHECKSUMS).write_text("".join(f"{digest}  {name}\n" for name, digest in sorted(sums.items())))
            for entry in staging.iterdir():
                entry.chmod(0o644)
            os.rename(staging, out)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return {"state": "assembled: nothing was sent to GitHub",
                "read_from": "the deployment profile's [repo] github" if stand_in is None else "a local stand-in repository",
                "directory": str(out), "tag": "v" + version,
                "commit": commit, "version": version, "version_code": code, "requires_server": level,
                "key_id": key_id(public), "android_signer_sha256": pin,
                "assets": sorted(entry.name for entry in out.iterdir()), "manifests": manifests}


def directory_manifests(directory):
    """{target: (bytes, public manifest)} of a release directory `assemble` wrote."""
    found = {}
    for target in sorted(TARGETS):
        path = Path(directory) / public_name(target)
        try:
            body = path.read_bytes()
            found[target] = body, public_manifest_from(json.loads(body), target)
        except OSError:
            raise Refused(f"{directory} has no {public_name(target)}") from None
        except (ValueError, ManifestError) as error:
            raise Refused(f"{public_name(target)} in {directory} is not a release manifest ({error})") from None
    return found


def confirm(directory, destination, *, profile=None, source=None):
    """After publication (spec #63): the four public manifests equal the directory's, the server
    fetches, and the gateway serves the directory's manifests less their server-only fields."""
    from deploy import release_fetch

    manifests = directory_manifests(directory)
    if source is None:
        profile = profile or deployment_profile.load()
        repository = profile["repo"].get("github", "")
        if profile.get("placeholder") or not repository:
            raise Refused("confirm needs the deployment profile's [repo] github")
        try:
            source = release_fetch.source_for(repository, production=destination.production)
        except (RuntimeError, ValueError) as error:
            raise Refused(str(error)) from None
    differences, public = [], {}
    for target, (body, _manifest) in manifests.items():
        try:
            answer = source.manifest(target)
        except (release_fetch.Unreachable, release_fetch.Refused) as error:
            public[target] = f"could not be read ({error})"
        else:
            public[target] = ("the latest public release has none" if answer is None
                              else "matches the directory" if answer == body else "differs from the directory")
        if public[target] != "matches the directory":
            differences.append(f"{target}: the public manifest {public[target]}")
    fetched = destination.release_fetch()
    served, shown = destination.releases(), {}
    for target, (_body, manifest) in manifests.items():
        row = served.get(target) or {}
        current = row.get("current")
        shown[target] = {"version_code": current["version_code"] if current else None, "fetch": row.get("fetch"),
                         "matches": current == served_manifest(manifest, target)}
        if not shown[target]["matches"]:
            differences.append(f"{target}: the gateway serves {shown[target]['version_code'] or 'no release'}, "
                               f"not the directory's release {manifest['version_code']}")
    return {"state": "differs" if differences else "confirmed", "differences": differences, "public": public,
            "release_fetch": fetched.get("state"), "served": shown}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    keys = sub.add_parser("keygen", help="Create the household release key (once)")
    keys.add_argument("--key-dir", type=Path, default=KEY_DIR)
    keys.add_argument("--public-out", type=Path, default=PUBLIC_KEY_FILE)
    out = sub.add_parser("publish", help="Sign and publish a packaged desktop release")
    out.add_argument("--target", required=True)
    out.add_argument("--artifact", type=Path, required=True)
    out.add_argument("--key-dir", type=Path, default=KEY_DIR)
    out.add_argument("--min-client-version-code", type=int)
    out.add_argument("--dry-run", action="store_true")
    out.add_argument("--ssh-host", default=SSH_HOST)
    out.add_argument("--ssh-config", type=Path)
    out.add_argument("--local-project", help="A dev or review stack on this host instead of production")
    out.add_argument("--port", type=int)
    out.add_argument("--source-ref", help="With --local-project only: the ref the commit must be in (default origin/main)")
    out.add_argument("--signer-sha256", help="android-arm64 with --local-project only: the test certificate to pin")
    made = sub.add_parser("assemble", help="Check and sign all four platforms into a release directory; sends nothing")
    made.add_argument("--version", required=True, help="The release's version; its tag is v<version>")
    made.add_argument("--public-repo", type=Path, required=True,
                      help="A full clone to hold the objects; the tag and main are read from the profile's [repo] github")
    made.add_argument("--stand-in-repo", type=Path,
                      help="Tests and review stacks: a local git repository read instead of GitHub, for the tag, "
                           "main and the release numbers alike")
    made.add_argument("--out", type=Path, required=True, help="The release directory to write (absolute, absent)")
    made.add_argument("--linux", type=Path, help="anj-cloud-linux-x86_64-<commit12>.tar.gz")
    made.add_argument("--windows", type=Path, help="Optional zip to compare to the tag run (required for --stand-in-repo)")
    made.add_argument("--macos", type=Path, help="anj-cloud-macos-arm64-<bundle version>-<commit12>.zip")
    made.add_argument("--android", type=Path, help="The Android package, built unsigned")
    made.add_argument("--windows-setup", type=Path, help="Optional setup to compare to the tag run (required for --stand-in-repo)")
    made.add_argument("--min-client-version-code", type=int)
    made.add_argument("--key-dir", type=Path, default=KEY_DIR)
    made.add_argument("--android-signing", type=Path, default=ANDROID_SIGNING, help="Gradle's key.properties of the keystore")
    seen = sub.add_parser("confirm", help="Compare the published release and what the gateway serves with a release directory")
    seen.add_argument("--dir", type=Path, required=True, help="The release directory `assemble` wrote")
    seen.add_argument("--ssh-host", default=SSH_HOST)
    seen.add_argument("--ssh-config", type=Path)
    seen.add_argument("--local-project", help="A dev or review stack on this host instead of production")
    seen.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            result = keygen(args.key_dir, args.public_out)
        elif args.command == "assemble":
            result = assemble(args.version, {"linux-x86_64": args.linux, "windows-x64": args.windows,
                                             "macos-arm64": args.macos, ANDROID_TARGET: args.android}, args.out,
                              public_repo=args.public_repo, windows_setup=args.windows_setup, key_dir=args.key_dir,
                              signing=args.android_signing, min_client_version_code=args.min_client_version_code,
                              stand_in=args.stand_in_repo)
        elif args.command == "confirm":
            if args.local_project:
                destination = LocalTarget(args.local_project, args.port)
            elif args.port:
                raise Refused("--port applies only to --local-project")
            else:
                destination = SshTarget(args.ssh_host, args.ssh_config)
            result = confirm(args.dir, destination)
            if result["state"] != "confirmed":
                print(json.dumps(result, indent=2))
                print("ERROR " + "; ".join(result["differences"]), file=sys.stderr)
                return 1
        else:
            if args.local_project:
                destination = LocalTarget(args.local_project, args.port)
            elif args.source_ref or args.port or args.signer_sha256:
                raise Refused("--source-ref, --port and --signer-sha256 apply only to --local-project "
                              "(production publishes origin/main with the pinned certificate)")
            else:
                destination = SshTarget(args.ssh_host, args.ssh_config)
            # Production publishes only with the key the deployment profile names (a missing or wrong
            # profile is a refusal, never a release under another key); a local stack uses test keys.
            expected = None if args.local_project else deployment_profile.load()["release"].get("key_id", "")
            result = publish(args.target, args.artifact, destination, key_dir=args.key_dir,
                             source_ref=args.source_ref or SOURCE_REF,
                             min_client_version_code=args.min_client_version_code, dry_run=args.dry_run,
                             signer_sha256=args.signer_sha256, expected_key_id=expected)
    except (Refused, OSError, ValueError) as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
