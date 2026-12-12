"""Checked publication, with the assembler's real output and no GitHub writes from the test suite."""
from contextlib import redirect_stderr, redirect_stdout
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import unittest
from unittest.mock import patch
import zipfile

from deploy import client_version, deployment_profile, release
import release_fixture
from test_release_assemble import AssembleCase
from tool import publish, publish_release, release_gate

OWNER = "jedbjorn"
FIXTURE = f"{OWNER}/anj-cloud-release-qualification-0123456789ab"
HOST = "gateway.proof.example"
NETWORK = "11" + ".22.33.44"
TOKEN = "ghp_" + "aB3dE6fG9hJ2" * 3


class BuiltDirectory(AssembleCase):
    def setUp(self):
        super().setUp()
        self.profile.update(gateway={"host": HOST, "origin": f"https://{HOST}"}, dns={}, host={}, network={},
                            household={}, export={})
        self.profile["repo"]["github"] = FIXTURE
        self.windows_run["head_repository"]["full_name"] = FIXTURE
        self.configured = self.origin
        with zipfile.ZipFile(self.packages[release.ANDROID_TARGET], "w") as archive:
            archive.writestr("assets/runtime/NOTICES.Z", gzip.compress(b"Licenses for bundled components.\n"))
            private = self.profile["release"]
            archive.writestr("assets/runtime/publisher.txt",
                             f"{private['public_key']}\n{private['key_id']}\n{private['android_signer_sha256']}\n")
        # A macOS distribution ZIP can hold symlinks. Check the target bytes without opening them.
        with zipfile.ZipFile(self.packages["macos-arm64"], "a") as archive:
            symlink = zipfile.ZipInfo("AnJ Cloud.app/Contents/Frameworks/Current")
            symlink.create_system, symlink.external_attr = 3, 0o120777 << 16
            archive.writestr(symlink, "Versions/A")

    def main(self, *, notes=None, member=None, changed=None):
        if member:
            platform, path, body = member
            with zipfile.ZipFile(self.packages[platform], "a", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(path, body)
        self.assemble(stand_in=self.origin)
        if changed:
            changed(self.out)
        stderr, stdout = io.StringIO(), io.StringIO()
        load_profile = deployment_profile.load
        with patch.object(publish.deployment_profile, "load", side_effect=lambda env=None: load_profile(env) if env
                          else self.profile), \
                patch.object(publish, "source_commit"), \
                patch.object(publish, "git"), \
                patch.object(publish_release.release, "server_level", return_value=3), \
                patch.object(client_version, "release_version", return_value=(self.code, self.version)), \
                patch.object(publish_release, "tag_commit", return_value=self.commit), \
                patch.object(publish_release, "notes_from_tag", return_value=("Public title", notes or "Public notes")), \
                patch.object(publish_release, "gh_api", return_value={"full_name": FIXTURE, "private": True}), \
                patch.object(publish_release, "gh_runner", side_effect=self.runner), \
                patch.object(publish_release, "upload_release") as upload, \
                redirect_stderr(stderr), redirect_stdout(stdout):
            write = publish_release.publish

            def private_fixture(directory, profile, git_env):
                return write(directory, profile, git_env, fixture=FIXTURE,
                             system=lambda _: {NETWORK}, public=lambda _: {NETWORK})

            with patch.object(publish_release, "publish", side_effect=private_fixture):
                status = publish.main(["release", str(self.out)])
        return status, stderr.getvalue() + stdout.getvalue(), upload

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_publishes_all_assets_from_assemble(self):
        status, output, upload = self.main()
        self.assertEqual(status, 0, output)
        self.assertIn("with 15 assets", output)
        upload.assert_called_once()
        self.assertEqual(set(upload.call_args.args[2]), {entry.name for entry in self.out.iterdir()})

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_notes_refusal_redacts_household_value(self):
        status, output, upload = self.main(notes=f"Public notes\n{HOST}\n")
        self.assertEqual(status, 1)
        self.assertIn(f"release-notes/{self.version}.md:2: gateway host", output)
        self.assertNotIn(HOST, output)
        upload.assert_not_called()

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_checks_nested_gzip_in_android(self):
        status, output, upload = self.main(member=(release.ANDROID_TARGET, "assets/conf.gz",
                                                   gzip.compress(f"server={HOST}\n".encode())))
        self.assertEqual(status, 1)
        self.assertIn(".apk/assets/conf.gz/[gzip data]:1: gateway host", output)
        self.assertNotIn(HOST, output)
        upload.assert_not_called()

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_checks_binary_and_withholds_secret_member_name(self):
        status, output, upload = self.main(member=("macos-arm64", f"AnJ Cloud.app/Contents/{TOKEN}.txt",
                                                   b"\x00" + HOST.encode("utf-16-le") + b"\x00"))
        self.assertEqual(status, 1)
        self.assertIn("[name withheld]", output)
        self.assertIn("gateway host in binary content", output)
        self.assertIn("gitleaks github-pat in a name", output)
        self.assertNotIn(HOST, output)
        self.assertNotIn(TOKEN, output)
        upload.assert_not_called()

    def test_refuses_missing_checksum_before_any_upload(self):
        status, output, upload = self.main(changed=lambda folder: (folder / "SHA256SUMS").unlink())
        self.assertEqual(status, 1)
        self.assertIn("exactly the packages, manifests and checksums", output)
        upload.assert_not_called()

    def test_refuses_changed_setup_without_opening_it_as_an_archive(self):
        status, output, upload = self.main(changed=lambda folder: (folder / release.WINDOWS_SETUP).write_bytes(b"new"))
        self.assertEqual(status, 1)
        self.assertIn("checksum did not match", output)
        upload.assert_not_called()

    def test_refuses_swapped_setup_with_consistent_staged_checksums(self):
        def replace_setup(folder):
            name = release.WINDOWS_SETUP
            old = release.file_sha256(folder / name)[1]
            (folder / name).write_bytes(b"Replacement installer")
            new = release.file_sha256(folder / name)[1]
            (folder / (name + ".sha256")).write_text(f"{new}  {name}\n")
            sums = folder / release.CHECKSUMS
            sums.write_text(sums.read_text().replace(f"{old}  {name}\n", f"{new}  {name}\n"))

        status, output, upload = self.main(changed=replace_setup)
        self.assertEqual(status, 1)
        self.assertIn(f"{release.WINDOWS_SETUP} does not match the official Windows tag workflow artifact", output)
        upload.assert_not_called()

    def windows_key_files(self, *, extra_key=False):
        windows = self.packages["windows-x64"]
        with zipfile.ZipFile(windows) as package:
            entries = {name: package.read(name) for name in package.namelist()}
        top = next(iter(entries)).split("/", 1)[0]
        receipt_name = f"{top}/bundle-receipt.json"
        receipt = json.loads(entries[receipt_name])
        sample = release_gate.gate.HERE.parent / "apps/client" / (release_gate.apply_profile.KEY_FILE + ".example")
        keys = {release.KEY_PAYLOAD: self.public.read_bytes(), release.KEY_PAYLOAD + ".example": sample.read_bytes()}
        if extra_key:
            keys["data/unrelated-key.pub"] = b"A different unverified credential-like file"
        for name, body in keys.items():
            body = body.replace(b"\n", b"\r\n")
            entries[f"{top}/{name}"] = body
            receipt["files_sha256"][name] = hashlib.sha256(body).hexdigest()
        entries[receipt_name] = json.dumps(receipt, indent=2).encode()
        with zipfile.ZipFile(windows, "w", zipfile.ZIP_DEFLATED) as package:
            for name, body in entries.items():
                package.writestr(name, body)
        self.setup_program.write_bytes(release_fixture.SETUP + windows.read_bytes())

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_windows_receipt_accepts_only_known_publisher_key_crlf_checksums(self):
        self.windows_key_files()
        status, output, upload = self.main()
        self.assertEqual(status, 0, output)
        upload.assert_called_once()

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_windows_receipt_still_refuses_an_unrelated_key(self):
        self.windows_key_files(extra_key=True)
        status, output, upload = self.main()
        self.assertEqual(status, 1)
        self.assertIn("gitleaks generic-api-key", output)
        upload.assert_not_called()

    @unittest.skipUnless(shutil.which("gitleaks"), "requires gitleaks")
    def test_android_vendor_case_variant_requires_the_pinned_library(self):
        self.profile["household"]["accounts"] = ["abc"]
        declared_vendor = b"\x00aBc\x00"
        with patch.object(release_gate, "FLUTTER_ARM64_SHA256", hashlib.sha256(declared_vendor).hexdigest()), \
                patch.object(release_gate, "FLUTTER_ACCOUNT_OFFSETS", frozenset({1})):
            status, output, upload = self.main(member=(release.ANDROID_TARGET, "lib/arm64-v8a/libflutter.so",
                                                       declared_vendor + b"\x00"))
        self.assertEqual(status, 1)
        self.assertIn("lib/arm64-v8a/libflutter.so: household account in binary content", output)
        upload.assert_not_called()


class DraftTransaction(unittest.TestCase):
    def transaction(self, failure=None):
        version, code, commit = "2026.12.12.187", 187, "a" * 40
        title, notes = f"AnJ Cloud {version}", "Published release notes"
        facts = {"asset.txt": (10, "a" * 64), "other.txt": (20, "b" * 64)}
        other = {"id": 13, "name": "another draft", "tag_name": "v" + version, "draft": True}
        records = {13: other}
        calls = []

        def api(path, method="GET", *, data=None, pages=False):
            calls.append(method)
            if pages:
                return [[*records.values()]]
            if method == "POST":
                records[17] = {"id": 17, **data, "assets": []}
                if failure == "create":
                    raise release.Refused("Create response lost.")
                return records[17]
            if method == "PATCH":
                if failure == "publish":
                    raise release.Refused("Publish refused.")
                records[17].update(data)
                if failure == "published":
                    raise release.Refused("Publish response lost.")
            if method == "DELETE":
                del records[int(path.split("/")[-1])]
                return None
            return records[17]

        def upload(repository, draft_id, path):
            if failure == "upload" and records[17]["assets"]:
                raise release.Refused("Failed second upload.")
            size, digest = facts[path.name]
            asset = {"name": path.name, "size": size, "digest": f"sha256:{digest}", "state": "uploaded"}
            records[draft_id]["assets"].append(asset)
            return asset

        with patch.object(client_version, "check_github_version"):
            try:
                publish_release.upload_release(FIXTURE, Path("/placeholder"), facts, version, code, commit, title, notes,
                                               lambda: "b" * 40 if failure == "tag" else commit, api=api, upload=upload)
            except release.Refused:
                self.assertIn(failure, ("upload", "publish", "create", "tag"))
                self.assertEqual({13: other}, records)
                self.assertEqual("DELETE", calls[-1])
            else:
                self.assertIn(failure, (None, "published"))
                self.assertIs(records[17]["draft"], False)
                self.assertEqual(records[17]["name"], title)
                self.assertEqual(len(records[17]["assets"]), len(facts))

    def test_publishes_only_after_all_assets(self):
        self.transaction()

    def test_keeps_others_drafts_and_recovers_ambiguous_responses(self):
        for failure in ("create", "upload", "tag", "publish", "published"):
            with self.subTest(failure=failure):
                self.transaction(failure)


class BinaryAccount(unittest.TestCase):
    def test_vendor_offsets_allow_only_the_recognized_cases(self):
        rules = [re.compile(r"\babc\b", re.I)]
        self.assertFalse(release_gate.account_literal(b"\x00aBc\x00", None, {"abc"}, rules, {1}))
        self.assertTrue(release_gate.account_literal(b"\x00abc\x00", None, {"abc"}, rules, {1}))
        self.assertTrue(release_gate.account_literal(b"\x00aBc\x00 user aBc\n", None, {"abc"}, rules, {1}))

    def test_only_a_case_variant_in_the_call_operand_is_exempt(self):
        account = "abc"
        rules = [re.compile(r"\babc\b", re.I)]
        displacement = b"aBc\x00"
        instruction = b"\xcc\xe8" + displacement
        data = instruction + bytes(int.from_bytes(displacement, "little")) + b"\xc3"
        section = (0, len(data))
        self.assertFalse(release_gate.account_literal(data, section, {account}, rules))
        self.assertTrue(release_gate.account_literal(data, (8, len(data)), {account}, rules))
        self.assertTrue(release_gate.account_literal(data, section, {"aBc"}, rules))
        self.assertTrue(release_gate.account_literal(data + b"user aBc\n", section, {account}, rules))
        encoded = b"\x00\x00" + "aBc".encode("utf-16-le")
        self.assertTrue(release_gate.account_literal(data + encoded, section, {account}, rules))


if __name__ == "__main__":
    unittest.main()
