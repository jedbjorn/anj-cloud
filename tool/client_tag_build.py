#!/usr/bin/env python3
"""Validate the public release tag and verify the client build outputs."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import zipfile

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "apps/client/tool")]

import apply_profile  # noqa: E402
from deploy import client_version, release  # noqa: E402

PUBLIC_REPOSITORY = "jedbjorn/anj-cloud"
LINUX = "linux-x86_64"
MACOS = "macos-arm64"
ANDROID = "android-arm64"
WINDOWS = "windows-x64"
TARGETS = (LINUX, MACOS, ANDROID, WINDOWS)
TAG_REF = re.compile(r"refs/tags/v[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]*(?:-rc\.[1-9][0-9]*)?")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def tag_identity(repo, event, env):
    """The workflow and checkout must agree with the new tag event from the public twin."""
    ref = env.get("GITHUB_REF", "")
    repository = event.get("repository", {})
    if (env.get("GITHUB_EVENT_NAME") != "push" or env.get("GITHUB_REPOSITORY") != PUBLIC_REPOSITORY
            or repository.get("full_name") != PUBLIC_REPOSITORY or repository.get("private") is not False
            or event.get("created") is not True or event.get("deleted") is not False
            or event.get("ref") != ref or not TAG_REF.fullmatch(ref)):
        raise release.Refused("The build requires a new release tag push in the public repository")
    try:
        tag_object = git(repo, "rev-parse", "--verify", ref)
        commit = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if (event.get("after") not in (tag_object, commit)
                or env.get("GITHUB_SHA") not in (tag_object, commit)
                or git(repo, "rev-parse", "--verify", "HEAD") != commit):
            raise release.Refused("The checked-out commit and tag must match the pushed release tag")
        git(repo, "merge-base", "--is-ancestor", commit, "refs/remotes/origin/main")
    except subprocess.CalledProcessError:
        raise release.Refused("The release tag must resolve to a commit on public main") from None
    code, version = client_version.release_version(repo, commit)
    if not re.fullmatch(rf"refs/tags/v{re.escape(version)}(?:-rc\.[1-9][0-9]*)?", ref):
        raise release.Refused("The tag does not match the release version of its commit")
    run_id, run_attempt = (env.get(name, "") for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    if not all(re.fullmatch(r"[1-9][0-9]*", value) for value in (run_id, run_attempt)):
        raise release.Refused("The build requires a GitHub Actions run ID and attempt")
    return {"repository": PUBLIC_REPOSITORY, "ref": ref, "source_head": commit,
            "version": version, "version_code": code, "run_id": run_id, "run_attempt": run_attempt}


def windows_dispatch_identity(repo, event, env):
    repository = env.get("GITHUB_REPOSITORY")
    if (env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or not repository
            or event.get("repository", {}).get("full_name") != repository):
        raise release.Refused("An unsigned Windows build requires a manual run in the current repository")
    checkout = env.get("GITHUB_SHA", "")
    commit = git(repo, "rev-parse", "HEAD")
    if not re.fullmatch(r"[a-f0-9]{40}", checkout) or git(repo, "rev-parse", f"{checkout}^{{commit}}") != commit:
        raise release.Refused("The checkout does not match the ref selected for the manual run")
    code, version = client_version.release_version(repo, commit)
    return {"source_head": commit, "version_code": code, "version": version}


def check_identity(found, expected):
    for field in ("source_head", "version", "version_code"):
        if found[field] != expected[field]:
            raise release.Refused(f"The package's {field} does not match the pushed release tag")


def check_unsigned_arm64(apk):
    """Check the packaged ELF files and refuse both JAR and APK signing blocks."""
    with zipfile.ZipFile(apk) as archive, apk.open("rb") as stream:
        stream.seek(archive.start_dir - 16)
        if stream.read(16) == b"APK Sig Block 42":
            raise release.Refused("The Android APK carries an APK signing block")
        libraries = set()
        for entry in archive.infolist():
            path = PurePosixPath(entry.filename)
            if re.fullmatch(r"META-INF/(?:[^/]+\.(?:SF|RSA|DSA|EC)|SIG-[^/]+)", entry.filename, re.I):
                raise release.Refused("The Android APK carries a JAR signature")
            if path.parts[:1] == ("lib",) and path.suffix == ".so":
                if len(path.parts) != 3 or path.parts[1] != "arm64-v8a":
                    raise release.Refused("The Android APK must contain only arm64-v8a native libraries")
                with archive.open(entry) as library:
                    header = library.read(20)
                if not header.startswith(b"\x7fELF\x02\x01") or header[18:20] != b"\xb7\x00":
                    raise release.Refused("An APK library is not an arm64 ELF")
                libraries.add(path.name)
        if not {"libapp.so", "libflutter.so", "libanj_rootfs.so"} <= libraries:
            raise release.Refused("The Android APK is missing required native libraries")


def verify(target, staging, expected, public_key=None):
    commit, code, version = (expected[field] for field in ("source_head", "version_code", "version"))
    receipt = {"target": target, **expected}
    if target == WINDOWS:
        artifact = staging / f"anj-cloud-{commit[:12]}-windows-x86_64.zip"
        facts, built_in, _, digest = release.windows_artifact_facts(artifact)
        if built_in != public_key:
            raise release.Refused("The Windows ZIP does not carry the verification key for this build")
        check_identity(facts, expected)
        checksum = artifact.with_name(artifact.name + ".sha256")
        if checksum.read_text() != f"{digest}  {artifact.name}\n":
            raise release.Refused("The Windows ZIP checksum does not match the archive")
        return {"artifact": artifact, "checksum": checksum}
    if target == ANDROID:
        built = REPO / "apps/client/build/app/outputs/flutter-apk/app-release.apk"
        artifact = staging / f"anj-cloud-{version}.apk"
        staging.mkdir()
        shutil.copyfile(built, artifact)
        check_unsigned_arm64(artifact)
        facts = release.android_facts(artifact, signed=False)
        release.check_android_identity(facts)
        size, checksum = facts["size"], facts["sha256"]
        receipt.update(package=facts["package"], signature="unsigned")
    else:
        if target == LINUX:
            artifact = staging / f"anj-cloud-linux-x86_64-{commit[:12]}.tar.gz"
            facts, built_in, size, checksum = release.artifact_facts(artifact)
        else:
            archives = list(staging.glob("*.zip"))
            if len(archives) != 1 or not re.fullmatch(rf"anj-cloud-macos-arm64-[0-9A-Za-z._]+\+{code}-{commit[:12]}\.zip", archives[0].name):
                raise release.Refused("The macOS build must produce exactly one archive named for this release")
            artifact = archives[0]
            facts, built_in, size, checksum = release.macos_artifact_facts(artifact)
            receipt["signature"] = "adhoc"
        if built_in != public_key or built_in is None:
            raise release.Refused("The desktop package carries a different or missing verification key")
        receipt["key_id"] = release.key_id(built_in)
    check_identity(facts, expected)
    checksum_file = artifact.with_name(artifact.name + ".sha256")
    checksum_line = f"{checksum}  {artifact.name}\n"
    if target == ANDROID:
        checksum_file.write_text(checksum_line)
    elif checksum_file.read_text() != checksum_line:
        raise release.Refused("The desktop package checksum does not match the archive")
    receipt_file = staging / "build-receipt.json"
    receipt_file.write_text(json.dumps({**receipt, "artifact": artifact.name, "sha256": checksum, "size": size}, indent=2) + "\n")
    return {"artifact": artifact, "checksum": checksum_file, "receipt": receipt_file}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGETS)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    checked = commands.add_parser("verify")
    checked.add_argument("staging", type=Path)
    args = parser.parse_args()
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        dispatch = args.target == WINDOWS and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        identity = (windows_dispatch_identity(REPO, event, os.environ) if dispatch
                    else tag_identity(REPO, event, os.environ))
        profile = None
        if args.target != ANDROID:
            profile = ({"placeholder": True, "release": {}} if dispatch
                       else apply_profile.public_build_profile(os.environ.get("ANJ_RELEASE_PUBLIC_KEY", "")))
        if args.command == "prepare":
            if git(REPO, "status", "--porcelain"):
                raise release.Refused("The release checkout must be clean")
            if args.target in (MACOS, WINDOWS):
                apply_profile.apply(REPO, profile)
            outputs = {field: identity[field] for field in ("source_head", "version", "version_code")}
        else:
            key = release.parse_public(profile["release"]["public_key"]) if profile and not dispatch else None
            outputs = verify(args.target, args.staging, identity, key)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            for field, value in outputs.items():
                print(f"{field}={value}", file=stream)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.CalledProcessError, release.Refused) as error:
        sys.exit(f"Tag build refused: {error}")


if __name__ == "__main__":
    main()
