"""Serialized, bounded mutations with a durable fence for uncertain backend work."""

import asyncio
from email.utils import parsedate_to_datetime
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import unquote, urlsplit

from aiohttp import BasicAuth, ClientTimeout, web
from defusedxml import ElementTree as SafeET

from . import name_rule
from .observe import iso
from .protocol import (MAX_XML, UPLOAD_LIMIT, UPLOAD_LIMIT_HEADER, UPLOAD_LIMIT_MAX, UPLOAD_LIMIT_MIN, UPLOAD_LIMIT_PREVIOUS, Rejection,
                       backend_root, size_label, gateway_reference, rewrite_multistatus)

CONCRETE_ETAG = re.compile(r'"[^"\r\n]{1,256}"\Z')
# Nextcloud's OC-FileId: the zero-padded numeric file ID followed by the instance ID.
OC_FILE_ID = re.compile(r"([0-9]{1,19})oc[0-9a-z]{1,64}\Z")
FILE_ID = re.compile(r"([0-9]{1,19})\Z")
# A folder listing (names only, Mutations.siblings): resource types only, streamed through a
# bounded parse. About 37,000 entries fit; a larger folder refuses with 503.
SIBLING_XML = 8 * 1024 * 1024
SIBLINGS_PROPFIND = b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
# Nextcloud keeps a file's ETag when it is overwritten within the whole second of its previous
# write (flag SC-103): the cache scanner reuses the stored ETag while the storage mtime, which has
# one-second resolution, is unchanged. An overwrite therefore waits until the backend's clock has
# left that second; the margin covers a filesystem clock that trails the backend's by a few ticks.
SETTLE_MARGIN = 0.05
# Upload staging (spec #61 Upload Without Blocking). Each upload in progress reserves its declared
# length plus this floor against ANJ_STAGING_BYTES; the data disk must also keep this much free
# beyond the upload. The default budget holds two uploads at the 250 MiB limit with headroom.
STAGING_FLOOR = 32 * 1024 * 1024
STAGING_DEFAULT = 600 * 1024 * 1024
# A full budget answers 503 with this Retry-After (seconds); clients treat 503 as retryable.
STAGING_RETRY_AFTER = 30
# Sending a staged upload to the backend: Nextcloud answers only after it has written the whole
# file, so the read timeout covers that write at the limit on a slow disk (as the fetch import).
BACKEND_UPLOAD_TIMEOUT = ClientTimeout(total=None, sock_connect=10, sock_read=300)
MIB = 1024 * 1024
log = logging.getLogger(__name__)


def split_leaf(relative):
    """(encoded parent ending in '/' or '', decoded final name) of an encoded relative DAV path."""
    parent, _, leaf = relative.rstrip("/").rpartition("/")
    return (parent + "/" if parent else ""), unquote(leaf)


def http_seconds(value):
    """Whole epoch seconds of an HTTP date (getlastmodified, Date), else None."""
    try:
        return int(parsedate_to_datetime(value or "").timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def settle_delay(modified, now):
    """Seconds an overwrite must wait so the backend stamps it in a later second than `modified`.

    `modified` is the file's last-modified second and `now` the backend's clock when it reported
    it, both whole seconds from the backend, so the gateway's own clock is never compared with
    it. `now` is truncated: the backend may be anywhere inside that second, hence the full
    second. A time that cannot be read is treated as written this second. A file dated beyond
    the next second cannot share a second with a write made now.
    """
    if modified is None or now is None:
        return 1 + SETTLE_MARGIN
    if now <= modified <= now + 1:
        return modified + 1 - now + SETTLE_MARGIN
    return 0


# The gateway accepts every name except these (spec #49 Gateway): name_rule.cloud_check's reasons.
# New clients never send them; the refusal is the backstop.
NAME_ERROR = "name-not-portable"
NAME_TEXT = {
    "empty": "A name is required.",
    "untrimmed": "Names cannot start or end with a space.",
    "forbiddenCharacter": "Names cannot contain / or \\ or control characters.",
    "forbiddenName": "The cloud does not accept this name.",
    "forbiddenExtension": "Names ending in .part or .filepart are unfinished downloads and are not stored.",
    "tooLong": "Names are limited to %d bytes." % name_rule.MAX_BYTES,
}


def name_refusal(reason):
    """422 `name-not-portable` (spec #49): the name, never the path, is the problem."""
    return web.json_response({"error": NAME_ERROR, "reason": reason, "message": "Name not allowed in the cloud. " + NAME_TEXT[reason]},
                             status=422, headers={"Cache-Control": "no-store"})


def file_id(value, pattern=FILE_ID):
    """The positive numeric file ID in `value` (an oc:fileid, or OC-FileId with OC_FILE_ID), else None."""
    match = pattern.fullmatch(value or "")
    number = int(match.group(1)) if match else 0
    return number if 0 < number < 2 ** 63 else None


async def bounded_body(response, limit=MAX_XML):
    parts, size = [], 0
    async for chunk in response.content.iter_chunked(16384):
        size += len(chunk)
        if size > limit:
            raise ValueError("Backend metadata exceeds development limit")
        parts.append(chunk)
    return b"".join(parts)


class Mutations:
    def __init__(self, gateway):
        self.gateway = gateway
        self.lock = asyncio.Lock()
        self.tasks = set()
        self.owners = {}
        self.dispatched = set()
        self.added_failures = 0
        self.unchanged_versions = 0
        self.sleep = asyncio.sleep
        # A limit set at runtime by the owner console (spec #27) is persisted in the registry and
        # wins over the startup environment, which stays the default until one is set.
        self.capacity = int(os.environ.get("ANJ_STAGING_BYTES", STAGING_DEFAULT))
        # Only a budget that cannot hold even the smallest limit refuses to start: every budget the
        # previous gateway started with holds at least that (review finding 1).
        if self.capacity < UPLOAD_LIMIT_MIN + STAGING_FLOOR:
            raise ValueError("ANJ_STAGING_BYTES must be at least %d (1 MiB uploads plus the 32 MiB staging floor)"
                             % (UPLOAD_LIMIT_MIN + STAGING_FLOOR))
        stored = self.raise_previous_limit(self.saved_limit())
        self.limit = int(stored) if stored is not None else int(os.environ.get("ANJ_MAX_TRANSFER_BYTES", UPLOAD_LIMIT))
        if self.limit <= 0:
            raise ValueError("Invalid development staging budget")
        if self.limit + STAGING_FLOOR > self.capacity:
            # A budget too small for one upload at this limit: serve the largest limit it holds, and
            # leave the owner's saved value as it is (one line per start).
            applied = self.capacity - STAGING_FLOOR
            self.note({"event": "upload-limit-capped", "saved_bytes": self.limit, "applied_bytes": applied, "staging_bytes": self.capacity})
            self.limit = applied
        # Bytes reserved by uploads in progress (declared length plus STAGING_FLOOR each), and how
        # many of them are still receiving their body outside the lock.
        self.reserved = 0
        self.receiving = 0
        self.directory = gateway.registry.directory / "uploads"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.directory.chmod(0o700)
        # Staging files were never committed authority; an in-flight backend fence survives restart.
        # Nothing is in progress yet, so every staging file found here is a leftover.
        for path in self.directory.glob("stage-*"):
            path.unlink()

    # This version's saved limit (up to 250 MiB). The previous gateway reads PREVIOUS_LIMIT_SETTING
    # and refuses to start when it exceeds its budget, so that key only ever holds a value it accepts:
    # the limit, at most UPLOAD_LIMIT_PREVIOUS (review finding 2, rollback).
    LIMIT_SETTING = "upload_limit_v2_bytes"
    PREVIOUS_LIMIT_SETTING = "upload_limit_bytes"
    # Set once the one-time raise of the previous 64 MiB limit has been considered (decision #210).
    RAISED_SETTING = "upload_limit_raised_250"

    def saved_limit(self):
        """The owner's saved limit as a string, or None. This version's key wins while the previous
        gateway's key still holds the value written beside it; if the previous gateway changed its
        key after a rollback, that later choice wins."""
        registry = self.gateway.registry
        current, previous = registry.setting(self.LIMIT_SETTING), registry.setting(self.PREVIOUS_LIMIT_SETTING)
        if current is not None and previous == str(min(int(current), UPLOAD_LIMIT_PREVIOUS)):
            return current
        return previous

    def save_limit(self, value):
        registry = self.gateway.registry
        registry.set_setting(self.LIMIT_SETTING, value)
        registry.set_setting(self.PREVIOUS_LIMIT_SETTING, min(value, UPLOAD_LIMIT_PREVIOUS))

    def raise_previous_limit(self, stored):
        """The saved limit after the one-time upgrade (spec #61 Limit and Configuration 3).

        A saved limit of exactly the old 64 MiB maximum and default becomes UPLOAD_LIMIT, with one
        log line; any other saved value is the owner's choice and stays. The check runs once per
        registry, so an owner who chooses 64 MiB afterwards keeps it across restarts.
        """
        registry = self.gateway.registry
        if registry.setting(self.RAISED_SETTING) is not None:
            return stored
        if stored == str(UPLOAD_LIMIT_PREVIOUS):
            raised = UPLOAD_LIMIT + STAGING_FLOOR <= self.capacity
            if raised:
                self.save_limit(UPLOAD_LIMIT)
                stored = str(UPLOAD_LIMIT)
            self.note({"event": "upload-limit-raised" if raised else "upload-limit-kept", "from_bytes": UPLOAD_LIMIT_PREVIOUS,
                       "to_bytes": UPLOAD_LIMIT if raised else UPLOAD_LIMIT_PREVIOUS, "staging_bytes": self.capacity})
        registry.set_setting(self.RAISED_SETTING, 1)
        return stored

    def note(self, record):
        """One line in the gateway's log: an event line on its stdout (journald in production, where
        Python logging is disabled), else a log record for a gateway built without events."""
        events = getattr(self.gateway, "events", None)
        if events is not None:
            events.emit({"time": iso(events.clock()), **record})
        elif record["event"] == "upload-limit-raised":
            log.info("Upload limit raised from %s to %s (decision #210)", size_label(record["from_bytes"]), size_label(record["to_bytes"]))
        elif record["event"] == "upload-limit-capped":
            log.warning("Upload limit %s applied: the staging budget (%s) cannot hold a %s upload",
                        size_label(record["applied_bytes"]), size_label(record["staging_bytes"]), size_label(record["saved_bytes"]))
        else:
            log.warning("Upload limit stays %s: the staging budget (%s) cannot hold a %s upload",
                        size_label(record["from_bytes"]), size_label(record["staging_bytes"]), size_label(UPLOAD_LIMIT))

    def set_limit(self, value):
        """Apply and persist a new per-request upload limit (spec #27).

        Requests that already started keep the limit they were admitted under; requests that
        start afterwards, and every DAV response's advertised limit, use the new one at once.
        """
        if type(value) is not int or value < UPLOAD_LIMIT_MIN:
            raise Rejection("Upload limit must be a whole number of bytes from %d MiB to %d MiB" % (UPLOAD_LIMIT_MIN // MIB, UPLOAD_LIMIT_MAX // MIB))
        if value > UPLOAD_LIMIT_MAX:
            raise Rejection("Above %d MiB needs chunked uploads (Feature #6)" % (UPLOAD_LIMIT_MAX // MIB))
        if value + STAGING_FLOOR > self.capacity:
            raise Rejection("Upload limit exceeds the staging budget")
        self.save_limit(value)
        self.limit = value
        return value

    def too_large(self, length, limit=None):
        """413 for a declared length over the limit, with the limit in a header and the body."""
        limit = self.limit if limit is None else limit
        message = "Upload is too large for this server (limit " + size_label(limit) + ")."
        return web.HTTPRequestEntityTooLarge(
            max_size=limit, actual_size=length, content_type="application/json",
            headers={UPLOAD_LIMIT_HEADER: str(limit), "Connection": "close"},
            text=json.dumps({"error": "transfer_limit", "message": message, "actual_bytes": length, "max_bytes": limit}))

    def reserve(self, length):
        """Admit an upload of `length` bytes against the staging budget, before its body is read.

        Synchronous: no other upload can be admitted between the budget check, the disk check and
        the reservation. The caller must release the returned amount on every exit path.
        """
        amount = length + STAGING_FLOOR
        if self.reserved + amount > self.capacity:
            raise web.HTTPServiceUnavailable(text="Upload staging is busy; retry later",
                                             headers={"Retry-After": str(STAGING_RETRY_AFTER)})
        if shutil.disk_usage(self.directory).free < amount:
            raise web.HTTPInsufficientStorage(text="Development staging capacity unavailable")
        self.reserved += amount
        return amount

    def release(self, amount):
        self.reserved -= amount

    async def receive(self, request, device, length):
        """Stream the body to a private staging file without the write lock (spec #61 Receive).

        Returns the file positioned at its start; the caller closes it. Any failure, including a
        disconnect, a length mismatch or cancellation, closes (and so deletes) the file first.
        """
        gateway = self.gateway
        staged = tempfile.TemporaryFile(prefix="stage-", dir=self.directory)
        self.receiving += 1
        try:
            if length:
                try:
                    os.posix_fallocate(staged.fileno(), 0, length)
                except OSError:
                    raise web.HTTPInsufficientStorage(text="Cannot reserve development upload staging") from None
            size = 0
            async for chunk in request.content.iter_chunked(16384):
                gateway.registry.admit(device["fingerprint"], device["certificate_id"])
                size += len(chunk)
                if size > length:
                    raise web.HTTPBadRequest(text="Upload exceeded declared length")
                if gateway.throttle:
                    await asyncio.sleep(gateway.throttle)
                staged.write(chunk)
            if size != length:
                raise web.HTTPBadRequest(text="Upload was incomplete")
            staged.seek(0)
            return staged
        except BaseException:
            staged.close()
            raise
        finally:
            self.receiving -= 1

    def ready_to_stage(self):
        """Admission of an upload's body (review finding 3). A `dispatched` fence while the write lock
        is held is a commit in flight, cleared when its backend answers: the upload stages its body
        and waits its turn, as writes did before (its commit re-checks `ready`). Without a holder the
        fence is an interrupted commit, and maintenance is maintenance: both still refuse."""
        if self.lock.locked() and self.gateway.registry.fence_state() == "dispatched":
            return
        self.ready()

    def ready(self):
        if not self.gateway.registry.mutation_ready():
            raise web.HTTPServiceUnavailable(text="Writes require scoped operator recovery")

    def register(self, task, device):
        self.tasks.add(task)
        self.owners[task] = device

    def finished(self, task):
        self.tasks.discard(task)
        self.owners.pop(task, None)
        self.dispatched.discard(task)
        if not task.cancelled():
            task.exception()

    def cancel_unsubmitted(self, device):
        tasks = [task for task, owner in self.owners.items() if owner == device and task not in self.dispatched]
        for task in tasks:
            task.cancel()
        return tasks

    async def current(self, device, relative):
        url = self.gateway.backend + backend_root(device["uid"]) + relative
        body = (b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
                b'<d:prop><d:getetag/><d:getlastmodified/><d:resourcetype/><oc:fileid/></d:prop></d:propfind>')
        async with self.gateway.session.request("PROPFIND", url, data=body, headers={"Depth": "0", "Content-Type": "application/xml", "Accept-Encoding": "identity"},
                                                auth=BasicAuth(device["uid"], device["token"]), allow_redirects=False) as response:
            if response.status == 404:
                return None
            if response.status != 207:
                raise web.HTTPBadGateway(text="Could not read authoritative resource version")
            root = SafeET.fromstring(await bounded_body(response), forbid_dtd=True)
            etag = root.findtext(".//{DAV:}getetag")
            if not etag or not CONCRETE_ETAG.fullmatch(etag):
                raise web.HTTPBadGateway(text="Resource version unavailable")
            return {"etag": etag, "collection": root.find(".//{DAV:}resourcetype/{DAV:}collection") is not None,
                    "fileid": file_id(root.findtext(".//{http://owncloud.org/ns}fileid")),
                    "modified": http_seconds(root.findtext(".//{DAV:}getlastmodified")),
                    "now": http_seconds(response.headers.get("Date"))}

    async def compare(self, request, device, relative, headers):
        current = await self.current(device, relative)
        if request.method in {"PUT", "MKCOL"} and current is None:
            if request.headers.get("If-None-Match") != "*" or "If-Match" in request.headers:
                raise web.HTTPPreconditionRequired(text="New resources require If-None-Match: *")
            return
        if request.method == "MKCOL":
            raise web.HTTPPreconditionFailed(text="Collection already exists")
        baseline = request.headers.get("If-Match", "")
        if not baseline:
            raise web.HTTPPreconditionRequired(text="Existing mutations require a concrete If-Match")
        if not CONCRETE_ETAG.fullmatch(baseline) or "If-None-Match" in request.headers:
            raise web.HTTPBadRequest(text="A single concrete resource version is required")
        if current is None or current["etag"] != baseline:
            raise web.HTTPPreconditionFailed(text="Resource changed")
        if request.method == "PUT" and current["collection"]:
            raise web.HTTPConflict(text="Cannot replace a collection with file bytes")
        if request.method == "MOVE" and request.headers.get("Overwrite") != "F":
            raise web.HTTPBadRequest(text="MOVE requires Overwrite: F")
        # Nextcloud rejects concrete collection If-Match. The comparison above is authoritative
        # under this one-worker lock, held through the backend's completed response.
        if current["collection"]:
            headers.pop("If-Match", None)
        return current

    async def check_file_move(self, request, device, source, destination, current):
        """Conditions selected in the picker, rechecked under the DAV mutation lock.
        The query also makes older gateways reject the operation before dispatch."""
        identity = file_id(request.query["fileId"])
        parent, name = split_leaf(destination)
        if (identity is None or current["collection"] or current["fileid"] != identity
                or split_leaf(source)[1] != name):
            raise web.HTTPPreconditionFailed(text="The selected file changed")
        if parent:
            folder = await self.current(device, parent)
            expected = file_id(request.query["parentId"])
            if expected is None or not folder or not folder["collection"] or folder["fileid"] != expected:
                raise web.HTTPPreconditionFailed(text="The destination folder changed")
        elif request.query["parentId"] != "root":
            raise web.HTTPPreconditionFailed(text="The destination folder changed")
        await self.gateway.sharing.check_move_boundary(device, unquote(source), unquote(destination))
        if "job" in request.query:
            job = self.gateway.registry.fetch_job(request.query["job"])
            if (not job or job["uid"] != device["uid"] or job["state"] != "done"
                    or job["file_id"] != identity):
                raise web.HTTPPreconditionFailed(text="This download is no longer available")

    async def siblings(self, device, parent):
        """Decoded names directly inside the encoded folder `parent`; empty when it is missing."""
        url = self.gateway.backend + backend_root(device["uid"]) + parent
        async with self.gateway.session.request("PROPFIND", url, data=SIBLINGS_PROPFIND,
                                                headers={"Depth": "1", "Content-Type": "application/xml", "Accept-Encoding": "identity"},
                                                auth=BasicAuth(device["uid"], device["token"]), allow_redirects=False) as response:
            if response.status == 404:
                return []
            if response.status != 207:
                raise web.HTTPBadGateway(text="Could not read the target folder")
            try:
                content = await bounded_body(response, SIBLING_XML)
            except ValueError:
                raise web.HTTPServiceUnavailable(text="Folder too large to check names") from None
        base = unquote(urlsplit(url).path)
        names = []
        for _, node in SafeET.iterparse(io.BytesIO(content), events=("end",), forbid_dtd=True):
            if node.tag == "{DAV:}href":
                path = unquote(urlsplit(node.text or "").path)
                rest = path[len(base):].rstrip("/") if path.startswith(base) else ""
                if rest and "/" not in rest:
                    names.append(rest)
            elif node.tag == "{DAV:}response":
                node.clear()
        return names

    @staticmethod
    def refused(target):
        """Why creating or renaming to the encoded relative path `target` is refused, or None.
        Gateway.dav refuses before queueing; Mutations.run checks again for every other caller."""
        return name_rule.cloud_check(split_leaf(target)[1])

    async def run(self, request, device, relative, headers, limit=None, destination=None):
        """`limit` is the upload limit in force when the request started (spec #27). `destination`
        is a MOVE's encoded relative target."""
        gateway = self.gateway
        limit = self.limit if limit is None else limit
        staged, reservation = None, 0
        try:
            if request.method == "PUT":
                # Admit and receive (spec #61): the body arrives without the write lock, so a long
                # upload never holds another device's writes. Nothing it does is visible until the
                # commit below, which takes the lock for the checks and the send to the backend.
                self.ready_to_stage()
                gateway.registry.admit(device["fingerprint"], device["certificate_id"])
                # The gateway refuses a missing or oversized length before queueing
                # (Gateway.dav); this repeats the check for any other caller.
                length = request.content_length
                if length is None:
                    raise web.HTTPLengthRequired(text="Declare upload Content-Length")
                if length > limit:
                    raise self.too_large(length, limit)
                reservation = self.reserve(length)
                staged = await self.receive(request, device, length)
            async with self.lock:
                self.ready()
                gateway.registry.admit(device["fingerprint"], device["certificate_id"])
                if request.method != "PUT" and request.can_read_body and await request.read():
                    raise web.HTTPBadRequest(text="This mutation does not accept a body")
                gateway.registry.admit(device["fingerprint"], device["certificate_id"])
                current = await self.compare(request, device, relative, headers)
                # Only a new name is checked (spec #49 Gateway); overwriting or deleting an existing
                # item, whatever its name, is never refused for its name.
                if request.method == "MOVE":
                    if destination is None:
                        # A caller that only forwarded the backend Destination (Gateway.dav passes it).
                        prefix = gateway.backend + backend_root(device["uid"])
                        target = headers.get("Destination", "")
                        if not target.startswith(prefix) or not target[len(prefix):]:
                            raise Rejection("MOVE destination must stay beneath the enrolled root")
                        destination = target[len(prefix):]
                    if "fileId" in request.query:
                        await self.check_file_move(request, device, relative, destination, current)
                    refused = self.refused(destination)
                elif request.method in {"PUT", "MKCOL"} and current is None:
                    refused = self.refused(relative)
                else:
                    refused = None
                if refused is not None:
                    return name_refusal(refused)
                if request.method == "PUT" and current is not None:
                    # Flag SC-103: a second write inside the previous write's second keeps the
                    # ETag, so readers of the first version never see the second and its stale
                    # If-Match still passes. Held under the lock: no other write can land between
                    # the version read above and this overwrite.
                    delay = settle_delay(current["modified"], current["now"])
                    if delay:
                        await self.sleep(delay)
                # Re-check after awaits: revoke/maintenance may have landed during staging/version read.
                self.ready()
                gateway.registry.admit(device["fingerprint"], device["certificate_id"])
                gateway.registry.mutation_begin(device["id"], relative)
                self.dispatched.add(asyncio.current_task())
                # No cancellation propagation from the request handler after this boundary. Timeout,
                # service crash or unknown result leaves the durable fence closed for operator recovery.
                url = gateway.backend + backend_root(device["uid"]) + relative
                timeout = {"timeout": BACKEND_UPLOAD_TIMEOUT} if staged is not None else {}
                async with gateway.session.request(request.method, url, data=staged, headers=headers,
                                                    auth=BasicAuth(device["uid"], device["token"]), allow_redirects=False,
                                                    **timeout) as response:
                    content = await bounded_body(response)
                    status = response.status
                    outgoing = {key: value for key, value in response.headers.items()
                                if key.lower() in {"content-type", "etag", "last-modified", "dav", "allow"}}
                    if "Location" in response.headers:
                        outgoing["Location"] = gateway_reference(response.headers["Location"], device["uid"], gateway.origin, gateway.backend)
                    if response.headers.get("Content-Encoding", "identity") != "identity":
                        raise ValueError("Unexpected backend encoding")
                    if status == 207:
                        content = rewrite_multistatus(content, device["uid"], gateway.origin, gateway.backend)
                    elif status >= 400 or (300 <= status < 400):
                        content = b""
                    # Receipt of the completed backend response establishes this operation finished.
                    gateway.registry.mutation_finish()
                    if request.method == "MOVE" and status in (201, 204) and current["fileid"]:
                        gateway.registry.fetch_moved(device["uid"], current["fileid"], unquote(destination))
                    if request.method == "PUT" and status == 201:
                        self.note_added(device["uid"], response.headers.get("OC-FileId"))
                    elif (request.method == "PUT" and status in (200, 204) and current
                          and response.headers.get("ETag") == current["etag"]):
                        # The bytes are written; only the version failed to move. Never silent.
                        self.unchanged_versions += 1
                        log.warning("Overwrite kept its previous ETag; other devices may not see this version")
                    elif request.method == "DELETE" and status in (200, 204) and current and current["fileid"]:
                        self.note_deleted(device["uid"], current["fileid"])
                    gateway.registry.admit(device["fingerprint"], device["certificate_id"])
                    outgoing["Cache-Control"] = "no-store"
                    return web.Response(status=status, headers=outgoing, body=content)
        finally:
            if staged is not None:
                staged.close()
            if reservation:
                self.release(reservation)

    def note_added(self, uid, header):
        """Record a new file's added time (decision #56). Never changes, delays or fails the
        upload response: a missing header or a failed write only leaves the file undated."""
        try:
            fileid = file_id(header, OC_FILE_ID)
            if fileid is None:
                raise ValueError("Created upload response has no usable OC-FileId")
            self.gateway.registry.record_added(uid, fileid)
        except Exception as error:  # noqa: BLE001 - recording is best effort by contract
            self.added_failures += 1
            log.warning("Added-time record skipped (%s)", type(error).__name__)

    def note_deleted(self, uid, fileid):
        try:
            self.gateway.registry.prune_added(uid, fileid)
        except Exception as error:  # noqa: BLE001 - a stale row is harmless; clients look up listed IDs only
            log.warning("Added-time prune skipped (%s)", type(error).__name__)

    async def operator_operation(self, device, path, operation):
        async with self.lock:
            self.ready()
            self.gateway.registry.mutation_begin(device, path)
            result = await operation()
            self.gateway.registry.mutation_finish()
            return result
