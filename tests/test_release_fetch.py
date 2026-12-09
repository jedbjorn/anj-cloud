"""Release fetch (spec #63, acceptance row 1): the address, redirect, manifest and trust rules,
the compatibility hold, and the operator commands around them.

The fetch runs for real against a local stand-in that redirects twice like GitHub
(tests/release_standin.py): TLS with a throwaway authority, the real host names, the real rules.
Only the socket is connected to the stand-in's port. Keys and certificates are made per test.
"""

import base64
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deploy import access_operator, release_fetch
from deploy.vm import bootstrap, paths
from tests.vm_bootstrap_fakes import FakeFacts, FakeSystem, write_answers
from release_standin import ASSET_HOST, GITHUB, Standin
from services.access.release_manifest import (ANDROID_FIELDS, DESKTOP_FIELDS, SIGNED, TARGETS, ManifestError,
                                              manifest_from, public_manifest_from, public_name, served_manifest,
                                              signed_message)
from services.access.server_level import SERVER_LEVEL

REPOSITORY = "owner/anj-cloud"
CERTIFICATE = "c4" * 32
ASSETS = {"linux-x86_64": "anj-cloud-linux-x86_64-0123456789ab.tar.gz",
          "windows-x64": "anj-cloud-0123456789ab-windows-x86_64.zip",
          "macos-arm64": "anj-cloud-macos-arm64-0.1.0+{code}-0123456789ab.zip",
          "android-arm64": "anj-cloud-2026.12.07.{code}.apk"}


class ReleaseKey:
    """A throwaway Ed25519 release key."""

    def __init__(self):
        self.private = Ed25519PrivateKey.generate()
        self.raw = self.private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.line = "ed25519 " + base64.b64encode(self.raw).decode()
        self.key_id = hashlib.sha256(self.raw).hexdigest()[:16]

    def sign(self, manifest):
        return base64.b64encode(self.private.sign(signed_message(manifest))).decode()


def public_release(key, code, *, requires_server=1, certificate=CERTIFICATE, size=70_000):
    """{target: (asset name, package bytes, public manifest)} of one release for all four targets."""
    release = {}
    for target in sorted(TARGETS):
        seed = hashlib.sha256(f"{target} {code}".encode()).digest()
        data = (seed * (size // len(seed) + 1))[:size]
        manifest = {"target": target, "version": f"2026.12.07.{code}", "version_code": code, "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(), "key_id": key.key_id}
        manifest["signature"] = key.sign(manifest)
        if target not in SIGNED:
            manifest["signer_sha256"] = certificate
        manifest.update(asset=ASSETS[target].format(code=code), requires_server=requires_server)
        release[target] = (manifest["asset"], data, manifest)
    return release


def assets_of(release, drop=()):
    assets = {}
    for target, (name, data, manifest) in release.items():
        if target not in drop:
            assets[name] = data
            assets[public_name(target)] = json.dumps(manifest).encode()
    return assets


class Gateway:
    """What the fetch needs of the gateway: the served releases, its level, and a publish that
    applies the gateway's own rule (the served manifest form, size, SHA-256, a higher number)."""

    def __init__(self, level=1):
        self.level, self.current, self.published = level, {}, []

    def served(self):
        return {target: {"current": self.current.get(target), "kept": []} for target in TARGETS}

    def publish(self, target, package, manifest):
        data = Path(package).read_bytes()
        if manifest != manifest_from(manifest, target) or len(data) != manifest["size"] \
                or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
            raise release_fetch.NotPublished("the gateway refused the release")
        current = self.current.get(target)
        if current and manifest["version_code"] <= current["version_code"]:
            raise release_fetch.NotPublished("version_code must be greater than the current release's")
        self.current[target] = manifest
        self.published.append((target, data, manifest))


class FetchCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="anj-release-fetch-")
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.standin = Standin(self.root, REPOSITORY)
        self.addCleanup(self.standin.close)
        self.key = ReleaseKey()
        self.gateway = Gateway()
        self.settings = release_fetch.Settings(REPOSITORY, self.key.raw, self.key.key_id, CERTIFICATE)

    def source(self):
        return release_fetch.Source(REPOSITORY, context=ssl.create_default_context(cafile=str(self.standin.ca)),
                                    dial=lambda _host, _port, timeout: socket.create_connection(
                                        ("127.0.0.1", self.standin.port), timeout))

    def fetch(self, **changes):
        options = dict(served=self.gateway.served, server_level=lambda: self.gateway.level, publish=self.gateway.publish,
                       directory=self.root / "work", record=self.root / "release-fetch.json", clock=lambda: 1796636400.0)
        options.update(changes)
        return release_fetch.Fetch(self.settings, self.source(), **options)

    def run_fetch(self, **changes):
        result = self.fetch(**changes).run()
        self.assertEqual("done", result["state"])
        self.assertEqual([], [entry.name for entry in (self.root / "work").iterdir() if entry.name != "run.lock"],
                         "a run leaves no temporary file")
        return result["targets"]

    def publish(self, release, **options):
        version = next(iter(release.values()))[2]["version"]
        self.standin.publish(version, assets_of(release, options.pop("drop", ())), **options)
        return version

    def change(self, release, changed, **fields):
        """Replace fields of the `changed` target's manifest in the stand-in without signing it again."""
        name, data, manifest = release[changed]
        release[changed] = (name, data, {**manifest, **fields})
        self.publish(release)

    def assert_refused(self, row, reason):
        self.assertEqual("refused", row["result"], row)
        self.assertIn(reason, row["detail"])


class PublishTests(FetchCase):
    def test_a_newer_signed_release_is_published_for_all_four_targets(self):
        release = public_release(self.key, 187)
        self.publish(release)
        results = self.run_fetch()
        self.assertEqual({"published"}, {row["result"] for row in results.values()})
        self.assertEqual({187}, {row["version_code"] for row in results.values()})
        self.assertEqual(sorted(TARGETS), sorted(target for target, _data, _manifest in self.gateway.published))
        for target, data, manifest in self.gateway.published:
            self.assertEqual(release[target][1], data)
            # A device receives exactly today's form: no server-only field, and no signature on Android.
            fields = DESKTOP_FIELDS if target in SIGNED else ANDROID_FIELDS
            self.assertEqual({"target", *fields}, set(manifest))
            self.assertEqual({name: release[target][2][name] for name in manifest}, manifest)

    def test_it_asks_the_two_addresses_and_follows_the_two_redirects(self):
        version = self.publish(public_release(self.key, 187))
        self.run_fetch()
        asked = [(host, path.split("?")[0]) for host, path, _headers in self.standin.requests]
        name, asset = public_name("linux-x86_64"), ASSETS["linux-x86_64"]
        for step in ((GITHUB, f"/{REPOSITORY}/releases/latest/download/{name}"),
                     (GITHUB, f"/{REPOSITORY}/releases/download/v{version}/{name}"),
                     (ASSET_HOST, f"/stand-in/{version}/{name}"),
                     (GITHUB, f"/{REPOSITORY}/releases/download/v{version}/{asset}"),
                     (ASSET_HOST, f"/stand-in/{version}/{asset}")):
            self.assertIn(step, asked)
        self.assertEqual(4 * 3 + 4 * 2, len(asked))
        self.assertLess(asked.index((GITHUB, f"/{REPOSITORY}/releases/latest/download/{name}")),
                        asked.index((GITHUB, f"/{REPOSITORY}/releases/download/v{version}/{asset}")))

    def test_requests_carry_no_credential_cookie_or_identifier(self):
        self.publish(public_release(self.key, 187))
        with patch.dict(os.environ, {"GITHUB_TOKEN": "example-token", "GH_TOKEN": "example-token",
                                     "https_proxy": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}):
            self.run_fetch()
        self.assertTrue(self.standin.requests)
        for _host, _path, headers in self.standin.requests:
            self.assertEqual({"host", "accept-encoding", "user-agent", "accept", "connection"},
                             {name.lower() for name in headers})
            self.assertEqual("anj-cloud-release-fetch", headers["User-Agent"])
            self.assertEqual("identity", headers["Accept-Encoding"])

    def test_no_manifest_is_nothing_to_do(self):
        # No release at all, then a latest release that carries no manifests (one from before spec #63).
        for arrange in (lambda: None, lambda: self.standin.publish("2026.12.01.186", {"anj-cloud-2026.12.01.186.apk": b"apk"})):
            arrange()
            results = self.run_fetch()
            self.assertEqual({"nothing new"}, {row["result"] for row in results.values()})
            self.assertIn("no manifest", results["android-arm64"]["detail"])
        self.assertEqual([], self.gateway.published)

    def test_an_equal_or_lower_version_code_is_nothing_new(self):
        self.publish(public_release(self.key, 187))
        self.run_fetch()
        published = list(self.gateway.published)
        results = self.run_fetch()                                     # equal
        self.assertEqual({"nothing new"}, {row["result"] for row in results.values()})
        self.assertIn("187 is served", results["linux-x86_64"]["detail"])
        self.publish(public_release(self.key, 186))                    # lower: an older signed release marked latest
        results = self.run_fetch()
        self.assertEqual({"nothing new"}, {row["result"] for row in results.values()})
        self.assertEqual(published, self.gateway.published)
        packages = [path for _host, path, _headers in self.standin.requests if "/stand-in/" in path and ".json" not in path]
        self.assertEqual(4, len(packages), "a release that is not newer is never downloaded")

    def test_one_failing_target_leaves_the_others_published(self):
        release = public_release(self.key, 187)
        self.change(release, "windows-x64", sha256="0" * 64)
        results = self.run_fetch()
        self.assert_refused(results["windows-x64"], "signature does not verify")
        self.assertEqual({"published"}, {row["result"] for target, row in results.items() if target != "windows-x64"})
        self.assertEqual(sorted(set(TARGETS) - {"windows-x64"}), sorted(target for target, _d, _m in self.gateway.published))
        # The next run tries the failed target again, and publishes it once the release is right.
        self.publish(public_release(self.key, 187))
        results = self.run_fetch()
        self.assertEqual("published", results["windows-x64"]["result"])
        self.assertEqual({"nothing new"}, {row["result"] for target, row in results.items() if target != "windows-x64"})

    def test_a_target_the_gateway_does_not_take_is_reported_and_tried_again(self):
        self.publish(public_release(self.key, 187))
        refuse = {"macos-arm64"}

        def publish(target, package, manifest):
            if target in refuse:
                raise release_fetch.NotPublished("Operator action rejected: the gateway is stopping")
            self.gateway.publish(target, package, manifest)
        results = self.run_fetch(publish=publish)
        self.assertEqual(("could not publish", "Operator action rejected: the gateway is stopping"),
                         (results["macos-arm64"]["result"], results["macos-arm64"]["detail"]))
        refuse.clear()
        self.assertEqual("published", self.run_fetch(publish=publish)["macos-arm64"]["result"])


class RedirectTests(FetchCase):
    def redirect_manifests(self, location):
        self.publish(public_release(self.key, 187))
        self.standin.hook = lambda host, path: (302, {"Location": location}, b"") \
            if "/releases/latest/download/" in path else None
        results = self.run_fetch()
        self.assertEqual([], self.gateway.published)
        return results

    def test_a_redirect_to_another_host_is_refused(self):
        for location in ("https://downloads.example/release-linux-x86_64.json",
                         "https://github.com.downloads.example/x", "https://notgithubusercontent.com/x",
                         "https://githubusercontent.com.example/x", "https://.githubusercontent.com/x",
                         "https://github.com:8443/x", "https://user@github.com/x", "//downloads.example/x"):
            with self.subTest(location=location):
                self.standin.requests.clear()
                results = self.redirect_manifests(location)
                for row in results.values():
                    self.assertEqual("refused", row["result"], row)
                    self.assertRegex(row["detail"], "redirect to (a host that is neither|another port)")
                self.assertEqual(4, len(self.standin.requests), "the refused address is never asked")

    def test_a_redirect_over_http_is_refused(self):
        for location in ("http://github.com/owner/anj-cloud/releases/download/v1/release-linux-x86_64.json",
                         "http://release-assets.githubusercontent.com/x", "ftp://github.com/x"):
            with self.subTest(location=location):
                for row in self.redirect_manifests(location).values():
                    self.assert_refused(row, "redirect that is not https")

    def test_more_than_five_redirects_are_refused_and_five_are_followed(self):
        self.publish(public_release(self.key, 187))
        hops = {"count": 7}     # latest -> /hop/2 -> … -> /hop/7: six redirects before the manifest

        def hook(host, path):
            if path.startswith("/hop/"):
                step = int(path.rsplit("/", 1)[1])
                if step < hops["count"]:
                    return 302, {"Location": f"/hop/{step + 1}"}, b""
                return 200, {}, json.dumps(public_release(self.key, 187)["linux-x86_64"][2]).encode()
            if path.endswith("/latest/download/release-linux-x86_64.json"):
                return 302, {"Location": "/hop/2"}, b""
            return None
        self.standin.hook = hook
        results = self.run_fetch()
        self.assert_refused(results["linux-x86_64"], "more than 5 redirects")
        self.assertEqual(6, len([1 for _host, path, _headers in self.standin.requests
                                 if "/hop/" in path or path.endswith("/latest/download/release-linux-x86_64.json")]))
        self.assertNotIn("linux-x86_64", [target for target, _d, _m in self.gateway.published])
        hops["count"] = 6       # five redirects, then the manifest
        self.assertEqual("published", self.run_fetch()["linux-x86_64"]["result"])

    def test_a_redirect_of_the_package_is_held_to_the_same_rule(self):
        self.publish(public_release(self.key, 187))
        self.standin.hook = lambda host, path: (302, {"Location": "https://downloads.example/package"}, b"") \
            if "/releases/download/" in path and not path.endswith(".json") else None
        results = self.run_fetch()
        for row in results.values():
            self.assert_refused(row, "neither github.com nor under githubusercontent.com")
        self.assertEqual([], self.gateway.published)

    def test_a_server_that_does_not_answer_is_not_a_refusal(self):
        self.publish(public_release(self.key, 187))
        self.standin.hook = lambda host, path: (503, {}, b"unavailable") if "windows" in path else None
        results = self.run_fetch()
        self.assertEqual(("could not reach GitHub", "GitHub answered 503 for the manifest"),
                         (results["windows-x64"]["result"], results["windows-x64"]["detail"]))
        self.assertEqual("published", results["linux-x86_64"]["result"])
        # Nothing listens: every target reports it, none is published, the run still ends.
        refused = socket.socket()
        refused.bind(("127.0.0.1", 0))
        port = refused.getsockname()[1]
        refused.close()
        source = release_fetch.Source(REPOSITORY, dial=lambda _h, _p, timeout: socket.create_connection(("127.0.0.1", port), timeout))
        fetch = self.fetch()
        fetch.source = source
        self.gateway.current.clear()
        results = fetch.run()["targets"]
        self.assertEqual({"could not reach GitHub"}, {row["result"] for row in results.values()})

    def test_a_certificate_of_another_authority_is_not_trusted(self):
        self.publish(public_release(self.key, 187))
        fetch = self.fetch()
        fetch.source = release_fetch.Source(REPOSITORY, dial=self.source().dial)     # the system's authorities
        results = fetch.run()["targets"]
        self.assertEqual({("could not reach GitHub", "SSLCertVerificationError")},
                         {(row["result"], row["detail"]) for row in results.values()})
        self.assertEqual([], self.gateway.published)


class ManifestTests(FetchCase):
    def test_a_manifest_over_16_kib_is_refused(self):
        release = public_release(self.key, 187)
        body = json.dumps(release["linux-x86_64"][2]).encode()
        padded = body[:-1] + b" " * (16 * 1024 + 1 - len(body)) + b"}"
        self.assertEqual(16 * 1024 + 1, len(padded))
        for headers in ({}, {"Transfer-Encoding": "chunked"}):
            with self.subTest(headers=headers):
                self.gateway.current.clear()
                self.publish(release)
                self.standin.hook = lambda host, path: (200, headers, padded) \
                    if host == ASSET_HOST and path.split("?")[0].endswith("release-linux-x86_64.json") else None
                self.assert_refused(self.run_fetch()["linux-x86_64"], "manifest larger than 16 KiB")
        # Exactly 16 KiB is read and checked.
        self.gateway.current.clear()
        exact = body[:-1] + b" " * (16 * 1024 - len(body)) + b"}"
        self.standin.hook = lambda host, path: (200, {}, exact) \
            if host == ASSET_HOST and path.split("?")[0].endswith("release-linux-x86_64.json") else None
        self.assertEqual("published", self.run_fetch()["linux-x86_64"]["result"])

    def test_a_manifest_for_another_target_is_refused(self):
        release = public_release(self.key, 187)
        # A correctly signed manifest of another target, served under this target's name.
        name, data, _manifest = release["linux-x86_64"]
        release["linux-x86_64"] = (name, data, {**release["windows-x64"][2], "asset": name})
        self.publish(release)
        results = self.run_fetch()
        self.assert_refused(results["linux-x86_64"], "another target")
        release = public_release(self.key, 187)
        self.change(release, "macos-arm64", target="macos-x64")
        self.assert_refused(self.run_fetch()["macos-arm64"], "another target")
        # The target is inside the signed lines: naming this target on another one's signature fails too.
        release = public_release(self.key, 188)
        name, data, _manifest = release["linux-x86_64"]
        release["linux-x86_64"] = (name, data, {**release["windows-x64"][2], "asset": name, "target": "linux-x86_64"})
        self.publish(release)
        self.assert_refused(self.run_fetch()["linux-x86_64"], "signature does not verify")

    def test_a_bad_signature_is_refused_on_each_of_the_four_targets(self):
        other = ReleaseKey()
        forged = public_release(other, 187)
        cases = {
            "signed by another key": lambda target, good: forged[target][2],
            "another key under this key's id": lambda target, good: {**forged[target][2], "key_id": self.key.key_id},
            "a changed version code": lambda target, good: {**good, "version_code": 999},
            "a changed version": lambda target, good: {**good, "version": "2026.12.07.999"},
            "a changed size": lambda target, good: {**good, "size": good["size"] + 1},
            "a changed SHA-256": lambda target, good: {**good, "sha256": "1" * 64},
            "an altered signature": lambda target, good: {
                **good, "signature": ("B" if good["signature"][0] == "A" else "A") + good["signature"][1:]},
        }
        for target in sorted(TARGETS):
            for name, alter in cases.items():
                with self.subTest(target=target, case=name):
                    release = public_release(self.key, 187)
                    asset, data, manifest = release[target]
                    release[target] = (asset, data, alter(target, manifest))
                    self.publish(release)
                    self.gateway.current.clear()
                    self.gateway.published.clear()
                    results = self.run_fetch()
                    self.assertEqual("refused", results[target]["result"])
                    self.assertRegex(results[target]["detail"], "signature does not verify|signed by another key")
                    self.assertNotIn(target, [published for published, _d, _m in self.gateway.published])
            with self.subTest(target=target, case="no signature at all"):
                release = public_release(self.key, 187)
                asset, data, manifest = release[target]
                release[target] = (asset, data, {k: v for k, v in manifest.items() if k not in ("signature", "key_id")})
                self.publish(release)
                self.gateway.current.clear()
                self.assert_refused(self.run_fetch()[target], "lacks key_id")

    def test_the_wrong_android_certificate_is_refused(self):
        self.publish(public_release(self.key, 187, certificate="d5" * 32))
        results = self.run_fetch()
        self.assert_refused(results["android-arm64"], "Android certificate differs")
        self.assertEqual(sorted(SIGNED), sorted(target for target, _d, _m in self.gateway.published))
        # A server whose settings name no Android certificate takes no Android release.
        self.settings = release_fetch.Settings(REPOSITORY, self.key.raw, self.key.key_id, None)
        self.publish(public_release(self.key, 188))
        self.assert_refused(self.run_fetch()["android-arm64"], "name no Android certificate")

    def test_a_path_or_an_address_in_asset_is_refused(self):
        for asset in ("../anj-cloud.apk", "dir/anj-cloud.tar.gz", "/etc/passwd", "https://downloads.example/a.zip",
                      "a b.zip", "", ".hidden", "x" * 129, "a\\b.zip", "a?b=c", "a%2Fb", 7, None):
            with self.subTest(asset=asset):
                release = public_release(self.key, 187)
                self.change(release, "linux-x86_64", asset=asset)
                self.gateway.current.clear()
                self.standin.requests.clear()
                self.assert_refused(self.run_fetch()["linux-x86_64"], "asset must be a file name")
                self.assertEqual(4 * 3 + 3 * 2, len(self.standin.requests), "no package was asked for the refused target")

    def test_other_manifest_faults_are_refused(self):
        cases = (({"requires_server": 0}, "requires_server"), ({"requires_server": "1"}, "requires_server"),
                 ({"requires_server": True}, "requires_server"), ({"extra": 1}, "Unexpected release manifest field"),
                 ({"version": "../1"}, "version"), ({"sha256": "ABC"}, "sha256"))
        for fields, reason in cases:
            with self.subTest(fields=fields):
                release = public_release(self.key, 187)
                self.change(release, "linux-x86_64", **fields)
                self.gateway.current.clear()
                self.assert_refused(self.run_fetch()["linux-x86_64"], reason)
        for body, reason in ((b"not json", "not JSON"), (b"\xff\xfe", "not JSON"), (b"[1]", "JSON object"),
                             (b"[" * 5000, "not JSON")):
            with self.subTest(body=body[:8]):
                self.standin.hook = lambda host, path: (200, {}, body) if host == ASSET_HOST and ".json" in path else None
                for row in self.run_fetch().values():
                    self.assert_refused(row, reason)

    def test_a_size_over_1_gib_is_refused_before_any_download(self):
        release = public_release(self.key, 187)
        for target in sorted(TARGETS):          # signed for that size: the refusal is the size itself
            asset, data, manifest = release[target]
            manifest = {**manifest, "size": 1024 ** 3 + 1}
            manifest["signature"] = self.key.sign(manifest)
            release[target] = (asset, data, manifest)
        self.publish(release)
        results = self.run_fetch()
        for row in results.values():
            self.assert_refused(row, "size above 1 GiB")
        self.assertEqual(4 * 3, len(self.standin.requests), "only the manifests were asked")


class DownloadTests(FetchCase):
    def stage_package(self, body, headers=None, sign_size=None):
        """A linux release whose package answer is `body` (the manifest stays signed for the real one,
        or for `sign_size` bytes)."""
        release = public_release(self.key, 187)
        if sign_size is not None:
            asset, data, manifest = release["linux-x86_64"]
            manifest = {**manifest, "size": sign_size}
            manifest["signature"] = self.key.sign(manifest)
            release["linux-x86_64"] = (asset, data, manifest)
        self.publish(release)
        asset = ASSETS["linux-x86_64"]
        self.standin.hook = lambda host, path: (200, headers or {}, body) \
            if host == ASSET_HOST and path.split("?")[0].endswith(asset) else None
        self.gateway.current.clear()
        self.gateway.published.clear()
        results = self.run_fetch()
        self.assertNotIn("linux-x86_64", [target for target, _d, _m in self.gateway.published])
        self.assertEqual(3, len(self.gateway.published))
        return results["linux-x86_64"]

    def test_a_size_mismatch_is_refused(self):
        data = public_release(self.key, 187)["linux-x86_64"][1]
        self.assert_refused(self.stage_package(data[:-1]), "package size differs from the manifest")
        self.assert_refused(self.stage_package(data + b"x"), "package size differs from the manifest")
        # Without a declared length the bytes themselves decide.
        chunked = {"Transfer-Encoding": "chunked"}
        self.assert_refused(self.stage_package(data[:-1], chunked), "smaller than the manifest's size")
        self.assert_refused(self.stage_package(data + b"x", chunked), "larger than the manifest's size")

    def test_the_download_stops_at_the_manifests_size(self):
        data = public_release(self.key, 187)["linux-x86_64"][1]
        written = []
        original = os.fdopen

        def recording(fd, mode="r", *args, **kwargs):
            stream = original(fd, mode, *args, **kwargs)
            if "w" in mode and "b" in mode:
                write = stream.write
                stream.write = lambda chunk: (written.append(len(chunk)), write(chunk))[1]
            return stream
        with patch.object(release_fetch.os, "fdopen", recording):
            row = self.stage_package(data + b"y" * 5_000_000, {"Transfer-Encoding": "chunked"})
        self.assert_refused(row, "larger than the manifest's size")
        self.assertEqual(4 * len(data), sum(written), "never more than the manifest's size is written per target")

    def test_a_sha256_mismatch_is_refused(self):
        data = public_release(self.key, 187)["linux-x86_64"][1]
        self.assert_refused(self.stage_package(bytes([data[0] ^ 1]) + data[1:]), "package SHA-256 differs from the manifest")

    def test_a_release_without_its_package_is_refused(self):
        release = public_release(self.key, 187)
        assets = assets_of(release)
        del assets[ASSETS["macos-arm64"].format(code=187)]
        self.standin.publish("2026.12.07.187", assets)
        results = self.run_fetch()
        self.assert_refused(results["macos-arm64"], "no package with the manifest's asset name")
        self.assertEqual(3, len(self.gateway.published))


class HoldTests(FetchCase):
    def test_a_release_that_needs_a_newer_server_is_held_until_the_server_is_upgraded(self):
        self.publish(public_release(self.key, 187))
        self.run_fetch()
        self.publish(public_release(self.key, 188, requires_server=2))
        self.standin.requests.clear()
        results = self.run_fetch()
        self.assertEqual({"held for a server update"}, {row["result"] for row in results.values()})
        self.assertEqual("release 188 needs server level 2; this server is at 1", results["linux-x86_64"]["detail"])
        self.assertEqual({187}, {manifest["version_code"] for manifest in self.gateway.current.values()})
        self.assertEqual(4 * 3, len(self.standin.requests), "a held release is not downloaded")
        self.assertEqual({"held for a server update"}, {row["result"] for row in self.run_fetch().values()})
        self.gateway.level = 2          # the server was upgraded: the next run publishes, no one publishes by hand
        results = self.run_fetch()
        self.assertEqual({"published"}, {row["result"] for row in results.values()})
        self.assertEqual({188}, {manifest["version_code"] for manifest in self.gateway.current.values()})
        self.assertNotIn("requires_server", self.gateway.current["linux-x86_64"])

    def test_requires_server_is_outside_the_signed_lines(self):
        release = public_release(self.key, 187, requires_server=2)
        self.change(release, "linux-x86_64", requires_server=1)       # changed after signing: hastens the offer only
        results = self.run_fetch()
        self.assertEqual("published", results["linux-x86_64"]["result"])
        self.assertEqual("held for a server update", results["windows-x64"]["result"])

    def test_this_source_states_one_whole_server_level(self):
        self.assertIs(int, type(SERVER_LEVEL))
        self.assertGreaterEqual(SERVER_LEVEL, 1)


class RunTests(FetchCase):
    def test_a_second_run_while_one_works_does_nothing(self):
        self.publish(public_release(self.key, 187))
        work = self.root / "work"
        work.mkdir(mode=0o700)
        fd = os.open(work / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = self.fetch().run()
        finally:
            os.close(fd)
        self.assertEqual("busy", result["state"])
        self.assertEqual(([], []), (self.standin.requests, self.gateway.published))
        self.assertFalse((self.root / "release-fetch.json").exists())
        self.assertEqual("done", self.fetch().run()["state"])

    def test_what_an_interrupted_run_left_is_removed(self):
        work = self.root / "work"
        work.mkdir(mode=0o700)
        (work / "0123456789abcdef.part").write_bytes(b"half a package")
        (work / "tmpabc.manifest").write_text("{}")
        self.run_fetch()

    def test_each_targets_last_result_is_kept_for_the_operator(self):
        release = public_release(self.key, 187)
        self.change(release, "windows-x64", sha256="0" * 64)
        self.run_fetch()
        last = release_fetch.last_results(self.root / "release-fetch.json")
        self.assertEqual({"time": "2026-12-07T09:40:00Z", "result": "published", "detail": "release 187 (2026.12.07.187)",
                          "version": "2026.12.07.187", "version_code": 187}, last["linux-x86_64"])
        self.assertEqual(("refused", "signature does not verify with the release key"),
                         (last["windows-x64"]["result"], last["windows-x64"]["detail"]))
        self.assertEqual(0o600, (self.root / "release-fetch.json").stat().st_mode & 0o777)
        self.assertEqual({}, release_fetch.last_results(self.root / "absent.json"))


class SettingsTests(unittest.TestCase):
    def test_no_repository_or_no_key_means_no_fetch(self):
        key = ReleaseKey()
        good = {"repository": REPOSITORY, "public_key": key.line, "key_id": key.key_id, "android_signer_sha256": CERTIFICATE}
        settings = release_fetch.settings_from(good)
        self.assertEqual((REPOSITORY, key.raw, key.key_id, CERTIFICATE),
                         (settings.repository, settings.public_key, settings.key_id, settings.android_signer_sha256))
        for missing in ("repository", "public_key"):
            with self.subTest(missing=missing), self.assertRaises(release_fetch.NotConfigured):
                release_fetch.settings_from({**good, missing: ""})
        with self.assertRaises(release_fetch.NotConfigured):
            release_fetch.settings_from(None)
        self.assertIsNone(release_fetch.settings_from({**good, "android_signer_sha256": ""}).android_signer_sha256)

    def test_the_committed_placeholder_profile_does_not_fetch(self):
        from deploy import deployment_profile
        example = deployment_profile.load({"ANJ_PROFILE": str(deployment_profile.EXAMPLE), "HOME": "/nonexistent"})
        with self.assertRaises(release_fetch.NotConfigured):
            release_fetch.settings_from(release_fetch.profile_values(example))

    def test_a_malformed_setting_is_an_error_not_a_fetch(self):
        key = ReleaseKey()
        good = {"repository": REPOSITORY, "public_key": key.line, "key_id": key.key_id, "android_signer_sha256": CERTIFICATE}
        for change, reason in (({"repository": "https://github.com/owner/anj-cloud"}, "owner"),
                               ({"repository": "owner"}, "owner"), ({"repository": "../owner/x"}, "owner"),
                               ({"public_key": "ed25519 AAAA"}, "public key"), ({"public_key": key.line[8:]}, "public key"),
                               ({"key_id": ReleaseKey().key_id}, "key_id"), ({"key_id": ""}, "key_id"),
                               ({"android_signer_sha256": "C4" * 32}, "Android certificate")):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                release_fetch.settings_from({**good, **change})


class PublicManifestRuleTests(unittest.TestCase):
    def test_public_manifests_carry_the_served_fields_and_the_server_only_ones(self):
        key = ReleaseKey()
        for target, (asset, _data, manifest) in public_release(key, 187).items():
            with self.subTest(target=target):
                self.assertEqual(manifest, public_manifest_from(manifest, target))
                served = served_manifest(manifest, target)
                self.assertEqual(served, manifest_from(served, target))
                self.assertFalse({"asset", "requires_server"} & set(served))
                self.assertEqual(target in SIGNED, "signature" in served)
                for name in ("asset", "requires_server", "key_id", "signature", "target"):
                    with self.assertRaisesRegex(ManifestError, "lacks " + name):
                        public_manifest_from({k: v for k, v in manifest.items() if k != name}, target)
                # The gateway's own rule still refuses a public manifest: only the reduced one is published.
                with self.assertRaisesRegex(ManifestError, "Unexpected release manifest field"):
                    manifest_from(manifest, target)
        self.assertEqual("release-linux-x86_64.json", public_name("linux-x86_64"))

    def test_the_signed_lines_are_unchanged_and_the_same_for_android(self):
        manifest = {"target": "android-arm64", "version": "2026.12.07.187", "version_code": 187, "size": 5,
                    "sha256": "ab" * 32, "key_id": "0123456789abcdef"}
        self.assertEqual(b"anj-cloud release v1\ntarget android-arm64\nversion 2026.12.07.187\nversion_code 187\n"
                         b"size 5\nsha256 " + b"ab" * 32 + b"\nkey_id 0123456789abcdef\n", signed_message(manifest))


class FakeStack:
    """The operator's stack: the gateway's `releases` and `server-level` answers and its publish."""

    def __init__(self, directory, level=1, production=False):
        self.local = Path(directory)
        self.profile = {"production": True} if production else None
        self.level, self.current, self.calls, self.uploads = level, {}, [], []

    def compose(self, *args, data=None):
        action = json.loads(data)["action"]
        self.calls.append(action)
        if action == "server-level":
            return json.dumps({"server_level": self.level})
        return json.dumps({target: {"current": self.current.get(target), "kept": []} for target in TARGETS})

    def compose_stream(self, *args, source, timeout=1800):
        target, manifest = args[6], json.loads(args[7])
        self.uploads.append((target, hashlib.sha256(source.read()).hexdigest(), manifest))
        self.current[target] = manifest
        return json.dumps({"state": "published"})


class OperatorTests(FetchCase):
    def setUp(self):
        super().setUp()
        self.profile = self.root / "profile.toml"
        self.write_profile()
        self.environment = patch.dict(os.environ, {
            "ANJ_PROFILE": str(self.profile), access_operator.STANDIN_ENDPOINT: self.standin.endpoint,
            access_operator.STANDIN_CA: str(self.standin.ca)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.stack = FakeStack(self.root / "stack")
        self.open_locks = set()

    def write_profile(self, repository=REPOSITORY, key=True):
        self.profile.write_text(f'[repo]\ngithub = "{repository}"\n[release]\n'
                                + (f'public_key = "{self.key.line}"\nkey_id = "{self.key.key_id}"\n' if key else "")
                                + f'android_signer_sha256 = "{CERTIFICATE}"\n')

    def test_release_fetch_publishes_through_release_publish_and_releases_shows_the_last_fetch(self):
        release = public_release(self.key, 187)
        self.change(release, "windows-x64", sha256="0" * 64)
        operator = access_operator.Operator(self.stack)
        self.assertEqual({None}, {row["fetch"] for row in operator.releases().values()})
        result = operator.release_fetch()
        self.assertEqual(("done", 1), (result["state"], result["server_level"]))
        self.assertEqual({"linux-x86_64": "published", "macos-arm64": "published", "android-arm64": "published",
                          "windows-x64": "refused"}, {target: row["result"] for target, row in result["targets"].items()})
        self.assertEqual(sorted(set(TARGETS) - {"windows-x64"}), sorted(target for target, _s, _m in self.stack.uploads))
        for target, digest, manifest in self.stack.uploads:
            self.assertEqual(hashlib.sha256(release[target][1]).hexdigest(), digest)
            self.assertEqual(served_manifest(release[target][2], target), manifest)
        shown = operator.releases()
        self.assertEqual(187, shown["linux-x86_64"]["current"]["version_code"])
        self.assertEqual("published", shown["linux-x86_64"]["fetch"]["result"])
        self.assertRegex(shown["linux-x86_64"]["fetch"]["time"], r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(("refused", "signature does not verify with the release key"),
                         (shown["windows-x64"]["fetch"]["result"], shown["windows-x64"]["fetch"]["detail"]))
        self.assertIsNone(shown["windows-x64"]["current"])
        self.assertEqual([], [entry.name for entry in (self.stack.local / "run/release-fetch").iterdir()
                              if entry.name != "run.lock"])

    def test_a_held_release_is_shown_and_published_after_the_upgrade(self):
        self.publish(public_release(self.key, 187, requires_server=2))
        operator = access_operator.Operator(self.stack)
        self.assertEqual({"held for a server update"}, {row["result"] for row in operator.release_fetch()["targets"].values()})
        self.assertEqual([], self.stack.uploads)
        self.assertEqual({"held for a server update"}, {row["fetch"]["result"] for row in operator.releases().values()})
        self.stack.level = 2
        self.assertEqual({"published"}, {row["result"] for row in operator.release_fetch()["targets"].values()})
        self.assertEqual({"published"}, {row["fetch"]["result"] for row in operator.releases().values()})

    def test_without_a_repository_or_a_key_nothing_is_asked(self):
        self.publish(public_release(self.key, 187))
        for arrange in (lambda: self.write_profile(repository=""), lambda: self.write_profile(key=False)):
            arrange()
            result = access_operator.Operator(self.stack).release_fetch()
            self.assertEqual("not configured", result["state"])
            self.assertEqual(([], [], []), (self.standin.requests, self.stack.calls, self.stack.uploads))

    def test_a_backup_or_restore_postpones_the_run(self):
        self.publish(public_release(self.key, 187))
        run = self.stack.local / "run"
        run.mkdir(parents=True)
        (run / "backup-in-progress").write_text(json.dumps({"deadline": "2026-12-07T03:40:00Z"}))
        result = access_operator.Operator(self.stack).release_fetch()
        self.assertEqual("skipped", result["state"])
        self.assertIn("A backup is running", result["detail"])
        self.assertEqual(([], []), (self.standin.requests, self.stack.uploads))

    def hold(self, name):
        """Take a lock of the backup's the way the backup does (deploy/backup.py `lock`, `restore_window`):
        exclusive, never waiting. Returns the descriptor; closing it lets go."""
        run = self.stack.local / "run"
        run.mkdir(parents=True, exist_ok=True)
        fd = os.open(run / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.addCleanup(lambda: os.close(fd) if fd in self.open_locks else None)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.open_locks.add(fd)
        return fd

    def let_go(self, fd):
        self.open_locks.discard(fd)
        os.close(fd)

    def test_the_locks_are_the_backups_own(self):
        self.assertEqual(("backup.lock", "restore.lock"), (access_operator.BACKUP_LOCK, access_operator.RESTORE_LOCK))
        self.assertEqual((paths.OPS_LOCK.name, paths.RESTORE_LOCK.name),
                         (access_operator.BACKUP_LOCK, access_operator.RESTORE_LOCK))

    def test_a_backup_in_its_preflight_holds_the_lock_before_its_marker_and_nothing_is_published(self):
        """The backup takes its lock, runs its preflight and only then writes its marker. A fetch that
        starts in between asks no one; one that was already running stops before it publishes."""
        release = public_release(self.key, 187)
        self.publish(release)
        operator = access_operator.Operator(self.stack)
        for name, what in (("backup.lock", "A backup or a release switch is running"), ("restore.lock", "A restore is running")):
            held = self.hold(name)
            self.assertEqual([], [entry.name for entry in (self.stack.local / "run").iterdir() if "in-progress" in entry.name])
            result = operator.release_fetch()
            self.assertEqual("skipped", result["state"])
            self.assertIn(what, result["detail"])
            self.assertIn("nothing was fetched", result["detail"])
            self.assertEqual(([], []), (self.standin.requests, self.stack.uploads))
            self.let_go(held)

        # The backup begins while the fetch is downloading the first target's package.
        taken = []

        def hook(host, path):
            if host == ASSET_HOST and not taken:
                taken.append(self.hold("backup.lock"))
        self.standin.hook = hook
        result = operator.release_fetch()
        self.assertEqual("skipped", result["state"])
        self.assertEqual("A backup or a release switch is running; android-arm64 was not published and the run stopped. "
                         "Retry after it finishes.", result["detail"])
        self.assertEqual(({}, []), (result["targets"], self.stack.uploads))
        self.assertEqual({None}, {row["fetch"] for row in operator.releases().values()})
        # The run stopped: the other targets were not even asked for.
        self.assertEqual({"release-android-arm64.json", release["android-arm64"][0]},
                         {path.split("?")[0].rsplit("/", 1)[1] for _host, path, _headers in self.standin.requests})
        self.assertEqual([], [entry.name for entry in (self.stack.local / "run/release-fetch").iterdir()
                              if entry.name != "run.lock"])
        # The next run, after the backup, publishes everything.
        self.let_go(taken[0])
        self.standin.hook = None
        result = operator.release_fetch()
        self.assertEqual(("done", {"published"}), (result["state"], {row["result"] for row in result["targets"].values()}))
        self.assertEqual(sorted(TARGETS), sorted(target for target, _digest, _manifest in self.stack.uploads))

    def test_a_backup_that_begins_between_two_targets_keeps_what_was_published_and_stops_the_run(self):
        self.publish(public_release(self.key, 187))
        operator = access_operator.Operator(self.stack)
        taken = []

        def hook(host, path):
            if host == GITHUB and path.endswith("/release-linux-x86_64.json") and not taken:
                taken.append(self.hold("backup.lock"))
        self.standin.hook = hook
        result = operator.release_fetch()
        self.assertEqual("skipped", result["state"])
        self.assertIn("linux-x86_64 was not published and the run stopped", result["detail"])
        self.assertEqual({"android-arm64": "published"}, {target: row["result"] for target, row in result["targets"].items()})
        self.assertEqual(["android-arm64"], [target for target, _digest, _manifest in self.stack.uploads])
        shown = operator.releases()
        self.assertEqual(("published", None), (shown["android-arm64"]["fetch"]["result"], shown["linux-x86_64"]["fetch"]))

    def test_a_publish_holds_both_locks_for_its_length_and_a_manual_publish_is_refused_as_before(self):
        release = public_release(self.key, 187)
        name, data, manifest = release["linux-x86_64"]
        package, record = self.root / name, self.root / "manifest.json"
        package.write_bytes(data)
        record.write_text(json.dumps(served_manifest(manifest, "linux-x86_64")))
        operator = access_operator.Operator(self.stack)
        run = self.stack.local / "run"

        def backup_could_start(lock):
            fd = os.open(run / lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            finally:
                os.close(fd)
            return True

        during = []
        upload = self.stack.compose_stream

        def compose_stream(*args, **options):
            during.append((backup_could_start("backup.lock"), backup_could_start("restore.lock")))
            return upload(*args, **options)
        self.stack.compose_stream = compose_stream
        for lock, what in (("backup.lock", "A backup or a release switch is running"), ("restore.lock", "A restore is running")):
            held = self.hold(lock)
            with self.assertRaisesRegex(RuntimeError, what + "; nothing was published. Retry after it finishes."):
                operator.release_publish("linux-x86_64", package, record)
            self.let_go(held)
        self.assertEqual(([], []), (during, self.stack.uploads))
        self.assertEqual("published", operator.release_publish("linux-x86_64", package, record)["state"])
        self.assertEqual([(False, False)], during)                  # no backup or restore can start meanwhile
        self.assertEqual((True, True), (backup_could_start("backup.lock"), backup_could_start("restore.lock")))

    def test_a_production_stack_reads_its_settings_file_and_refuses_a_stand_in(self):
        stack = FakeStack(self.root / "prod", production=True)
        stack.local.mkdir(mode=0o700)
        operator = access_operator.Operator(stack)
        # The deployment profile of the environment is not what a production stack reads.
        self.assertEqual("not configured", operator.release_fetch()["state"])
        (stack.local / "release-fetch.json").write_text(release_fetch.settings_text(
            {"repository": REPOSITORY, "public_key": self.key.line, "key_id": self.key.key_id}))
        with self.assertRaisesRegex(RuntimeError, "stand-in is for dev and review stacks only"):
            operator.release_fetch()
        self.assertEqual([], self.standin.requests)
        with patch.dict(os.environ):
            del os.environ[access_operator.STANDIN_ENDPOINT]
            source = operator.release_source(REPOSITORY)
        self.assertIs(release_fetch.dial, source.dial)
        (stack.local / "release-fetch.json").write_text("{")
        with self.assertRaisesRegex(RuntimeError, "settings file cannot be read"):
            operator.release_fetch()

    def test_cli_runs_release_fetch_and_releases(self):
        self.publish(public_release(self.key, 187))
        for command, key in (("release-fetch", "targets"), ("releases", "linux-x86_64")):
            with patch.object(access_operator, "stack_for", lambda *a: self.stack), \
                    patch("sys.argv", ["access_operator", command]), patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(0, access_operator.main())
            self.assertIn(key, json.loads(out.getvalue()))
        self.assertEqual(4, len(self.stack.uploads))


class VmSetupTests(unittest.TestCase):
    def test_the_timer_runs_hourly_and_a_few_minutes_after_start(self):
        units = bootstrap.rendered_units("/home/anj", {})
        timer, service = units["anj-cloud-release-fetch.timer"], units["anj-cloud-release-fetch.service"]
        for line in ("OnBootSec=5min", "OnUnitActiveSec=1h", "Unit=anj-cloud-release-fetch.service", "WantedBy=timers.target"):
            self.assertIn(line, timer)
        self.assertIn("anj-cloud-release-fetch.timer", bootstrap.ENABLED_UNITS)
        self.assertIn("anj-cloud-release-fetch.timer", bootstrap.TIMERS)
        self.assertIn(f"User={paths.VM_USER}\n", service)
        self.assertIn(f"WorkingDirectory={paths.RELEASE_CURRENT}\n", service)
        self.assertIn("ExecStart=/usr/bin/python3 -m deploy.access_operator --project anj-cloud-prod "
                      "--state-root /srv/anj-cloud/state release-fetch\n", service)
        self.assertNotIn("@", service + timer)

    def test_the_gateway_container_keeps_its_internal_network_only(self):
        compose = json.loads((Path(bootstrap.ROOT) / "deploy/compose.prod.json").read_text())
        networks = list(compose["services"]["access"]["networks"])
        self.assertEqual(["proxy"], networks)
        self.assertIs(True, compose["networks"]["proxy"]["internal"])
        self.assertNotIn("network_mode", compose["services"]["access"])

    def test_setup_writes_the_settings_from_its_answers(self):
        key = ReleaseKey()
        answers = bootstrap.validate_answers({"release_repository": REPOSITORY, "release_public_key": key.line,
                                              "release_key_id": key.key_id, "release_android_signer_sha256": CERTIFICATE})
        settings = release_fetch.settings_from(json.loads(bootstrap.release_fetch_text(answers)))
        self.assertEqual((REPOSITORY, key.raw, key.key_id, CERTIFICATE),
                         (settings.repository, settings.public_key, settings.key_id, settings.android_signer_sha256))
        with self.assertRaises(release_fetch.NotConfigured):
            release_fetch.settings_from(json.loads(bootstrap.release_fetch_text({})))
        self.assertTrue(paths.RELEASE_FETCH_SETTINGS.is_relative_to(paths.STATE_ROOT))
        self.assertTrue(paths.RELEASE_FETCH_DIR.is_relative_to(paths.RUN_DIR))
        self.assertEqual({}, bootstrap.DEFAULT_RELEASE_FETCH, "the committed placeholders name no release source")

    def test_answers_without_release_settings_keep_valid_settings_that_are_there(self):
        key, other = ReleaseKey(), ReleaseKey()
        there = release_fetch.settings_text({"repository": REPOSITORY, "public_key": key.line, "key_id": key.key_id,
                                             "android_signer_sha256": CERTIFICATE})
        empty = release_fetch.settings_text({})
        for answers in ({}, {"host": "gateway.example"}, {"release_repository": "", "release_public_key": "",
                                                          "release_key_id": "", "release_android_signer_sha256": ""}):
            self.assertEqual(there, bootstrap.release_fetch_text(answers, there))
            self.assertEqual(empty, bootstrap.release_fetch_text(answers))
            self.assertEqual(empty, bootstrap.release_fetch_text(answers, None))
            # Only valid settings are kept: anything else is written as the answers say.
            for broken in ("", "not json", "[]", empty, there.replace(key.key_id, "0" * 16),
                           release_fetch.settings_text({"repository": REPOSITORY})):
                self.assertEqual(empty, bootstrap.release_fetch_text(answers, broken))
        # Answers that name release settings win, also a single one.
        given = {"release_repository": "another/anj-cloud", "release_public_key": other.line, "release_key_id": other.key_id}
        self.assertEqual(release_fetch.settings_text({"repository": "another/anj-cloud", "public_key": other.line,
                                                      "key_id": other.key_id}), bootstrap.release_fetch_text(given, there))
        self.assertEqual(release_fetch.settings_text({"repository": "another/anj-cloud"}),
                         bootstrap.release_fetch_text({"release_repository": "another/anj-cloud"}, there))

    def recovery(self, release_answers="", restored=None):
        """The documented fresh-server recovery, `anj-cloud-setup --restore-from`, on fakes: the real
        Setup.run and the real Timers step. The restore step is a stand-in that puts the snapshot's
        state root in place, `restored` as its release-fetch.json. Returns (exit code, output, the
        settings file's text, what the Timers step reported)."""
        temp = Path(tempfile.mkdtemp(prefix="anj-release-recovery-"))
        self.addCleanup(shutil.rmtree, temp, True)
        state, settings = temp / "state", temp / "state" / "release-fetch.json"

        def patched(target, name, value):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("STATE_ROOT", state), ("STACK_CONFIG", state / "stack.json"),
                            ("CLOUDFLARE_TOKEN", state / "secrets" / "cloudflare-dns-token"),
                            ("NTFY_TOPIC", state / "secrets" / "ntfy-topic"), ("RELEASE_FETCH_SETTINGS", settings)):
            patched(bootstrap.paths, name, value)
        patched(bootstrap, "SYSTEMD_DIR", temp / "systemd")
        answers = write_answers(temp, 'ddns = "off"\nhost = "gateway.example.com"\n'
                                      'restic_password_file = "/run/anj-drill/p"\n' + release_answers)
        system = FakeSystem(dry=False, out=io.StringIO())
        system.responses.update({
            "systemctl is-enabled": (0, "enabled\n" * len(bootstrap.ENABLED_UNITS), ""),
            "systemctl is-active": (0, "active\n" * len(bootstrap.TIMERS), ""), "systemd-analyze verify": (0, "", "")})
        setup = bootstrap.Setup(bootstrap.parser().parse_args(["--restore-from", "/mnt/anj-backup", "--answers", str(answers)]),
                                system=system, facts=FakeFacts(system), out=io.StringIO())
        setup.backup_units = {"anj-cloud-backup.timer": "[Timer]\nOnCalendar=*-*-* 03:30:00\n"}
        self.assertFalse(settings.exists(), "a new server: nothing is there when the answers are collected")

        class Restored(bootstrap.Restore):
            def state(self):
                return False, "not restored"

            def apply(self):
                (state / "secrets").mkdir(parents=True)
                (state / "secrets" / "ntfy-topic").write_text("t" * 32 + "\n")
                (state / "stack.json").write_text(json.dumps({"host": "gateway.example.com"}))
                if restored is not None:
                    settings.write_text(restored)

            def verify(self):
                return True, "restored"
        patched(bootstrap.Setup, "step_list", lambda setup: [Restored(setup), bootstrap.Timers(setup)])
        for name in ("summary", "write_evidence", "save_record", "sweep_first_code"):
            patched(bootstrap.Setup, name, lambda setup, *args, **options: None)
        patched(bootstrap, "preflight", lambda *args, **options: [])
        patched(bootstrap.DataDisk, "needs_init", lambda disk: False)
        code = setup.run()
        timers = next((entry for entry in setup.steps if entry["name"] == "Timers"), {})
        return code, setup.out.getvalue(), settings.read_text() if settings.exists() else None, timers

    def test_a_full_recovery_keeps_the_restored_settings_and_explicit_answers_replace_them(self):
        key, other = ReleaseKey(), ReleaseKey()
        restored = release_fetch.settings_text({"repository": REPOSITORY, "public_key": key.line, "key_id": key.key_id,
                                                "android_signer_sha256": CERTIFICATE})
        # Recovery as documented, without the release answers: the fetch stays on.
        code, text, written, timers = self.recovery(restored=restored)
        self.assertEqual(0, code, text)
        self.assertEqual(restored, written)
        self.assertEqual((REPOSITORY, key.key_id), (lambda found: (found.repository, found.key_id))(
            release_fetch.settings_from(json.loads(written))))
        self.assertEqual("changed", timers["result"])
        self.assertIn(f"client release fetch hourly (from {REPOSITORY}, settings kept as found: the answers name none)",
                      timers["after"])
        # Explicit answers replace what was restored.
        given = (f'release_repository = "another/anj-cloud"\nrelease_public_key = "{other.line}"\n'
                 f'release_key_id = "{other.key_id}"\n')
        code, text, written, timers = self.recovery(given, restored=restored)
        self.assertEqual(0, code, text)
        self.assertEqual(release_fetch.settings_text({"repository": "another/anj-cloud", "public_key": other.line,
                                                      "key_id": other.key_id}), written)
        self.assertIn("client release fetch hourly (from another/anj-cloud)", timers["after"])
        # A snapshot from before the fetch existed, or one whose settings are not valid: off, as the answers say.
        for snapshot in (None, restored.replace(key.key_id, "f" * 16)):
            code, text, written, timers = self.recovery(restored=snapshot)
            self.assertEqual(0, code, text)
            self.assertEqual(release_fetch.settings_text({}), written)
            self.assertIn("off: no repository or release key in the settings", timers["after"])

    def test_setup_refuses_malformed_release_answers(self):
        key = ReleaseKey()
        for answers, named in (({"release_repository": "owner"}, "release_repository"),
                               ({"release_public_key": "ed25519 AAAA", "release_key_id": key.key_id}, "release_public_key"),
                               ({"release_public_key": key.line, "release_key_id": "0" * 16}, "release_key_id"),
                               ({"release_public_key": key.line}, "release_key_id"),
                               ({"release_key_id": key.key_id}, "release_public_key"),
                               ({"release_android_signer_sha256": "xyz"}, "release_android_signer_sha256"),
                               ({"release_repository": 7}, "release_repository")):
            with self.subTest(answers=answers), self.assertRaisesRegex(bootstrap.SetupError, named):
                bootstrap.validate_answers(answers)


if __name__ == "__main__":
    unittest.main()
