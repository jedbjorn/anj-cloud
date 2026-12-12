"""Publish the checked result of deploy/release.py assemble to an existing final tag."""
import base64
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlencode
import zipfile
import zlib

from deploy import client_version, release, release_fetch
from deploy.release import Refused
from services.access import release_manifest as manifest
from tool import export_gate, release_gate

PUBLIC_REPOSITORY = "jedbjorn/anj-cloud"
TEST_REPOSITORY = re.compile(r"jedbjorn/anj-cloud-release-qualification-[a-f0-9]{12}")
FINAL_VERSION = re.compile(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]{0,9}")
MAX_TEXT = 64 * 1024
RELEASE_NOTES = "release-notes"
NETWORK_FAILURE = (OSError, ValueError, HTTPException, subprocess.SubprocessError)


def snapshot(directory, staging):
    """Take a private byte-for-byte copy; scan and upload only that copy."""
    if directory.is_symlink() or not directory.is_dir():
        raise Refused("Give a regular release directory written by assemble.")
    staging.mkdir()
    entries = list(directory.iterdir())
    if len(entries) != 3 * len(manifest.TARGETS) + 3:
        raise Refused("The release directory must contain exactly the packages, manifests and checksums from assemble.")
    for entry in entries:
        if not manifest.ASSET.fullmatch(entry.name):
            raise Refused("An asset name is not allowed by the assemble format.")
        with os.fdopen(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= manifest.MAX_PACKAGE:
                raise Refused("Every release asset must be a nonempty regular file within the package size limit.")
            with (staging / entry.name).open("xb") as target:
                left = info.st_size
                while left and (chunk := source.read(min(left, 1 << 20))):
                    target.write(chunk)
                    left -= len(chunk)
                if left or source.read(1):
                    raise Refused("A release asset changed while it was copied.")


def read_text(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_TEXT + 1)
    if len(data) > MAX_TEXT:
        raise Refused("A release text file exceeds the size limit.")
    return data.decode("utf-8")


def read_manifests(staging, checker, settings, scratch):
    """Check all manifest text and signatures against the same key the gateway uses."""
    key = scratch / "key.der"
    key.write_bytes(release.SPKI_PREFIX + settings.public_key)
    message, signature = scratch / "message", scratch / "signature"
    manifests = {}
    for platform in sorted(manifest.TARGETS):
        name = manifest.public_name(platform)
        if not (staging / name).is_file():
            raise Refused(f"The release directory is missing {name}.")
        text = read_text(staging / name)
        checker.text(name, text)
        try:
            record = manifest.public_manifest_from(json.loads(text), platform)
        except (ValueError, RecursionError):
            raise Refused(f"{name} has an invalid manifest.") from None
        if record["key_id"] != settings.key_id or (
                platform == release.ANDROID_TARGET and record["signer_sha256"] != settings.android_signer_sha256):
            raise Refused(f"{name} names a different publisher than the deployment profile.")
        message.write_bytes(manifest.signed_message(record))
        signature.write_bytes(base64.b64decode(record["signature"], validate=True))
        result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key, "-keyform", "DER", "-rawin",
                                 "-in", message, "-sigfile", signature], capture_output=True, timeout=30)
        if result.returncode:
            raise Refused(f"{name} did not verify with the publisher key.")
        manifests[platform] = record
    versions = {(item["version"], item["version_code"]) for item in manifests.values()}
    if len(versions) != 1:
        raise Refused("The manifests must all name the same release.")
    version, code = versions.pop()
    if not FINAL_VERSION.fullmatch(version) or not version.endswith(f".{code}"):
        raise Refused("The manifest version must identify a final source tag and its release number.")
    return version, code, manifests


def tag_commit(repo, version, repository, env):
    def run(command, **kwargs):
        return subprocess.run(command, **{**kwargs, "env": env}, timeout=120)

    try:
        return release.public_tag(repo, version, release.public_remote(repository), runner=run)
    except Refused:
        raise Refused("The final release tag could not be verified on the destination's main branch.") from None


def notes_from_tag(repo, commit, version, env):
    path = f"{RELEASE_NOTES}/{version}.md"
    title = f"AnJ Cloud {version}"
    args = ["git", "-C", repo]
    shown = subprocess.run([*args, "ls-tree", commit, "--", path], env=env, capture_output=True, check=True, timeout=30)
    heading = f"# {title}\n"
    if not shown.stdout:
        return title, heading
    if not re.fullmatch(rb"100(?:644|755) blob [0-9a-f]{40}\t" + re.escape(path.encode()) + rb"\n", shown.stdout):
        raise Refused("The tagged release notes must be a regular file.")
    with subprocess.Popen([*args, "cat-file", "blob", f"{commit}:{path}"], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as reader:
        data = reader.stdout.read(MAX_TEXT + 1)
        if len(data) > MAX_TEXT:
            reader.kill()
            raise Refused("The tagged release notes exceed the size limit.")
        if reader.wait(timeout=30):
            raise Refused("The tagged release notes could not be read.")
    return title, heading + "\n" + data.decode("utf-8")


def verify_assets(staging, manifests, expected, level, checker):
    upload_names = {*expected.values(), release.WINDOWS_SETUP}
    manifest_names = {manifest.public_name(platform) for platform in manifests}
    if {entry.name for entry in staging.iterdir()} != (upload_names | manifest_names
            | {name + ".sha256" for name in upload_names} | {release.CHECKSUMS}):
        raise Refused("The release directory does not match the assembled asset set for this tag.")
    facts = {name: release.file_sha256(staging / name) for name in sorted(upload_names | manifest_names)}
    for platform, item in manifests.items():
        name = expected[platform]
        if (item["asset"] != name or item["requires_server"] != level
                or facts[name] != (item["size"], item["sha256"])):
            raise Refused(f"{manifest.public_name(platform)} disagrees with its tagged source or package.")
    for name in sorted(upload_names):
        sidecar = name + ".sha256"
        text = read_text(staging / sidecar)
        checker.text(sidecar, text)
        if text != f"{facts[name][1]}  {name}\n":
            raise Refused("An asset checksum did not match its package.")
    text = read_text(staging / release.CHECKSUMS)
    checker.text(release.CHECKSUMS, text)
    if text != "".join(f"{digest}  {name}\n" for name, (_, digest) in facts.items()):
        raise Refused("SHA256SUMS did not match the release directory.")
    return {entry.name: facts[entry.name] if entry.name in facts else release.file_sha256(entry)
            for entry in sorted(staging.iterdir())}


def gh_api(endpoint, method="GET", *, data=None, pages=False):
    args = ["gh", "api", "--hostname", "github.com", "--method", method, endpoint]
    if pages:
        args += ["--paginate", "--slurp"]
    if data is not None:
        args += ["--input", "-", "-H", "Content-Type: application/json"]
    try:
        result = subprocess.run(args, input=json.dumps(data).encode() if data is not None else None,
                                env=gh_env(), capture_output=True, check=True, timeout=60)
        return json.loads(result.stdout) if result.stdout else None
    except NETWORK_FAILURE:
        raise Refused("GitHub did not confirm a release operation.") from None


def gh_env():
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1")
    env.pop("GH_DEBUG", None)
    return env


def gh_runner(command, **kwargs):
    kwargs.setdefault("timeout", 60)
    return subprocess.run(command, env=gh_env(), **kwargs)


def verify_windows_run(repository, version, commit, windows_name, facts, download):
    download.mkdir()
    zip_file, setup = release.download_windows_release(repository, f"v{version}", commit, download, gh_runner)
    for wanted, official in ((windows_name, zip_file), (release.WINDOWS_SETUP, setup)):
        if facts[wanted] != release.file_sha256(official):
            raise Refused(f"{wanted} does not match the official Windows tag workflow artifact.")


def gh_upload(repository, draft_id, asset):
    # The upload host is fixed, never taken from an API response. Stream the already checked file
    # directly into the upload for this particular draft ID (other drafts can use the same tag).
    try:
        token = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True, check=True,
                               env=gh_env(), timeout=30).stdout.decode("ascii").strip()
        connection = HTTPSConnection("uploads.github.com", timeout=120)
        try:
            query = urlencode({"name": asset.name})
            with asset.open("rb") as stream:
                connection.request("POST", f"/repos/{repository}/releases/{draft_id}/assets?{query}", stream, headers={
                    "Authorization": f"Bearer {token}", "User-Agent": "anj-cloud-release-publisher",
                    "Content-Length": str(os.fstat(stream.fileno()).st_size), "Content-Type": "application/octet-stream",
                    "Accept": "application/vnd.github+json",
                })
                response = connection.getresponse()
                if response.status != 201:
                    raise Refused("GitHub did not accept a draft asset.")
                return json.loads(response.read(1 << 20))
        finally:
            connection.close()
    except NETWORK_FAILURE:
        raise Refused("GitHub did not confirm a draft asset upload.") from None


def matching_assets(assets, facts):
    return (len(assets) == len(facts) and
            {asset["name"]: (asset["size"], asset["digest"]) for asset in assets if asset["state"] == "uploaded"}
            == {name: (size, f"sha256:{digest}") for name, (size, digest) in facts.items()})


def releases(repository, api):
    return [release for page in api(f"repos/{repository}/releases?per_page=100", pages=True) for release in page]


def cleanup_draft(repository, api, draft_name, tag, body, title, facts, *, publishing):
    base = f"repos/{repository}/releases"
    for attempt in range(3):
        try:
            for record in releases(repository, api):
                if record["tag_name"] != tag:
                    continue
                if record["draft"] is True and record["name"] == draft_name:
                    api(f"{base}/{int(record['id'])}", "DELETE")
                    return False
                if (publishing and record["draft"] is False and record["name"] == title and record["body"] == body
                        and record["prerelease"] is False and matching_assets(record["assets"], facts)):
                    # The publish request may have succeeded even though the response was lost.
                    return True
            if attempt == 2:
                return False
        except (Refused, KeyError, TypeError, ValueError):
            pass
        time.sleep(0.5)
    raise Refused("Could not verify or remove the draft after a GitHub failure. Inspect Releases before retrying.")


def upload_release(repository, staging, facts, version, code, commit, title, notes, verify_tag, *, api=gh_api,
                   upload=gh_upload):
    tag = f"v{version}"
    base = f"repos/{repository}/releases"
    try:
        client_version.check_github_version(repository, code, gh_runner)
    except ValueError as error:
        raise Refused(str(error)) from None
    # The draft-only suffix lets cleanup identify a create request whose response was lost. GitHub only
    # receives fixed title/notes derived from the tagged tree and the generated suffix.
    draft_name = f"{title} draft {secrets.token_hex(12)}"
    publishing = False
    try:
        draft = api(base, "POST", data={"tag_name": tag, "target_commitish": commit, "name": draft_name, "body": notes,
                                       "draft": True, "prerelease": False, "generate_release_notes": False})
        draft_id = draft["id"]
        if (type(draft_id) is not int or draft_id < 1 or draft["tag_name"] != tag
                or draft["draft"] is not True or draft["name"] != draft_name):
            raise Refused("GitHub did not confirm the requested draft.")
        for name in facts:
            uploaded = upload(repository, draft_id, staging / name)
            if not matching_assets([uploaded], {name: facts[name]}):
                raise Refused("GitHub reported a different name, size or digest for an uploaded asset.")
        endpoint = f"{base}/{draft_id}"
        draft = api(endpoint)
        if (draft["draft"] is not True or draft["tag_name"] != tag or draft["name"] != draft_name
                or draft["body"] != notes or not matching_assets(draft["assets"], facts)):
            raise Refused("The draft no longer matches the complete checked release.")
        if verify_tag() != commit:
            raise Refused("The release tag moved during upload.")
        publishing = True
        published = api(endpoint, "PATCH", data={"draft": False, "name": title, "make_latest": "true"})
        if (published["id"] != draft_id or published["draft"] is not False or published["tag_name"] != tag
                or published["name"] != title or published["body"] != notes or published["prerelease"] is not False
                or not matching_assets(published["assets"], facts)):
            raise Refused("GitHub did not confirm publication of the complete release.")
    except BaseException as error:
        if not cleanup_draft(repository, api, draft_name, tag, notes, title, facts, publishing=publishing):
            if isinstance(error, (Refused, KeyboardInterrupt)):
                raise
            raise Refused("GitHub did not confirm the draft or its publication.") from None


def publish(directory, profile, git_env, *, fixture=None, system=export_gate.system_lookup,
            public=export_gate.public_lookup):
    """The test seams accept a private fixture and DNS callables through Python only."""
    repository = fixture or PUBLIC_REPOSITORY
    if fixture is not None and not TEST_REPOSITORY.fullmatch(fixture):
        raise Refused("The release test destination must be a named private fixture.")
    if profile["repo"]["github"] != repository:
        raise Refused("The deployment profile does not name the intended release destination.")
    if profile["placeholder"] or export_gate.test_override(strict=True) is not None:
        raise Refused("Release publication requires the real deployment profile and DNS checks.")
    policy = export_gate.Policy.from_profile(profile, system, public)
    if not policy.real:
        raise Refused("Release publication requires a real gateway host under a domain.")
    try:
        settings = release_fetch.settings_from(release_fetch.profile_values(profile))
        if not settings.android_signer_sha256:
            raise ValueError()
    except (ValueError, release_fetch.NotConfigured):
        raise Refused("The release requires a valid publisher key and Android signer in the deployment profile.") from None

    with tempfile.TemporaryDirectory(prefix="anj-publish-release-") as temporary:
        root = Path(temporary)
        staging = root / "assets"
        snapshot(directory, staging)
        checker = release_gate.ReleaseGate(policy, profile, root / "secret-scan")
        for entry in staging.iterdir():
            checker.name(entry.name)
        version, code, manifests = read_manifests(staging, checker, settings, root)
        metadata = gh_api(f"repos/{repository}")
        if metadata["full_name"] != repository or metadata["private"] is not (fixture is not None):
            raise Refused("GitHub did not confirm the expected release destination and visibility.")
        if fixture is not None:
            git_env = dict(git_env, GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_1="credential.helper",
                           GIT_CONFIG_VALUE_1="!gh auth git-credential")
        repo = root / "tag"
        subprocess.run(["git", "init", "--quiet", repo], env=git_env, capture_output=True, check=True, timeout=30)

        def verify_tag():
            return tag_commit(repo, version, repository, git_env)

        commit = verify_tag()
        if client_version.release_version(repo, commit) != (code, version):
            raise Refused("The release version disagrees with the tagged source.")
        title, notes = notes_from_tag(repo, commit, version, git_env)
        checker.text(f"{RELEASE_NOTES}/{version}.md", notes, publisher=False)
        expected = release.public_asset_names(version, code, commit, manifests["macos-arm64"]["asset"])
        facts = verify_assets(staging, manifests, expected, release.server_level(repo, commit), checker)
        verify_windows_run(repository, version, commit, expected["windows-x64"], facts, root / "windows-artifacts")
        for platform, name in expected.items():
            format = ("tar" if platform == "linux-x86_64" else "apk" if platform == release.ANDROID_TARGET else "zip")
            try:
                with (staging / name).open("rb") as stream:
                    checker.data(name, stream, required=format)
            except (OSError, ValueError, RuntimeError, EOFError, struct.error, zipfile.BadZipFile,
                    tarfile.TarError, zlib.error, NotImplementedError):
                raise Refused(f"The {platform} archive could not be completely checked.") from None
        findings = list(checker.findings())
        if findings:
            for finding in findings:
                print(f"    {finding}", file=sys.stderr)
            raise Refused(f"The release check refused {len(findings)} finding(s).")
        upload_release(repository, staging, facts, version, code, commit, title, notes, verify_tag)
    print(f"Published release v{version} with {len(facts)} assets.")
