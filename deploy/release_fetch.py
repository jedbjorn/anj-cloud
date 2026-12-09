"""Release fetch (spec #63): the server takes the latest client release from the public GitHub
repository, checks it, and publishes it to its own gateway. Devices keep asking their gateway.

It runs outside the gateway container, as the operator account: on a timer in the server VM
(deploy/vm/systemd/anj-cloud-release-fetch.timer: hourly, and a few minutes after start) and on
request (`access_operator release-fetch`). The gateway container gets no route to the internet;
what is fetched reaches it through the operator's `release-publish`, whose own checks and
two-release retention stay as they are.

Per target, in this order:

 1. ask https://github.com/<owner>/<repo>/releases/latest/download/release-<target>.json, with no
    cookie, no credential and no identifier of a household, account, device or server;
 2. follow redirects only over https, only to github.com or a host ending in
    .githubusercontent.com, at most 5;
 3. no manifest (404): the latest release has nothing for this target;
 4. check the manifest: at most 16 KiB, the field rule, the target, the signature against the
    release key of the settings; Android also: signer_sha256 equals the settings' certificate;
 5. a version code not above the one being served: nothing to do;
 6. a release that requires a higher server level than the running gateway's is held;
 7. download https://github.com/<owner>/<repo>/releases/download/v<version>/<asset> to a
    temporary file on the data disk, stop at the manifest's size, check size and SHA-256 (a
    manifest size above 1 GiB is refused);
 8. publish the package and the manifest without its server-only fields, remove the file.

Each target stands alone: a failure for one does not stop the others, and it is tried again at
the next run. One run at a time: a second run that starts while one is working does nothing.
Nothing is published while a backup, a restore or a release switch runs: the run does not start, or
ends where it is when one begins meanwhile (skipped), and the next run tries again.

Settings ({repository, public_key, key_id, android_signer_sha256}) come from the deployment
profile: in the server VM, the file the setup writes from it (<state root>/release-fetch.json);
for a dev or review stack, the profile itself. No repository or no key means no fetch.

Standard library and `cryptography` (the operator CLI's own dependency) only.
"""

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import time
from urllib.parse import quote, urljoin, urlsplit

from services.access.release_manifest import (TARGETS, ManifestError, public_manifest_from, public_name,
                                              served_manifest, signed_message)

GITHUB = "github.com"
ASSET_HOST_SUFFIX = ".githubusercontent.com"
MAX_REDIRECTS = 5
MAX_MANIFEST = 16 * 1024
MAX_DOWNLOAD = 1024 * 1024 * 1024
# Names the software only: no version, host, account or device.
USER_AGENT = "anj-cloud-release-fetch"
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9_.-]{1,100}")
KEY_ID = re.compile(r"[0-9a-f]{16}")
SHA256 = re.compile(r"[0-9a-f]{64}")
CHUNK = 256 * 1024
# One socket operation, and one whole package (1 GiB at about 600 KiB/s).
SOCKET_TIMEOUT = 60.0
DOWNLOAD_LIMIT = 30 * 60.0
REDIRECTS = (301, 302, 303, 307, 308)

# Results, as the operator reads them (`release-fetch`, and `releases` for the last run).
PUBLISHED = "published"
NOTHING_NEW = "nothing new"
HELD = "held for a server update"
UNREACHABLE = "could not reach GitHub"
REFUSED = "refused"
# Not one of the checks: the release passed them and the gateway did not take it (it is stopped,
# or a backup holds it). Tried again at the next run like every other result.
NOT_PUBLISHED = "could not publish"
SETTING_NAMES = ("repository", "public_key", "key_id", "android_signer_sha256")


class Unreachable(Exception):
    """GitHub did not answer, or answered with something that is no answer to the question."""


class Refused(Exception):
    """A check failed; the message names it."""


class NotPublished(Exception):
    """The gateway did not take a checked release."""


class Postponed(Exception):
    """The gateway takes no release for now (a backup or restore runs): the run ends here, as
    skipped, and the next run tries again."""


class NotConfigured(Exception):
    """The settings name no repository or no release key: this server does not fetch."""


# Settings --------------------------------------------------------------------------------------

class Settings:
    def __init__(self, repository, public_key, key_id, android_signer_sha256=None):
        self.repository, self.public_key, self.key_id = repository, public_key, key_id
        self.android_signer_sha256 = android_signer_sha256


def public_key_from(line):
    """The raw 32-byte Ed25519 key of a profile's `ed25519 <base64>` line."""
    kind, _, encoded = line.strip().partition(" ")
    try:
        raw = base64.b64decode(encoded.strip(), validate=True)
    except ValueError:
        raw = b""
    if kind != "ed25519" or len(raw) != 32:
        raise ValueError("The release public key must be `ed25519 <base64 of 32 bytes>`")
    return raw


def settings_from(values):
    """Checked settings. NotConfigured when there is nothing to fetch from or to check against;
    ValueError when a value that is given is malformed (a wrong setting never fetches unchecked)."""
    values = {name: str((values or {}).get(name) or "").strip() for name in SETTING_NAMES}
    if not values["repository"]:
        raise NotConfigured("The settings name no public repository; nothing is fetched")
    if not values["public_key"]:
        raise NotConfigured("The settings name no release key; nothing is fetched")
    if not REPOSITORY.fullmatch(values["repository"]):
        raise ValueError("The release repository must be <owner>/<name> on GitHub")
    raw = public_key_from(values["public_key"])
    if not KEY_ID.fullmatch(values["key_id"]) or hashlib.sha256(raw).hexdigest()[:16] != values["key_id"]:
        raise ValueError("The release key_id is not the id of the release public key")
    signer = values["android_signer_sha256"] or None
    if signer is not None and not SHA256.fullmatch(signer):
        raise ValueError("The Android certificate must be 64 lowercase hex characters")
    return Settings(values["repository"], raw, values["key_id"], signer)


def profile_values(profile):
    """The four settings as a deployment profile (deploy/deployment_profile.py) names them."""
    release = profile.get("release") or {}
    return {"repository": (profile.get("repo") or {}).get("github", ""), "public_key": release.get("public_key", ""),
            "key_id": release.get("key_id", ""), "android_signer_sha256": release.get("android_signer_sha256", "")}


def settings_text(values):
    """The settings file the VM setup writes (<state root>/release-fetch.json)."""
    return json.dumps({name: str((values or {}).get(name) or "") for name in SETTING_NAMES}, indent=2, sort_keys=True) + "\n"


# The public repository --------------------------------------------------------------------------

def allowed(url):
    """`url` split, when the fetch may ask it: https, github.com or a host ending in
    .githubusercontent.com, the default port, no credentials. Refused otherwise."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        raise Refused("redirect to an address that cannot be read") from None
    if parts.scheme != "https":
        raise Refused("redirect that is not https")
    if host != GITHUB and not (host.endswith(ASSET_HOST_SUFFIX) and len(host) > len(ASSET_HOST_SUFFIX)):
        raise Refused("redirect to a host that is neither github.com nor under githubusercontent.com")
    if port not in (None, 443) or parts.username is not None or parts.password is not None:
        raise Refused("redirect to another port or with credentials")
    return parts


class _Connection(http.client.HTTPSConnection):
    """An https connection whose socket comes from `dial` (tests connect a stand-in); the
    certificate is still checked against the host that was asked."""

    def __init__(self, host, context, timeout, dial):
        super().__init__(host, 443, timeout=timeout, context=context)
        self._tls, self._dial = context, dial

    def connect(self):
        raw = self._dial(self.host, self.port, self.timeout)
        try:
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def dial(host, port, timeout):
    return socket.create_connection((host, port), timeout)


class Source:
    """The release addresses of one public repository, read without sign-in."""

    def __init__(self, repository, *, context=None, dial=dial, timeout=SOCKET_TIMEOUT, monotonic=time.monotonic):
        if not REPOSITORY.fullmatch(repository):
            raise ValueError("The release repository must be <owner>/<name> on GitHub")
        self.repository, self.dial, self.timeout, self.monotonic = repository, dial, timeout, monotonic
        self.context = context or ssl.create_default_context()

    def latest(self, name):
        return f"https://{GITHUB}/{self.repository}/releases/latest/download/{quote(name, safe='')}"

    def tagged(self, version, asset):
        return (f"https://{GITHUB}/{self.repository}/releases/download/"
                f"{quote('v' + version, safe='')}/{quote(asset, safe='')}")

    @contextmanager
    def open(self, url):
        """The final response for `url` after at most MAX_REDIRECTS allowed redirects. Every
        request carries a Host, the fixed User-Agent and nothing else of ours."""
        connection = None
        try:
            for _hop in range(MAX_REDIRECTS + 1):
                parts = allowed(url)
                connection = _Connection(parts.hostname.lower(), self.context, self.timeout, self.dial)
                try:
                    connection.request("GET", (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                                       headers={"User-Agent": USER_AGENT, "Accept": "*/*", "Connection": "close"})
                    response = connection.getresponse()
                except (OSError, http.client.HTTPException) as error:
                    raise Unreachable(type(error).__name__) from None
                if response.status not in REDIRECTS:
                    yield response
                    return
                location = response.getheader("Location")
                connection.close()
                connection = None
                if not location:
                    raise Refused("redirect without an address")
                url = urljoin(url, location)
            raise Refused(f"more than {MAX_REDIRECTS} redirects")
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def read(response, amount):
        try:
            return response.read(amount)
        except (OSError, http.client.HTTPException) as error:
            raise Unreachable(type(error).__name__) from None

    def manifest(self, target):
        """The bytes of the latest release's manifest for `target`; None when it has none."""
        with self.open(self.latest(public_name(target))) as response:
            if response.status == 404:
                return None
            if response.status != 200:
                raise Unreachable(f"GitHub answered {response.status} for the manifest")
            declared = response.getheader("Content-Length")
            if declared is not None and (not declared.isdigit() or int(declared) > MAX_MANIFEST):
                raise Refused("manifest larger than 16 KiB")
            body = self.read(response, MAX_MANIFEST + 1)
        if len(body) > MAX_MANIFEST:
            raise Refused("manifest larger than 16 KiB")
        return body

    def download(self, version, asset, size, sha256, path):
        """The package into `path` (created here, 0600): never more than `size` bytes, then the
        size and SHA-256 checks."""
        deadline = self.monotonic() + DOWNLOAD_LIMIT
        with self.open(self.tagged(version, asset)) as response:
            if response.status == 404:
                raise Refused("the release has no package with the manifest's asset name")
            if response.status != 200:
                raise Unreachable(f"GitHub answered {response.status} for the package")
            declared = response.getheader("Content-Length")
            if declared is not None and (not declared.isdigit() or int(declared) != size):
                raise Refused("package size differs from the manifest")
            digest, remaining = hashlib.sha256(), size
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                while remaining:
                    if self.monotonic() > deadline:
                        raise Unreachable("the download took longer than its time limit")
                    chunk = self.read(response, min(CHUNK, remaining))
                    if not chunk:
                        raise Refused("package is smaller than the manifest's size")
                    digest.update(chunk)
                    stream.write(chunk)
                    remaining -= len(chunk)
                # The download stops at the signed size: one more byte is only asked for, never kept.
                if self.read(response, 1):
                    raise Refused("package is larger than the manifest's size")
                stream.flush()
                os.fsync(stream.fileno())
        if digest.hexdigest() != sha256:
            raise Refused("package SHA-256 differs from the manifest")


# Dev and review stacks only: `127.0.0.1:<port>` of a local stand-in for GitHub and the CA file
# its certificate chains to. Every rule still applies (addresses, redirects, sizes, signature);
# only the connection goes to the stand-in. A production stack refuses to run with it set.
STANDIN_ENDPOINT, STANDIN_CA = "ANJ_RELEASE_FETCH_STANDIN", "ANJ_RELEASE_FETCH_STANDIN_CA"


def source_for(repository, *, production, environ=None):
    """GitHub, or for a dev or review stack the local stand-in the environment names."""
    environ = os.environ if environ is None else environ
    endpoint = environ.get(STANDIN_ENDPOINT)
    if not endpoint:
        return Source(repository)
    if production:
        raise RuntimeError("A release stand-in is for dev and review stacks only; nothing was fetched")
    match = re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", endpoint)
    authority = environ.get(STANDIN_CA)
    if not match or not authority:
        raise RuntimeError(f"{STANDIN_ENDPOINT} must be 127.0.0.1:<port> and {STANDIN_CA} its CA file")
    port = int(match.group(1))
    return Source(repository, context=ssl.create_default_context(cafile=authority),
                  dial=lambda _host, _port, timeout: dial("127.0.0.1", port, timeout))


# Checks ----------------------------------------------------------------------------------------

def signature_verifies(public_key, message, signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(base64.b64decode(signature, validate=True), message)
    except (InvalidSignature, ValueError):
        return False
    return True


def checked_manifest(body, target, settings):
    """The public manifest in `body`, after every check that needs no gateway: JSON, the 1 GiB
    ceiling, the field rule, the target, the release key's signature, Android's certificate."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):   # UnicodeDecodeError is a ValueError
        raise Refused("manifest is not JSON") from None
    if isinstance(data, dict) and type(data.get("size")) is int and data["size"] > MAX_DOWNLOAD:
        raise Refused("package size above 1 GiB")
    try:
        manifest = public_manifest_from(data, target)
    except ManifestError as error:
        raise Refused(str(error)) from None
    if manifest["key_id"] != settings.key_id:
        raise Refused("manifest signed by another key than the settings' release key")
    if not signature_verifies(settings.public_key, signed_message(manifest), manifest["signature"]):
        raise Refused("signature does not verify with the release key")
    if "signer_sha256" in manifest:
        if settings.android_signer_sha256 is None:
            raise Refused("the settings name no Android certificate")
        if manifest["signer_sha256"] != settings.android_signer_sha256:
            raise Refused("Android certificate differs from the settings'")
    return manifest


# The run ---------------------------------------------------------------------------------------

def iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def private_directory(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError("release fetch storage is not a plain directory")
    return path


def write_private(path, text):
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def last_results(record_path):
    """{target: {time, result, detail, …}} of each target's last fetch; {} before the first."""
    try:
        data = json.loads(Path(record_path).read_text())
    except (OSError, ValueError):
        return {}
    targets = data.get("targets") if isinstance(data, dict) else None
    return {name: row for name, row in targets.items() if name in TARGETS and isinstance(row, dict)} \
        if isinstance(targets, dict) else {}


class Fetch:
    """One run over every target. `served()` gives {target: {"current": manifest or None}} and
    `server_level()` the running gateway's level; `publish(target, package, manifest)` hands a
    checked release to the gateway and raises NotPublished when it does not take it, or Postponed
    when it takes none for now (the run then ends as skipped)."""

    def __init__(self, settings, source, *, served, server_level, publish, directory, record, clock=time.time):
        self.settings, self.source = settings, source
        self.served, self.server_level, self.publish = served, server_level, publish
        self.directory, self.record_path, self.clock = Path(directory), Path(record), clock

    def run(self):
        private_directory(self.directory)
        fd = os.open(self.directory / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"state": "busy", "detail": "Another release fetch is running; this one did nothing"}
            for entry in self.directory.iterdir():     # what an interrupted run left behind
                if entry.name.endswith((".part", ".manifest")) and not entry.is_symlink():
                    entry.unlink(missing_ok=True)
            level, served = self.server_level(), self.served()
            results, postponed = {}, None
            for target in sorted(TARGETS):
                try:
                    results[target] = self.one(target, (served.get(target) or {}).get("current"), level)
                except Postponed as error:
                    postponed = str(error)     # this target and the ones after it keep their last result
                    break
            kept = last_results(self.record_path)
            kept.update(results)
            private_directory(self.record_path.parent)
            write_private(self.record_path, json.dumps({"targets": kept}, indent=2, sort_keys=True) + "\n")
            if postponed is not None:
                return {"state": "skipped", "detail": postponed, "server_level": level, "targets": results}
            return {"state": "done", "server_level": level, "targets": results}
        finally:
            os.close(fd)

    def one(self, target, current, level):
        try:
            result, detail, manifest = self.attempt(target, current, level)
        except Unreachable as error:
            result, detail, manifest = UNREACHABLE, str(error), None
        except Refused as error:
            result, detail, manifest = REFUSED, str(error), None
        except NotPublished as error:
            result, detail, manifest = NOT_PUBLISHED, str(error), None
        except Postponed:
            raise
        except Exception as error:  # noqa: BLE001 - one target never stops the others; the kind only
            result, detail, manifest = NOT_PUBLISHED, "unexpected " + type(error).__name__, None
        row = {"time": iso(self.clock()), "result": result, "detail": detail}
        if manifest is not None:
            row.update(version=manifest["version"], version_code=manifest["version_code"])
        return row

    def attempt(self, target, current, level):
        body = self.source.manifest(target)
        if body is None:
            return NOTHING_NEW, "the latest public release has no manifest for this target", None
        manifest = checked_manifest(body, target, self.settings)
        code = manifest["version_code"]
        if current is not None and code <= current["version_code"]:
            return NOTHING_NEW, f"the latest public release is {code}; {current['version_code']} is served", manifest
        if manifest["requires_server"] > level:
            return HELD, (f"release {code} needs server level {manifest['requires_server']}; "
                          f"this server is at {level}"), manifest
        package = self.directory / (secrets.token_hex(8) + ".part")
        try:
            self.source.download(manifest["version"], manifest["asset"], manifest["size"], manifest["sha256"], package)
            self.publish(target, package, served_manifest(manifest, target))
        finally:
            package.unlink(missing_ok=True)
        return PUBLISHED, f"release {code} ({manifest['version']})", manifest
