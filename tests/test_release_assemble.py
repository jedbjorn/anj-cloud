"""deploy/release.py assemble and confirm (spec #63, Release Tool; acceptance row 5).

Real git (a local repository standing in for the public one, with a bare origin), real openssl
with a throwaway release key, four test packages (tests/release_fixture.py). aapt2, apksigner and
gh are recorded fakes with their real output shapes; nothing contacts GitHub: git is told to read
the configured repository's address from a local bare repository, and allowed no other transport.
"""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from deploy import release, release_fetch
import release_fixture
from release_standin import Standin
from services.access.release_manifest import SIGNED, TARGETS, manifest_from, public_manifest_from, public_name, served_manifest
from test_release_android import badging, certs, xmltree

CERTIFICATE = "c4" * 32
OTHER_CERTIFICATE = "d5" * 32
REPOSITORY = "owner/anj-cloud"
GITHUB_URL = f"https://github.com/{REPOSITORY}.git"
STORE_PASSWORD = "store-password-for-tests"


def git(repo, *argv):
    return subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, text=True).stdout.strip()


class Destination:
    """A server for `confirm`: its release-fetch really fetches from the stand-in."""
    production = False

    def __init__(self, fetch=None):
        self.current, self.fetch, self.fetched = {}, fetch, 0

    def releases(self):
        return {target: {"current": self.current.get(target), "kept": [], "fetch": None} for target in TARGETS}

    def release_fetch(self):
        self.fetched += 1
        return self.fetch().run() if self.fetch else {"state": "not configured"}

    def publish(self, target, package, manifest):
        self.current[target] = manifest


class AssembleCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="anj-release-assemble-")
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.clone, self.origin, self.commits, self.codes = release_fixture.public_repository(self.root, level=3)
        self.commit, self.code = self.commits[1], self.codes[1]
        self.version = f"{release_fixture.DATE}.{self.code}"
        release_fixture.push_tag(self.clone, self.version, self.commit)
        self.keys = self.root / "keys"
        self.public = self.root / "household-release-key.pub"
        self.generated = release.keygen(self.keys, self.public)
        self.packages, self.setup_program = release_fixture.packages(
            self.root / "packages", self.commit, self.code, self.version, self.public.read_text())
        store = self.root / "signing" / "test-release.p12"
        store.parent.mkdir(mode=0o700)
        store.write_bytes(b"stand-in keystore")
        self.signing = store.parent / "key.properties"
        self.signing.write_text(f"storeFile={store}\nstorePassword={STORE_PASSWORD}\nkeyAlias=test-release\n"
                                f"keyPassword={STORE_PASSWORD}\n")
        self.signing.chmod(0o600)
        self.profile = {"placeholder": False, "repo": {"github": REPOSITORY},
                        "release": {"key_id": self.generated["key_id"], "public_key": self.generated["public_key"],
                                    "android_signer_sha256": CERTIFICATE}}
        self.apk = {"package": release.ANDROID_PACKAGE, "commit": self.commit, "code": self.code, "version": self.version}
        self.signer, self.listing, self.calls = CERTIFICATE, [[]], []
        self.windows_run = {"id": 123, "head_sha": self.commit, "head_branch": "v" + self.version, "event": "push",
                            "head_repository": {"full_name": REPOSITORY}, "status": "completed", "conclusion": "success"}
        self.tag_setup = self.setup_program
        # The repository the profile names, as git reaches it in these tests.
        self.configured = self.origin
        # The checkout whose signing code must be committed: any clean full clone.
        for item in (patch.object(release, "REPO", self.clone),
                     patch.object(release, "android_tools", lambda: ("aapt2", "apksigner", {}))):
            item.start()
            self.addCleanup(item.stop)
        self.out = self.root / "release"

    def runner(self, argv, **kwargs):
        """aapt2, apksigner and gh as recorded fakes; git and openssl for real."""
        self.calls.append([str(part) for part in argv])
        tool = argv[0]
        if tool == "aapt2":
            output = badging(self.apk["package"], self.apk["code"], self.apk["version"]) if argv[2] == "badging" \
                else xmltree(self.apk["commit"])
            return subprocess.CompletedProcess(argv, 0, output.encode(), b"")
        if tool == "apksigner" and argv[1] == "sign":
            env = kwargs["env"]
            self.sign_env = {name: value for name, value in env.items() if name.startswith("ANJ_ANDROID_")}
            Path(argv[argv.index("--out") + 1]).write_bytes(Path(argv[-1]).read_bytes() + b"\nsigned by " + self.signer.encode())
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if tool == "apksigner":
            signer = Path(argv[-1]).read_bytes().rpartition(b"\nsigned by ")
            if not signer[1]:
                return subprocess.CompletedProcess(argv, 1, b"", b"DOES NOT VERIFY")
            return subprocess.CompletedProcess(argv, 0, certs(signer[2].decode()).encode(), b"")
        if tool == "innoextract":
            data = Path(argv[-1]).read_bytes()
            if not data.startswith(release_fixture.SETUP):
                return subprocess.CompletedProcess(argv, 1, b"", b"invalid setup")
            extract = Path(argv[argv.index("--output-dir") + 1])
            extract.mkdir()
            (extract / "release.zip").write_bytes(data[len(release_fixture.SETUP):])
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if tool == "gh" and argv[1:3] == ["run", "download"]:
            directory = Path(argv[argv.index("--dir") + 1])
            for file in (self.packages["windows-x64"], self.tag_setup):
                name = (f"anj-cloud-{self.commit[:12]}-windows-x86_64.zip"
                        if file != self.tag_setup else release.WINDOWS_SETUP)
                (directory / name).write_bytes(file.read_bytes())
                (directory / f"{name}.sha256").write_text(f"{release.file_sha256(file)[1]}  {name}\n")
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if tool == "gh" and "/actions/workflows/" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"workflow_runs": [self.windows_run]}), "")
        if tool == "gh":
            if self.listing is None:
                return subprocess.CompletedProcess(argv, 1, "", "could not connect")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.listing), "")
        if tool == "git":
            kwargs["env"] = {**(kwargs.get("env") or os.environ), "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "1",
                             "GIT_CONFIG_KEY_0": f"url.{self.configured}.insteadOf", "GIT_CONFIG_VALUE_0": GITHUB_URL}
        return subprocess.run(argv, **kwargs)

    def assemble(self, **changes):
        options = dict(public_repo=self.clone, windows_setup=self.setup_program, key_dir=self.keys, signing=self.signing,
                       profile=self.profile, runner=self.runner)
        packages = changes.pop("packages", self.packages)
        version = changes.pop("version", self.version)
        options.update(changes)
        return release.assemble(version, packages, self.out, **options)

    def assert_refused(self, reason, **changes):
        """A refusal that writes nothing: no release directory, nothing left beside it."""
        before = sorted(entry.name for entry in self.root.iterdir())
        with self.assertRaisesRegex(release.Refused, reason):
            self.assemble(**changes)
        self.assertFalse(self.out.exists())
        self.assertEqual(before, sorted(entry.name for entry in self.root.iterdir()))


class AssembleTests(AssembleCase):
    def test_the_complete_run_writes_the_full_directory(self):
        result = self.assemble()
        short = self.commit[:12]
        names = {"linux-x86_64": f"anj-cloud-linux-x86_64-{short}.tar.gz",
                 "windows-x64": f"anj-cloud-{short}-windows-x86_64.zip",
                 "macos-arm64": f"anj-cloud-macos-arm64-0.1.0+{self.code}-{short}.zip",
                 "android-arm64": f"anj-cloud-{self.version}.apk"}
        expected = sorted([*names.values(), *(name + ".sha256" for name in names.values()),
                           *(public_name(target) for target in TARGETS), "AnJ-Cloud-Setup.exe",
                           "AnJ-Cloud-Setup.exe.sha256", "SHA256SUMS"])
        self.assertEqual(expected, sorted(entry.name for entry in self.out.iterdir()))
        self.assertEqual(expected, result["assets"])
        self.assertEqual(("v" + self.version, self.commit, self.code, 3),
                         (result["tag"], result["commit"], result["version_code"], result["requires_server"]))
        settings = release_fetch.settings_from({"repository": REPOSITORY, "public_key": self.generated["public_key"],
                                                "key_id": self.generated["key_id"], "android_signer_sha256": CERTIFICATE})
        for target, name in names.items():
            data = (self.out / name).read_bytes()
            body = (self.out / public_name(target)).read_bytes()
            # What a server does with it: the fetch's own checks, signature included, on all four.
            manifest = release_fetch.checked_manifest(body, target, settings)
            self.assertEqual(manifest, public_manifest_from(json.loads(body), target))
            self.assertEqual((name, 3, self.version, self.code, len(data), hashlib.sha256(data).hexdigest()),
                             (manifest["asset"], manifest["requires_server"], manifest["version"], manifest["version_code"],
                              manifest["size"], manifest["sha256"]))
            self.assertEqual(f"{manifest['sha256']}  {name}\n", (self.out / (name + ".sha256")).read_text())
            self.assertEqual(served_manifest(manifest, target), manifest_from(served_manifest(manifest, target), target))
            if target in SIGNED:
                self.assertEqual(Path(self.packages[target]).read_bytes(), data)
            else:
                self.assertEqual(CERTIFICATE, manifest["signer_sha256"])
        sums = dict(reversed(line.split("  ")) for line in (self.out / "SHA256SUMS").read_text().splitlines())
        self.assertEqual(sorted([*names.values(), *(public_name(target) for target in TARGETS), "AnJ-Cloud-Setup.exe"]),
                         sorted(sums))
        for name, digest in sums.items():
            self.assertEqual(hashlib.sha256((self.out / name).read_bytes()).hexdigest(), digest)
        self.assertEqual(self.setup_program.read_bytes(), (self.out / "AnJ-Cloud-Setup.exe").read_bytes())

    def test_the_android_package_is_signed_here_and_carries_the_profiles_certificate(self):
        self.assemble()
        signed = self.out / f"anj-cloud-{self.version}.apk"
        self.assertEqual(Path(self.packages["android-arm64"]).read_bytes() + b"\nsigned by " + CERTIFICATE.encode(),
                         signed.read_bytes())
        sign, = [argv for argv in self.calls if argv[:2] == ["apksigner", "sign"]]
        self.assertEqual(["--ks-pass", "env:ANJ_ANDROID_STORE_PASSWORD", "--key-pass", "env:ANJ_ANDROID_KEY_PASSWORD"],
                         sign[sign.index("--ks-pass"):sign.index("--ks-pass") + 4])
        self.assertEqual({"ANJ_ANDROID_STORE_PASSWORD": STORE_PASSWORD, "ANJ_ANDROID_KEY_PASSWORD": STORE_PASSWORD}, self.sign_env)
        self.assertNotIn(STORE_PASSWORD, " ".join(part for argv in self.calls for part in argv))
        manifest = json.loads((self.out / public_name("android-arm64")).read_text())
        self.assertEqual({"target", "version", "version_code", "size", "sha256", "signer_sha256", "key_id", "signature",
                          "asset", "requires_server"}, set(manifest))

    def test_nothing_private_is_written_and_nothing_is_sent(self):
        self.assemble()
        private = (self.keys / release.KEY_NAME).read_bytes()
        secret = base64.b64decode(b"".join(private.splitlines()[1:-1]))[-32:]
        for entry in self.out.iterdir():
            data = entry.read_bytes()
            self.assertNotIn(secret, data)
            self.assertNotIn(STORE_PASSWORD.encode(), data)
            self.assertEqual(0o644, entry.stat().st_mode & 0o777)
        # GitHub is read, never written: the three gh calls read run metadata, its artifact and release history.
        for argv in self.calls:
            if argv[0] == "git":
                self.assertIn(argv[3], ("rev-parse", "status", "ls-remote", "fetch", "merge-base", "show"), argv)
        lookup, download, releases = [argv for argv in self.calls if argv[0] == "gh"]
        self.assertEqual(["gh", "api", "--hostname", "github.com"], lookup[:4])
        self.assertEqual(f"repos/{REPOSITORY}/actions/workflows/windows-release.yml/runs?"
                         f"branch=v{self.version}&event=push&head_sha={self.commit}&per_page=100", lookup[4])
        self.assertEqual(["gh", "run", "download", "123", "--repo", f"github.com/{REPOSITORY}", "--name", "windows-release", "--dir"],
                         download[:-1])
        self.assertEqual(["gh", "api", "--paginate", "--slurp", f"repos/{REPOSITORY}/releases?per_page=100"], releases)
        # Both reads of the repository name the profile's, never the clone's origin.
        self.assertEqual([GITHUB_URL, GITHUB_URL], [argv[argv.index(GITHUB_URL)] for argv in self.calls
                                                    if argv[0] == "git" and argv[3] in ("ls-remote", "fetch")])
        self.assertFalse([argv for argv in self.calls if "origin" in argv])
        # The clone's own refs are as they were: the tag was read from the repository, nothing was created.
        self.assertEqual("v" + self.version, git(self.clone, "tag", "--list"))
        self.assertEqual(self.commits[1], git(self.origin, "rev-parse", "refs/tags/v" + self.version))

    def test_manual_run_and_failed_tag_run_are_refused(self):
        self.windows_run["event"] = "workflow_dispatch"
        self.assert_refused("Could not verify the Windows release workflow run", windows_setup=None)
        self.windows_run.update(event="push", conclusion="failure")
        self.assert_refused("Windows release workflow run for the tag has not succeeded", windows_setup=None)
        self.assertFalse(any(argv[:3] == ["gh", "run", "download"] for argv in self.calls))

    def test_setup_with_foreign_payload_is_refused_even_from_a_successful_tag_run(self):
        self.tag_setup = self.root / release.WINDOWS_SETUP
        self.tag_setup.write_bytes(release_fixture.SETUP + b"a different zip")
        self.assert_refused("setup carries a different zip", windows_setup=None)
        self.assert_refused("setup carries a different zip", windows_setup=self.tag_setup, stand_in=self.origin)
        self.assert_refused("differs from the Windows tag run artifact", windows_setup=self.setup_program)

    def test_a_missing_target_is_refused_and_writes_nothing(self):
        for target in sorted(TARGETS):
            with self.subTest(target=target):
                self.assert_refused(f"all four platforms or nothing; missing: {target}", stand_in=self.origin,
                                    packages={**self.packages, target: None})
        self.assert_refused("missing: android-arm64, linux-x86_64", packages={
            name: path for name, path in self.packages.items() if name in ("windows-x64", "macos-arm64")})
        self.assertEqual([], self.calls, "a missing target is refused before anything is read")

    def test_a_differing_commit_is_refused_and_writes_nothing(self):
        other = self.commits[2]
        made, _setup = release_fixture.packages(self.root / "other", other, self.code, self.version, self.public.read_text())
        for target in sorted(SIGNED):
            with self.subTest(target=target):
                self.assert_refused(f"The {target} package names source_head {other[:12]}, not the tagged release's "
                                    f"{self.commit[:12]}", stand_in=self.origin,
                                    packages={**self.packages, target: made[target]})
        self.apk["commit"] = other
        self.assert_refused(f"The android-arm64 package names source_head {other[:12]}")

    def test_an_absent_tag_is_refused_and_writes_nothing(self):
        self.assert_refused("Tag v2026.12.07.999 does not exist in the public repository", version="2026.12.07.999")
        # A tag that exists only in the clone was never published.
        local = f"{release_fixture.DATE}.{self.codes[0]}"
        git(self.clone, "tag", "v" + local, self.commits[0])
        self.assert_refused(f"Tag v{local} does not exist in the public repository", version=local)
        self.assertFalse([argv for argv in self.calls if argv[0] in ("aapt2", "apksigner", "gh", "openssl")])

    def other_repository(self, name, *refs):
        """A second bare repository holding main of the fixture, and the given refs."""
        path = self.root / name
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True, capture_output=True)
        git(self.clone, "push", "-q", str(path), "main", *refs)
        return path

    def test_the_tag_is_read_in_the_configured_repository_not_the_clones_origin(self):
        """A development clone, or any clone whose origin is not the public repository: its origin
        has the tag, the repository the profile names does not."""
        self.configured = self.other_repository("configured.git")
        self.assertEqual(self.commit, git(self.origin, "rev-parse", "refs/tags/v" + self.version))
        self.assertEqual(self.commit, git(self.clone, "rev-parse", "refs/tags/v" + self.version))
        self.assert_refused(f"Tag v{self.version} does not exist in the public repository")
        self.assertFalse([argv for argv in self.calls if argv[0] in ("aapt2", "apksigner", "gh", "openssl")])
        self.assertFalse([argv for argv in self.calls if "origin" in argv])
        # The other way round: the configured repository has the tag, the clone's origin does not
        # (and the clone has no such tag of its own). The clone only receives the objects.
        git(self.clone, "push", "-q", str(self.configured), "refs/tags/v" + self.version)
        git(self.clone, "push", "-q", "origin", ":refs/tags/v" + self.version)
        git(self.clone, "tag", "-d", "v" + self.version)
        result = self.assemble()
        self.assertEqual((self.commit, "the deployment profile's [repo] github"), (result["commit"], result["read_from"]))
        self.assertEqual("", git(self.clone, "tag", "--list"))

    def test_a_malformed_configured_repository_is_refused(self):
        for value in ("owner", "https://github.com/owner/anj-cloud", "owner/anj cloud"):
            self.assert_refused(r"\[repo\] github must be <owner>/<name>", profile={**self.profile, "repo": {"github": value}})
        self.assertEqual([], self.calls)

    def test_a_local_stand_in_answers_for_the_tag_and_the_numbers_alike(self):
        self.configured = self.other_repository("configured.git")       # never asked in this test
        result = self.assemble(stand_in=self.origin)
        self.assertEqual((self.commit, "a local stand-in repository"), (result["commit"], result["read_from"]))
        self.assertFalse([argv for argv in self.calls if argv[0] == "gh" or GITHUB_URL in argv or "origin" in argv])
        self.assertEqual({str(self.origin)}, {argv[-3] if argv[3] == "fetch" else argv[4 if "--tags" not in argv else -1]
                                              for argv in self.calls if argv[0] == "git" and argv[3] in ("ls-remote", "fetch")})

    def test_a_number_the_stand_in_already_has_is_refused(self):
        git(self.clone, "tag", f"v2026.12.01.{self.code}", self.commits[0])
        git(self.clone, "push", "-q", "origin", f"refs/tags/v2026.12.01.{self.code}")
        self.assert_refused(f"version_code {self.code} is not above the stand-in repository's highest release tag "
                            rf"\({self.code}\)", stand_in=self.origin)
        self.assertFalse([argv for argv in self.calls if argv[0] == "gh"])

    def test_an_override_that_would_split_the_two_checks_is_refused(self):
        """Anything but a local directory would have the tag read at the override and the numbers
        in the profile's repository: refused before anything is read, naming no repository."""
        for value in ("https://github.com/elsewhere/anj-cloud.git", "git@github.com:elsewhere/anj-cloud.git", "relative/dir",
                      self.root / "absent"):
            with self.subTest(value=str(value)):
                before = sorted(entry.name for entry in self.root.iterdir())
                with self.assertRaises(release.Refused) as refused:
                    self.assemble(stand_in=value)
                message = str(refused.exception)
                self.assertIn("The tag and the release numbers must come from one repository", message)
                self.assertIn("the tag would be read there and the numbers in the deployment profile's [repo] github", message)
                self.assertNotIn("elsewhere", message)
                self.assertNotIn(REPOSITORY, message)
                self.assertEqual(before, sorted(entry.name for entry in self.root.iterdir()))
        self.assertEqual([], self.calls)

    def test_a_tag_off_main_is_refused(self):
        git(self.clone, "checkout", "-q", "-b", "side", self.commits[0])
        (self.clone / "side").write_text("x")
        git(self.clone, "add", ".")
        git(self.clone, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "side")
        git(self.clone, "tag", "v2026.12.07.500")
        git(self.clone, "push", "-q", "origin", "refs/tags/v2026.12.07.500")
        git(self.clone, "checkout", "-q", "main")
        self.assert_refused("which is not on the public repository's main", version="2026.12.07.500")

    def test_a_differing_version_or_number_is_refused(self):
        made, _setup = release_fixture.packages(self.root / "v", self.commit, self.code, "2026.12.06." + str(self.code),
                                                self.public.read_text())
        self.assert_refused("The linux-x86_64 package names version 2026.12.06.188", packages={
            **self.packages, "linux-x86_64": made["linux-x86_64"]})
        made, _setup = release_fixture.packages(self.root / "c", self.commit, self.code + 1, self.version, self.public.read_text())
        self.assert_refused("The windows-x64 package names version_code 189, not the tagged release's 188",
                            stand_in=self.origin, packages={
            **self.packages, "windows-x64": made["windows-x64"]})
        self.apk["code"] = self.code + 5
        self.assert_refused("The android-arm64 package names version_code 193")

    def test_a_package_signed_by_another_certificate_is_refused(self):
        self.signer = OTHER_CERTIFICATE
        self.assert_refused("not the pinned release certificate")

    def test_a_desktop_package_that_trusts_another_key_is_refused(self):
        other = release.keygen(self.root / "other-keys", self.root / "other.pub")
        made, _setup = release_fixture.packages(self.root / "o", self.commit, self.code, self.version,
                                                (self.root / "other.pub").read_text())
        for target in sorted(SIGNED):
            with self.subTest(target=target):
                self.assert_refused(f"The {target} package's built-in release key is not the release key "
                                    rf"\(it trusts {other['key_id']}\)", stand_in=self.origin,
                                    windows_setup=_setup if target == "windows-x64" else self.setup_program,
                                    packages={**self.packages, target: made[target]})
        self.assert_refused("not the deployment profile's", profile={
            **self.profile, "release": {**self.profile["release"], "key_id": other["key_id"]}})

    def test_a_reused_or_unverifiable_number_is_refused(self):
        self.listing = [[{"tag_name": f"v2026.12.01.{self.code}", "assets": []}]]
        self.assert_refused(f"version_code {self.code} is not above GitHub's allocated release")
        self.listing = None
        self.assert_refused("Cannot verify GitHub release numbers; nothing was written")

    def test_other_refusals_write_nothing(self):
        self.assert_refused("needs the deployment profile", profile={**self.profile, "placeholder": True})
        self.assert_refused("--windows-setup", stand_in=self.origin, windows_setup=None)
        self.assert_refused("must be a private file", signing=self.public)
        self.assert_refused("min-client-version-code", min_client_version_code=self.code + 1)
        (self.clone / release.SERVER_LEVEL_PATH).write_text("SERVER_LEVEL = 1\nSERVER_LEVEL = 2\n")
        git(self.clone, "add", ".")
        git(self.clone, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "two levels")
        git(self.clone, "push", "-q", "origin", "main")
        version = "2026.12.07.189"
        release_fixture.push_tag(self.clone, version, git(self.clone, "rev-parse", "HEAD"))
        self.assert_refused("does not state one server level", version=version)
        self.out.mkdir()
        with self.assertRaisesRegex(release.Refused, "does not exist yet"):
            self.assemble()

    def test_the_support_floor_is_written_for_desktop_only(self):
        self.assemble(min_client_version_code=180)
        for target in sorted(TARGETS):
            manifest = json.loads((self.out / public_name(target)).read_text())
            self.assertEqual(180 if target in SIGNED else None, manifest.get("min_client_version_code"))

    def test_cli_assembles_and_refuses(self):
        argv = ["assemble", "--version", self.version, "--public-repo", str(self.clone), "--out", str(self.out),
                "--linux", str(self.packages["linux-x86_64"]), "--windows", str(self.packages["windows-x64"]),
                "--macos", str(self.packages["macos-arm64"]), "--windows-setup", str(self.setup_program),
                "--key-dir", str(self.keys), "--android-signing", str(self.signing)]
        original = release.assemble
        with patch.object(release.deployment_profile, "load", lambda: self.profile), \
                patch.object(release, "assemble", lambda *a, **k: original(*a, **k, runner=self.runner)), \
                patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(1, release.main(argv))
            self.assertIn("missing: android-arm64", err.getvalue())
            self.assertFalse(self.out.exists())
            self.assertEqual(0, release.main([*argv, "--android", str(self.packages["android-arm64"])]))
            self.assertEqual("v" + self.version, json.loads(out.getvalue())["tag"])
            self.assertTrue((self.out / "SHA256SUMS").is_file())
            # --stand-in-repo: a local directory is read for everything; another address is refused.
            argv[argv.index("--out") + 1] = str(self.root / "second")
            argv += ["--android", str(self.packages["android-arm64"])]
            self.assertEqual(1, release.main([*argv, "--stand-in-repo", "https://github.com/other/anj-cloud.git"]))
            self.assertIn("must come from one repository", err.getvalue())
            self.assertFalse((self.root / "second").exists())
            out.seek(0)
            out.truncate()
            self.assertEqual(0, release.main([*argv, "--stand-in-repo", str(self.origin)]))
        self.assertEqual("a local stand-in repository", json.loads(out.getvalue())["read_from"])


class RelayTests(AssembleCase):
    """The assembled directory, published on the stand-in, through the fetch, to a gateway."""

    def setUp(self):
        super().setUp()
        self.assemble()
        self.standin = Standin(self.root, REPOSITORY)
        self.addCleanup(self.standin.close)
        self.standin.publish(self.version, {entry.name: entry.read_bytes() for entry in self.out.iterdir()})
        self.destination = Destination(self.fetch)
        self.level = 3

    def source(self):
        return release_fetch.Source(REPOSITORY, context=ssl.create_default_context(cafile=str(self.standin.ca)),
                                    dial=lambda _host, _port, timeout: socket.create_connection(
                                        ("127.0.0.1", self.standin.port), timeout))

    def fetch(self):
        settings = release_fetch.settings_from({"repository": REPOSITORY, "public_key": self.generated["public_key"],
                                                "key_id": self.generated["key_id"], "android_signer_sha256": CERTIFICATE})
        return release_fetch.Fetch(settings, self.source(), served=self.destination.releases, server_level=lambda: self.level,
                                   publish=self.destination.publish, directory=self.root / "work",
                                   record=self.root / "release-fetch.json")

    def test_confirm_passes_when_the_public_release_and_the_gateway_match_the_directory(self):
        result = release.confirm(self.out, self.destination, source=self.source())
        self.assertEqual(("confirmed", [], "done"), (result["state"], result["differences"], result["release_fetch"]))
        self.assertEqual({"matches the directory"}, set(result["public"].values()))
        self.assertEqual({(self.code, True)}, {(row["version_code"], row["matches"]) for row in result["served"].values()})
        self.assertEqual(1, self.destination.fetched)
        for target, manifest in self.destination.current.items():
            self.assertFalse({"asset", "requires_server"} & set(manifest))
            self.assertEqual(target in SIGNED, "signature" in manifest)

    def test_confirm_names_what_differs(self):
        self.level = 2          # the server is below the release's level: it holds, so the gateway serves nothing
        name = public_name("windows-x64")
        changed = json.loads(self.standin.releases[self.version][name])
        changed["requires_server"] = 2
        self.standin.releases[self.version][name] = json.dumps(changed).encode()
        del self.standin.releases[self.version][public_name("macos-arm64")]
        result = release.confirm(self.out, self.destination, source=self.source())
        self.assertEqual("differs", result["state"])
        self.assertEqual({"linux-x86_64": "matches the directory", "android-arm64": "matches the directory",
                          "windows-x64": "differs from the directory",
                          "macos-arm64": "the latest public release has none"}, result["public"])
        self.assertIn("windows-x64: the public manifest differs from the directory", result["differences"])
        self.assertIn(f"linux-x86_64: the gateway serves no release, not the directory's release {self.code}",
                      result["differences"])
        self.assertEqual({"windows-x64"}, set(self.destination.current))

    def test_confirm_needs_a_whole_release_directory(self):
        (self.out / public_name("linux-x86_64")).unlink()
        with self.assertRaisesRegex(release.Refused, "has no release-linux-x86_64.json"):
            release.confirm(self.out, self.destination, source=self.source())
        self.assertEqual(0, self.destination.fetched)

    def test_cli_confirm_runs_against_a_local_stack_through_the_stand_in(self):
        seen = []

        class Local(Destination):
            def __init__(inner, project, port=None):
                super().__init__(self.fetch)
                seen.append((project, port))
                self.destination = inner
        environment = {release_fetch.STANDIN_ENDPOINT: self.standin.endpoint, release_fetch.STANDIN_CA: str(self.standin.ca)}
        argv = ["confirm", "--dir", str(self.out), "--local-project", "anj-cloud-review-example", "--port", "8899"]
        with patch.object(release, "LocalTarget", Local), patch.object(release.deployment_profile, "load", lambda: self.profile), \
                patch.dict(os.environ, environment), patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(0, release.main(argv))
            self.assertEqual("confirmed", json.loads(out.getvalue())["state"])
            del self.standin.releases[self.version][public_name("linux-x86_64")]
            with patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(1, release.main(argv))
            self.assertIn("linux-x86_64: the public manifest the latest public release has none", err.getvalue())
        self.assertEqual([("anj-cloud-review-example", 8899)] * 2, seen)

    def test_production_confirm_goes_through_the_vm_operator_and_takes_no_stand_in(self):
        config = self.root / "ssh_config"
        config.write_text("Host anj-prod\n")
        commands = []

        def runner(argv, **kwargs):
            commands.append(argv[-1])
            output = self.fetch().run() if argv[-1].endswith(" release-fetch") else self.destination.releases()
            return subprocess.CompletedProcess(argv, 0, json.dumps(output).encode(), b"")
        destination = release.SshTarget(config=config, runner=runner)
        self.assertEqual("confirmed", release.confirm(self.out, destination, source=self.source())["state"])
        operator = ("cd /srv/anj-cloud/release/current && python3 -m deploy.access_operator --project anj-cloud-prod "
                    "--state-root /srv/anj-cloud/state")
        self.assertEqual([operator + " release-fetch", operator + " releases"], commands)
        with patch.dict(os.environ, {release_fetch.STANDIN_ENDPOINT: self.standin.endpoint,
                                     release_fetch.STANDIN_CA: str(self.standin.ca)}), \
                self.assertRaisesRegex(release.Refused, "stand-in is for dev and review stacks only"):
            release.confirm(self.out, destination, profile=self.profile)


if __name__ == "__main__":
    unittest.main()
