"""Test packages and a stand-in public repository for the release tool (spec #63).

Four small packages shaped like the real ones (the Linux archive, the Windows and macOS zips with
their receipts and built-in release key, an Android package), all built from one commit, and a
local git repository with a bare `origin` standing in for the public one. Nothing here is a real
client and nothing contacts GitHub.

    python3 tests/release_fixture.py DIR --public-key FILE [--code N] [--level N] [--real-android]

writes DIR/public (the clone), DIR/public.git (its origin, with the tag pushed) and DIR/packages,
and prints what it made. --real-android builds the unsigned Android package with the SDK's aapt2
(a real, installable-format package with no code), for a run with the real apksigner.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import release  # noqa: E402

DATE = "2026.12.07"
SETUP = b"MZ stand-in for the Windows setup program\n"


def git(repo, *argv):
    return subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, text=True).stdout.strip()


def public_repository(root, *, first_code=187, level=1, commits=3):
    """A bare origin and a full clone of it with `commits` commits on main, each with its release
    number and the server level. Returns (clone, origin, [commit…], [code…]); no tag yet."""
    root = Path(root)
    origin, clone = root / "public.git", root / "public"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True, capture_output=True)
    git(clone, "remote", "add", "origin", str(origin))
    (clone / "apps/client").mkdir(parents=True)
    (clone / "services/access").mkdir(parents=True)
    heads, codes = [], []
    for index in range(commits):
        (clone / "apps/client/release-version.json").write_text(json.dumps({"version_code": first_code + index}))
        (clone / release.SERVER_LEVEL_PATH).write_text(f'"""The server level."""\n\nSERVER_LEVEL = {level}\n')
        git(clone, "add", ".")
        git(clone, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", f"release {index}")
        heads.append(git(clone, "rev-parse", "HEAD"))
        codes.append(first_code + index)
    git(clone, "push", "-q", "origin", "main")
    return clone, origin, heads, codes


def push_tag(clone, version, commit):
    git(clone, "tag", "v" + version, commit)
    git(clone, "push", "-q", "origin", "refs/tags/v" + version)


def linux_package(directory, commit, code, version, key_text):
    top = f"anj-cloud-linux-x86_64-{commit[:12]}"
    receipt = {"source_head": commit, "platform": "Linux x86_64", "profile_lifetime_protocol": 1,
               "version_code": code, "version": version, "files_sha256": {}}
    path = Path(directory) / f"{top}.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for relative, data in (("bundle-receipt.json", json.dumps(receipt).encode()),
                               (release.KEY_PAYLOAD, key_text.encode()), ("anj_cloud", b"client")):
            info = tarfile.TarInfo(f"{top}/{relative}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def macos_package(directory, commit, code, version, key_text):
    receipt = {"platform": "macOS arm64", "target": "macos-arm64", "version": version, "version_code": code,
               "source_head": commit}
    path = Path(directory) / f"anj-cloud-macos-arm64-0.1.0+{code}-{commit[:12]}.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(release.MACOS_RECEIPT, json.dumps(receipt))
        archive.writestr(release.MACOS_KEY, key_text)
        archive.writestr("AnJ Cloud.app/Contents/MacOS/AnJ Cloud", b"client")
    return path


def windows_package(directory, commit, code, version, key_text):
    files = {name: f"{name} payload".encode() * 20 for name in release.WINDOWS_REQUIRED}
    files[release.KEY_PAYLOAD] = key_text.encode()
    receipt = {"platform": "Windows x86_64", "source_head": commit, "version": version, "version_code": code,
               "files_sha256": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
    top = f"anj-cloud-windows-x86_64-{commit[:12]}"
    path = Path(directory) / f"anj-cloud-{commit[:12]}-windows-x86_64.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(f"{top}/{name}", data)
        archive.writestr(f"{top}/bundle-receipt.json", json.dumps(receipt))
    return path


def android_package(directory, commit, code, version):
    """A real unsigned Android package with the release app's identity and no code, linked by the
    SDK's aapt2 against the newest installed platform."""
    aapt2, _apksigner, env = release.android_tools()
    sdk = Path(os.environ.get("ANDROID_HOME") or release.ANDROID_TOOLCHAIN / "sdk")
    platforms = sorted((sdk / "platforms").glob("android-*/android.jar"),
                       key=lambda path: int(path.parent.name.split("-")[1]) if path.parent.name.split("-")[1].isdigit() else 0)
    if not platforms:
        raise SystemExit(f"No Android platform under {sdk}")
    work = Path(directory) / "android-work"
    work.mkdir()
    (work / "AndroidManifest.xml").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="{release.ANDROID_PACKAGE}">\n'
        '  <uses-sdk android:minSdkVersion="31" android:targetSdkVersion="36"/>\n'
        '  <application android:label="AnJ Cloud test package" android:hasCode="false">\n'
        f'    <meta-data android:name="cloud.anj.source_head" android:value="{commit}"/>\n'
        '  </application>\n</manifest>\n')
    path = Path(directory) / f"anj-cloud-{version}-unsigned.apk"
    subprocess.run([str(aapt2), "link", "-o", str(path), "--manifest", str(work / "AndroidManifest.xml"), "-I",
                    str(platforms[-1]), "--version-code", str(code), "--version-name", version], check=True, env=env,
                   capture_output=True)
    return path


def packages(directory, commit, code, version, key_text, *, real_android=False):
    """{target: path} of the four packages and the Windows setup, in `directory`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if real_android:
        android = android_package(directory, commit, code, version)
    else:
        android = directory / f"anj-cloud-{version}-unsigned.apk"
        android.write_bytes(b"PK\x03\x04 unsigned test package " + commit.encode())
    windows = windows_package(directory, commit, code, version, key_text)
    setup = directory / release.WINDOWS_SETUP
    setup.write_bytes(SETUP + windows.read_bytes())
    return {"linux-x86_64": linux_package(directory, commit, code, version, key_text),
            "windows-x64": windows,
            "macos-arm64": macos_package(directory, commit, code, version, key_text),
            "android-arm64": android}, setup


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--public-key", type=Path, required=True, help="the release public key file the packages trust")
    parser.add_argument("--code", type=int, default=187, help="release number of the first commit; the tag is on the second")
    parser.add_argument("--level", type=int, default=1)
    parser.add_argument("--real-android", action="store_true")
    parser.add_argument("--no-tag", action="store_true", help="leave the tag out of the public repository")
    args = parser.parse_args(argv)
    args.directory.mkdir(parents=True)
    clone, origin, heads, codes = public_repository(args.directory, first_code=args.code, level=args.level)
    commit, code = heads[1], codes[1]
    version = f"{DATE}.{code}"
    if not args.no_tag:
        push_tag(clone, version, commit)
    made, setup = packages(args.directory / "packages", commit, code, version, args.public_key.read_text(),
                           real_android=args.real_android)
    print(json.dumps({"public_repo": str(clone), "origin": str(origin), "commit": commit, "other_commit": heads[2],
                      "version": version, "version_code": code, "windows_setup": str(setup),
                      "packages": {target: str(path) for target, path in made.items()}}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
