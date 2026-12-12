import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from deploy import client_version, release
from release_fixture import git, linux_package, macos_package, public_repository, windows_package
from tool import client_tag_build as build


class TagIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.repo, _remote, heads, _codes = public_repository(folder, commits=2)
        self.commit = heads[-1]
        code, self.version = client_version.release_version(self.repo, self.commit)
        self.env = {"GITHUB_REPOSITORY": build.PUBLIC_REPOSITORY, "GITHUB_EVENT_NAME": "push",
                    "GITHUB_SHA": self.commit, "GITHUB_RUN_ID": "782", "GITHUB_RUN_ATTEMPT": "2"}
        self.event = {"repository": {"full_name": build.PUBLIC_REPOSITORY, "private": False},
                      "after": self.commit, "created": True, "deleted": False}
        self.expected = {"repository": build.PUBLIC_REPOSITORY, "source_head": self.commit,
                         "version": self.version, "version_code": code, "run_id": "782", "run_attempt": "2"}

    def tag(self, name, *, annotated=False):
        if annotated:
            git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "tag", "-am", "Fixture tag", name, self.commit)
        else:
            git(self.repo, "tag", name, self.commit)
        self.event["ref"] = self.env["GITHUB_REF"] = "refs/tags/" + name
        return self.event["ref"]

    def accept(self, ref):
        self.assertEqual({**self.expected, "ref": ref}, build.tag_identity(self.repo, self.event, self.env))

    def test_exact_release_and_candidate_tags(self):
        self.accept(self.tag(f"v{self.version}"))
        self.accept(self.tag(f"v{self.version}-rc.2"))

    def test_annotated_tag_verifies_peeled_commit(self):
        ref = self.tag(f"v{self.version}", annotated=True)
        self.event["after"] = git(self.repo, "rev-parse", ref)
        self.accept(ref)

    def test_wrong_version_or_noncanonical_candidate(self):
        self.tag(f"v{self.version.rsplit('.', 1)[0]}.9")
        with self.assertRaisesRegex(release.Refused, "does not match the release version"):
            build.tag_identity(self.repo, self.event, self.env)
        self.tag(f"v{self.version}-rc.0")
        with self.assertRaisesRegex(release.Refused, "new release tag push"):
            build.tag_identity(self.repo, self.event, self.env)

    def test_checkout_or_push_for_other_commit(self):
        self.tag(f"v{self.version}")
        other = git(self.repo, "rev-parse", "HEAD^")
        for event, env in (({**self.event, "after": other}, self.env),
                           (self.event, {**self.env, "GITHUB_SHA": other})):
            with self.assertRaisesRegex(release.Refused, "must match"):
                build.tag_identity(self.repo, event, env)
        git(self.repo, "checkout", "--detach", other)
        with self.assertRaisesRegex(release.Refused, "must match"):
            build.tag_identity(self.repo, self.event, self.env)

    def test_ref_must_be_on_public_main(self):
        self.tag(f"v{self.version}")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD^")
        with self.assertRaisesRegex(release.Refused, "on public main"):
            build.tag_identity(self.repo, self.event, self.env)

    def test_only_a_new_push_of_the_named_public_repository_tag_qualifies(self):
        self.tag(f"v{self.version}")
        for changes in ({"repository": {"full_name": "example/fork", "private": False}},
                        {"repository": {"full_name": build.PUBLIC_REPOSITORY, "private": True}},
                        {"created": False}, {"deleted": True}):
            with self.subTest(event=changes), self.assertRaisesRegex(release.Refused, "new release tag push"):
                build.tag_identity(self.repo, {**self.event, **changes}, self.env)
        for changes in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_REPOSITORY": "example/fork"}):
            with self.subTest(env=changes), self.assertRaisesRegex(release.Refused, "new release tag push"):
                build.tag_identity(self.repo, self.event, {**self.env, **changes})
        branch = "refs/heads/main"
        with self.assertRaisesRegex(release.Refused, "new release tag push"):
            build.tag_identity(self.repo, {**self.event, "ref": branch}, {**self.env, "GITHUB_REF": branch})

    def test_windows_dispatch_accepts_only_the_selected_commit_in_either_repository(self):
        private, public = "example/anj-cloud-dev", build.PUBLIC_REPOSITORY
        expected = {field: self.expected[field] for field in ("source_head", "version", "version_code")}
        for repository in (private, public):
            event = {"repository": {"full_name": repository}}
            env = {**self.env, "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": repository}
            self.assertEqual(expected, build.windows_dispatch_identity(self.repo, event, env))
            with self.assertRaisesRegex(release.Refused, "current repository"):
                build.windows_dispatch_identity(self.repo, {"repository": {"full_name": "example/fork"}}, env)
            with self.assertRaisesRegex(release.Refused, "requires a manual run"):
                build.windows_dispatch_identity(self.repo, event, {**env, "GITHUB_EVENT_NAME": "push"})
            with self.assertRaisesRegex(release.Refused, "does not match"):
                build.windows_dispatch_identity(self.repo, event, {**env, "GITHUB_SHA": git(self.repo, "rev-parse", "HEAD^")})

    def test_build_helper_imports_without_posix_file_locking(self):
        subprocess.run(
            [sys.executable, "-c", "import sys; sys.modules['fcntl'] = None; from tool import client_tag_build"],
            cwd=build.REPO,
            check=True,
        )


class PackageChecksTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.commit = "a" * 40
        self.version = "2026.12.12.187"
        self.identity = {"source_head": self.commit, "version": self.version, "version_code": 187,
                         "repository": build.PUBLIC_REPOSITORY, "ref": "refs/tags/v" + self.version,
                         "run_id": "782", "run_attempt": "2"}
        generated = release.keygen(self.folder / "key", self.folder / "key.pub")
        self.key_text = generated["public_key"]
        self.key = release.parse_public(self.key_text)

    def test_public_desktop_profile_needs_only_a_valid_key(self):
        for malformed in ("", "# placeholder", "ed25519 AAAA", self.key_text + "\n# extra"):
            with self.assertRaises(release.Refused):
                build.apply_profile.public_build_profile(malformed)
        profile = build.apply_profile.public_build_profile(self.key_text)
        rendered = build.apply_profile.render(profile)
        self.assertEqual({build.apply_profile.KEY_FILE}, set(rendered))
        self.assertEqual(self.key, release.parse_public(rendered[build.apply_profile.KEY_FILE]))

    def test_desktop_checksums_and_receipts(self):
        for target, make in ((build.LINUX, linux_package), (build.MACOS, macos_package)):
            with self.subTest(target=target):
                directory = self.folder / target
                directory.mkdir()
                artifact = make(directory, self.commit, 187, self.version, self.key_text)
                checksum = artifact.with_name(artifact.name + ".sha256")
                size, sha = release.file_sha256(artifact)
                checksum.write_text(f"{sha}  {artifact.name}\n")
                outputs = build.verify(target, directory, self.identity, self.key)
                self.assertEqual(artifact, outputs["artifact"])
                self.assertEqual(checksum, outputs["checksum"])
                result = json.loads(outputs["receipt"].read_text())
                self.assertEqual({**self.identity, "target": target, "artifact": artifact.name, "sha256": sha,
                                  "size": size, "key_id": release.key_id(self.key)},
                                 {field: value for field, value in result.items() if field != "signature"})
                outputs["receipt"].unlink()
                with self.assertRaisesRegex(release.Refused, "verification key"):
                    build.verify(target, directory, self.identity, bytes(32))
                with self.assertRaisesRegex(release.Refused, "version does not match"):
                    build.verify(target, directory, {**self.identity, "version": "other"}, self.key)
                checksum.write_text("incorrect\n")
                with self.assertRaisesRegex(release.Refused, "checksum does not match"):
                    build.verify(target, directory, self.identity, self.key)
                self.assertFalse(outputs["receipt"].exists())

    def test_windows_checks_bundle_identity_and_rejects_a_key_in_a_manual_build(self):
        for public_key in (self.key, None):
            with self.subTest(signed=bool(public_key)):
                artifact = windows_package(self.folder, self.commit, 187, self.version, self.key_text if public_key else "")
                checksum = artifact.with_name(artifact.name + ".sha256")
                _, digest = release.file_sha256(artifact)
                checksum.write_text(f"{digest}  {artifact.name}\n")
                self.assertEqual({"artifact": artifact, "checksum": checksum},
                                 build.verify(build.WINDOWS, self.folder, self.identity, public_key))
                with self.assertRaisesRegex(release.Refused, "verification key"):
                    build.verify(build.WINDOWS, self.folder, self.identity, None if public_key else self.key)
                with self.assertRaisesRegex(release.Refused, "version does not match"):
                    build.verify(build.WINDOWS, self.folder, {**self.identity, "version": "other"}, public_key)
                checksum.write_text("incorrect\n")
                with self.assertRaisesRegex(release.Refused, "checksum does not match"):
                    build.verify(build.WINDOWS, self.folder, self.identity, public_key)

    def apk(self, *, abi="arm64-v8a", machine=b"\xb7\x00", signed=False, apk_block=False, omit=()):
        path = self.folder / "test.apk"
        with zipfile.ZipFile(path, "w") as archive:
            for library in ({"libapp.so", "libflutter.so", "libanj_rootfs.so"} - set(omit)):
                archive.writestr(f"lib/{abi}/{library}", b"\x7fELF\x02\x01" + bytes(12) + machine)
            if signed:
                archive.writestr("META-INF/CERT.RSA", b"signature")
        if apk_block:
            with zipfile.ZipFile(path) as archive:
                central = archive.start_dir
            data = path.read_bytes()
            block = b"APK Sig Block 42"
            # Update the end of central directory's recorded central directory offset.
            offset = (central + len(block)).to_bytes(4, "little")
            path.write_bytes(data[:central] + block + data[central:-6] + offset + data[-2:])
        return path

    def test_unsigned_native_android_package(self):
        build.check_unsigned_arm64(self.apk())
        for changes, message in (({"abi": "x86_64"}, "only arm64-v8a"), ({"machine": b"\x3e\x00"}, "not an arm64 ELF"),
                                 ({"omit": ("libapp.so",)}, "missing required"), ({"signed": True}, "JAR signature"),
                                 ({"apk_block": True}, "APK signing block")):
            with self.subTest(changes=changes), self.assertRaisesRegex(release.Refused, message):
                build.check_unsigned_arm64(self.apk(**changes))
