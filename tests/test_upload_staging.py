"""Spec #61: uploads up to 250 MiB are received outside the write lock under a staging budget.

Admit (413 / budget 503 before the body), receive (no lock, private staging file), commit (the
lock for the checks and the send), cleanup (every exit path releases the reservation and the
file; startup removes leftovers), and the one-time raise of a saved 64 MiB limit.
"""

import asyncio
from collections import defaultdict
import logging
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from services.access.mutations import STAGING_FLOOR, STAGING_RETRY_AFTER, Mutations
from services.access.protocol import UPLOAD_LIMIT, UPLOAD_LIMIT_MAX, UPLOAD_LIMIT_MIN, UPLOAD_LIMIT_PREVIOUS, Rejection
from services.access.registry import Registry
from services.access.server import Gateway, safe_errors

MIB = 1024 * 1024
LIMIT = 256 * 1024


def csr():
    key = ec.generate_private_key(ec.SECP256R1())
    request = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])).sign(key, hashes.SHA256())
    return request.public_bytes(serialization.Encoding.PEM).decode()


def enrolled(registry):
    invite = registry.invite("alice", "write")
    pending = registry.enroll(invite["code"], csr())
    registry.begin(pending["pairing_id"], pending["fingerprint"])
    registry.activate(pending["pairing_id"], pending["fingerprint"], "private", "1", "public", registry.clock() + 1000, "leaf")
    return registry.device(pending["device_id"])


class Backend:
    """Fake Nextcloud keeping file bytes by path: PROPFIND, PUT, MKCOL and DELETE."""

    def __init__(self):
        self.calls, self.files, self.put_status = [], {}, None

    def request(self, method, url, data=None, headers=None, **kwargs):
        path = url.split("/anj-cloud/", 1)[1]
        self.calls.append((method, path))
        backend, status, body, out = self, 200, b"", {}
        if method == "PROPFIND":
            if path in self.files:
                status = 207
                body = (b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>/remote.php/dav/files/alice/anj-cloud/'
                        + path.encode() + b'</d:href><d:propstat><d:prop><d:getetag>"v%d"</d:getetag><d:resourcetype/>'
                        b'</d:prop></d:propstat></d:response></d:multistatus>' % len(self.files[path]))
            else:
                status = 404
        elif method == "PUT":
            status = self.put_status or (204 if path in self.files else 201)
            out = {"ETag": '"v1"', "OC-FileId": "00000042ocfixture"}
        elif method == "MKCOL":
            status = 201
        elif method == "DELETE":
            status = 204

        class Response:
            headers = out

            async def __aenter__(self):
                self.status = status
                if method == "PUT" and status < 300:
                    backend.files[path] = data.read()
                elif method == "MKCOL":
                    backend.files[path] = b""
                elif method == "DELETE":
                    backend.files.pop(path, None)
                return self

            async def __aexit__(self, *args):
                pass

            class content:
                @staticmethod
                async def iter_chunked(size):
                    if body:
                        yield body

        return Response()

    def puts(self):
        return [path for method, path in self.calls if method == "PUT"]


class StagingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.registry = Registry(self.temporary.name)
        self.device = enrolled(self.registry)
        gateway = Gateway.__new__(Gateway)
        gateway.registry, gateway.backend, gateway.origin = self.registry, "http://backend.invalid", "https://127.0.0.1:8834"
        gateway.active, gateway.transports, gateway.throttle = defaultdict(set), defaultdict(set), 0
        with patch.dict(os.environ, {"ANJ_MAX_TRANSFER_BYTES": str(LIMIT)}):
            gateway.mutations = Mutations(gateway)
        gateway.session = self.backend = Backend()
        gateway.identity = lambda request: self.device
        self.gateway, self.mutations = gateway, gateway.mutations
        app = web.Application(middlewares=[safe_errors])
        app.router.add_route("*", "/dav/{path:.*}", gateway.dav)
        app.on_response_prepare.append(gateway.advertise_limit)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = TestClient(self.server)

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()
        self.registry.db.close()
        self.temporary.cleanup()

    def assert_released(self):
        self.assertEqual((0, 0), (self.mutations.receiving, self.mutations.reserved))
        self.assertEqual([], list(self.mutations.directory.iterdir()))
        self.assertFalse(self.mutations.lock.locked())

    async def until(self, predicate, message):
        for _ in range(500):
            if predicate():
                return
            await asyncio.sleep(0.01)
        self.fail(message)

    def held_upload(self, path, payload, headers=None):
        """A PUT whose body stops after its first 16 KiB until the returned event is set."""
        release = asyncio.Event()

        async def body():
            yield payload[:16384]
            await release.wait()
            yield payload[16384:]
        put = asyncio.create_task(self.client.put("/dav/" + path, data=body(), headers={
            "If-None-Match": "*", "Content-Length": str(len(payload)), **(headers or {})}))
        return put, release

    async def raw_put(self, path, length, body=b""):
        """Headers (and optionally part of a body) on a raw socket; the response and EOF, if any."""
        reader, writer = await asyncio.open_connection(self.server.host, self.server.port)
        try:
            writer.write(("PUT /dav/%s HTTP/1.1\r\nHost: fixture\r\nIf-None-Match: *\r\nContent-Length: %d\r\n\r\n"
                          % (path, length)).encode() + body)
            await writer.drain()
            return await asyncio.wait_for(reader.read(), timeout=5)
        finally:
            writer.close()

    # Receive -------------------------------------------------------------------------------

    async def test_a_receiving_upload_holds_no_lock_and_other_writes_complete(self):
        payload = os.urandom(LIMIT)
        put, release = self.held_upload("Documents/slow.bin", payload)
        await self.until(lambda: self.mutations.receiving == 1, "the upload is receiving")
        self.assertFalse(self.mutations.lock.locked(), "the body arrives without the write lock")
        self.assertEqual(LIMIT + STAGING_FLOOR, self.mutations.reserved)
        for method, path, headers in (("MKCOL", "Documents/", {"If-None-Match": "*"}),
                                      ("PUT", "Documents/small.txt", {"If-None-Match": "*"})):
            response = await asyncio.wait_for(self.client.request(method, "/dav/" + path, data=b"x" if method == "PUT" else None,
                                                                  headers=headers), 5)
            self.assertEqual(201, response.status, method)
        self.assertFalse(put.done(), "the slow upload is still sending")
        self.assertNotIn("Documents/slow.bin", self.backend.files, "nothing lands before the commit")
        release.set()
        response = await put
        self.assertEqual(201, response.status)
        self.assertEqual(payload, self.backend.files["Documents/slow.bin"])
        self.assert_released()

    async def test_a_child_received_before_its_folder_lands_after_the_folder_commit(self):
        payload = os.urandom(64 * 1024)
        put, release = self.held_upload("Fresh/child.bin", payload)
        await self.until(lambda: self.mutations.receiving == 1, "the child is receiving")
        self.assertEqual(201, (await self.client.request("MKCOL", "/dav/Fresh/", headers={"If-None-Match": "*"})).status)
        release.set()
        self.assertEqual(201, (await put).status)
        order = [call for call in self.backend.calls if call[0] in {"MKCOL", "PUT"}]
        self.assertEqual([("MKCOL", "Fresh/"), ("PUT", "Fresh/child.bin")], order)
        self.assert_released()

    # Commit ----------------------------------------------------------------------------------

    async def test_a_received_upload_waits_for_the_lock_to_commit(self):
        payload = os.urandom(32 * 1024)
        await self.mutations.lock.acquire()
        try:
            put = asyncio.create_task(self.client.put("/dav/Documents/queued.bin", data=payload, headers={"If-None-Match": "*"}))
            await self.until(lambda: self.mutations.tasks and self.mutations.receiving == 0 and self.mutations.reserved,
                             "the body is received and waits for the commit")
            await asyncio.sleep(0.05)
            self.assertFalse(put.done())
            self.assertEqual([], self.backend.calls, "no check or send before the lock")
            self.assertEqual([], list(self.mutations.directory.iterdir()), "the staged file has no name to read")
        finally:
            self.mutations.lock.release()
        self.assertEqual(201, (await put).status)
        self.assertEqual(["PROPFIND", "PUT"], [method for method, _ in self.backend.calls])
        self.assert_released()

    async def test_racing_creates_of_one_path_first_commit_wins_and_the_other_is_refused(self):
        first, second = os.urandom(LIMIT), os.urandom(LIMIT)
        slow, release_slow = self.held_upload("Documents/race.bin", first)
        await self.until(lambda: self.mutations.receiving == 1, "the first upload is receiving")
        fast = await self.client.put("/dav/Documents/race.bin", data=second, headers={"If-None-Match": "*"})
        self.assertEqual(201, fast.status, "the upload that finished sending commits first")
        release_slow.set()
        late = await slow
        self.assertEqual(428, late.status, "the existing version check refuses the create that commits second")
        self.assertEqual(second, self.backend.files["Documents/race.bin"])
        self.assertEqual(["Documents/race.bin"], self.backend.puts())
        self.assert_released()

    async def test_a_stale_overwrite_after_receiving_is_refused_by_the_version_check(self):
        self.backend.files["Documents/doc.bin"] = b"v"  # PROPFIND reports "v1"
        response = await self.client.put("/dav/Documents/doc.bin", data=b"new", headers={"If-Match": '"v9"'})
        self.assertEqual(412, response.status)
        self.assertEqual([], self.backend.puts())
        self.assert_released()

    # Admit and budget ----------------------------------------------------------------------

    async def test_the_budget_counts_every_upload_in_progress_and_refuses_with_retry_after(self):
        self.mutations.capacity = LIMIT + STAGING_FLOOR      # room for one upload at the limit
        payload = os.urandom(LIMIT)
        put, release = self.held_upload("Documents/one.bin", payload)
        await self.until(lambda: self.mutations.receiving == 1, "the first upload is receiving")
        raw = await self.raw_put("Documents/two.bin", LIMIT)    # headers only: no body was sent
        head = raw.partition(b"\r\n\r\n")[0].decode().lower()
        self.assertTrue(head.startswith("http/1.1 503 "), head[:40])
        self.assertIn("retry-after: %d" % STAGING_RETRY_AFTER, head)
        self.assertIn("connection: close", head)
        self.assertEqual(LIMIT + STAGING_FLOOR, self.mutations.reserved, "the refusal reserved nothing")
        release.set()
        self.assertEqual(201, (await put).status)
        self.assert_released()
        retry = await self.client.put("/dav/Documents/two.bin", data=payload, headers={"If-None-Match": "*"})
        self.assertEqual(201, retry.status, "the refused upload succeeds once the budget has room")
        self.assertEqual(["Documents/one.bin", "Documents/two.bin"], self.backend.puts())
        self.assert_released()

    async def test_smaller_uploads_share_the_budget(self):
        self.mutations.capacity = 2 * (LIMIT // 2 + STAGING_FLOOR)
        first, release_first = self.held_upload("a.bin", os.urandom(LIMIT // 2))
        second, release_second = self.held_upload("b.bin", os.urandom(LIMIT // 2))
        await self.until(lambda: self.mutations.receiving == 2, "both uploads are receiving")
        self.assertEqual(self.mutations.capacity, self.mutations.reserved)
        third = await self.client.put("/dav/c.bin", data=b"x", headers={"If-None-Match": "*"})
        self.assertEqual((503, str(STAGING_RETRY_AFTER)), (third.status, third.headers.get("Retry-After")))
        release_first.set()
        release_second.set()
        self.assertEqual([201, 201], [(await first).status, (await second).status])
        self.assert_released()

    async def test_an_oversized_or_unsized_put_reserves_nothing(self):
        raw = await self.raw_put("Documents/large.bin", LIMIT + 1)
        self.assertTrue(raw.startswith(b"HTTP/1.1 413 "), raw[:40])
        request = SimpleNamespace(method="PUT", content_length=None)
        with self.assertRaises(web.HTTPLengthRequired):
            await self.mutations.run(request, self.device, "Documents/unsized.bin", {})
        self.assertEqual([], self.backend.calls)
        self.assert_released()

    async def test_an_upload_is_admitted_only_while_writes_are_open(self):
        self.registry.maintenance()
        response = await self.client.put("/dav/Documents/fenced.bin", data=b"x" * 1024, headers={"If-None-Match": "*"})
        self.assertEqual(503, response.status)
        self.assertEqual([], self.backend.calls)
        self.assert_released()

    async def test_an_upload_during_another_commit_stages_and_waits_its_turn(self):
        # Review finding 3: the `dispatched` fence of a commit in flight is not a recovery state.
        await self.mutations.lock.acquire()
        self.registry.mutation_begin(self.device["id"], "Documents/large.bin")     # a commit in flight
        try:
            payload = os.urandom(4096)
            put = asyncio.create_task(self.client.put("/dav/Documents/small.bin", data=payload, headers={"If-None-Match": "*"}))
            await self.until(lambda: self.mutations.tasks and self.mutations.receiving == 0 and self.mutations.reserved,
                             "the second upload is admitted and received while the first commits")
            await asyncio.sleep(0.05)
            self.assertFalse(put.done(), "it waits for its turn to commit")
        finally:
            self.registry.mutation_finish()
            self.mutations.lock.release()
        self.assertEqual(201, (await put).status)
        self.assertEqual(payload, self.backend.files["Documents/small.bin"])
        self.assert_released()

    async def test_an_interrupted_commit_still_refuses_uploads_for_recovery(self):
        self.registry.mutation_begin(self.device["id"], "Documents/lost.bin")      # no holder: interrupted
        raw = await self.raw_put("Documents/after.bin", 4096)
        self.assertTrue(raw.startswith(b"HTTP/1.1 503 "), raw[:40])
        self.assertIn(b"Writes require scoped operator recovery", raw)
        self.assertEqual([], self.backend.calls)
        self.assert_released()

    # Cleanup on every exit path ---------------------------------------------------------------

    async def test_a_disconnect_mid_body_deletes_the_file_and_releases_the_reservation(self):
        raw = asyncio.create_task(self.raw_put("Documents/cut.bin", LIMIT, os.urandom(LIMIT // 4)))
        await self.until(lambda: self.mutations.receiving == 1, "the upload is receiving")
        raw.cancel()                                             # closes the socket mid-body
        await asyncio.gather(raw, return_exceptions=True)
        await self.until(lambda: not self.mutations.tasks, "the cut-off upload ends")
        self.assertEqual([], self.backend.calls)
        self.assert_released()

    async def test_a_body_shorter_or_longer_than_declared_releases_everything(self):
        class Content:
            def __init__(self, chunks):
                self.chunks = chunks

            async def iter_chunked(self, size):
                for chunk in self.chunks:
                    yield chunk
        for chunks, text in (([b"x" * 1024], "Upload was incomplete"), ([b"x" * 4096, b"x"], "Upload exceeded declared length")):
            with self.subTest(text=text):
                request = SimpleNamespace(method="PUT", content_length=4096, content=Content(chunks), headers={"If-None-Match": "*"})
                with self.assertRaises(web.HTTPBadRequest) as caught:
                    await self.mutations.run(request, self.device, "Documents/lying.bin", {})
                self.assertEqual(text, caught.exception.text)
                self.assertEqual([], self.backend.calls)
                self.assert_released()

    async def test_a_backend_refusal_and_a_backend_error_release_everything(self):
        self.backend.put_status = 507
        response = await self.client.put("/dav/Documents/full.bin", data=b"x" * 4096, headers={"If-None-Match": "*"})
        self.assertEqual(507, response.status)
        self.assert_released()
        self.backend.put_status = None
        original = self.backend.request

        def broken(method, url, **kwargs):
            if method == "PUT":
                raise ConnectionResetError("backend went away")
            return original(method, url, **kwargs)
        self.backend.request = broken
        response = await self.client.put("/dav/Documents/lost.bin", data=b"x" * 4096, headers={"If-None-Match": "*"})
        self.assertEqual(503, response.status)
        self.assertEqual((0, 0), (self.mutations.receiving, self.mutations.reserved))
        self.assertEqual([], list(self.mutations.directory.iterdir()))
        # An unknown backend result keeps the write fence closed for operator recovery (unchanged).
        self.assertFalse(self.registry.mutation_ready())

    async def test_cancellation_while_receiving_releases_everything(self):
        payload = os.urandom(LIMIT)
        put, release = self.held_upload("Documents/revoked.bin", payload)
        await self.until(lambda: self.mutations.receiving == 1, "the upload is receiving")
        self.registry.disable(self.device["id"])
        cancelled = self.mutations.cancel_unsubmitted(self.device["id"])
        self.assertEqual(1, len(cancelled))
        await asyncio.gather(*cancelled, return_exceptions=True)
        release.set()
        await asyncio.gather(put, return_exceptions=True)
        self.assertEqual([], self.backend.calls)
        self.assert_released()


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.registry = Registry(self.temporary.name)
        self.gateway = SimpleNamespace(registry=self.registry, throttle=0)

    def tearDown(self):
        self.registry.db.close()
        self.temporary.cleanup()

    def start(self, environment=None):
        with patch.dict(os.environ, environment or {}, clear=True):
            return Mutations(self.gateway)

    def test_defaults_hold_two_uploads_at_the_limit(self):
        mutations = self.start()
        self.assertEqual((250 * MIB, 600 * MIB), (mutations.limit, mutations.capacity))
        self.assertEqual(UPLOAD_LIMIT_MAX, UPLOAD_LIMIT)
        self.assertLessEqual(2 * (UPLOAD_LIMIT + STAGING_FLOOR), mutations.capacity)

    def test_a_budget_that_cannot_hold_one_upload_at_the_limit_serves_the_largest_limit_it_holds(self):
        environment = {"ANJ_MAX_TRANSFER_BYTES": str(250 * MIB)}
        self.assertEqual(250 * MIB - STAGING_FLOOR, self.start({**environment, "ANJ_STAGING_BYTES": str(250 * MIB)}).limit)
        self.assertEqual(250 * MIB, self.start({**environment, "ANJ_STAGING_BYTES": str(250 * MIB + STAGING_FLOOR)}).limit)

    def test_startup_removes_leftover_staging_files(self):
        directory = self.start().directory
        leftover = directory / "stage-leftover"
        leftover.write_bytes(b"partial upload")
        other = directory / "keep.json"
        other.write_bytes(b"{}")
        mutations = self.start()
        self.assertFalse(leftover.exists())
        self.assertTrue(other.exists(), "only staging files are swept")
        self.assertEqual((0, 0), (mutations.reserved, mutations.receiving))

    def test_a_saved_64_mib_limit_is_raised_once_with_one_log_line(self):
        self.registry.set_setting(Mutations.PREVIOUS_LIMIT_SETTING, UPLOAD_LIMIT_PREVIOUS)
        with self.assertLogs("services.access.mutations", logging.INFO) as logs:
            self.assertEqual(250 * MIB, self.start().limit)
        self.assertEqual(["INFO:services.access.mutations:Upload limit raised from 64 MB to 250 MB (decision #210)"], logs.output)
        self.assertEqual(str(250 * MIB), self.registry.setting(Mutations.LIMIT_SETTING))
        self.assertEqual(str(64 * MIB), self.registry.setting(Mutations.PREVIOUS_LIMIT_SETTING), "what the previous gateway reads")
        # The owner may choose 64 MiB again afterwards; that choice stays across restarts.
        self.start().set_limit(UPLOAD_LIMIT_PREVIOUS)
        with self.assertNoLogs("services.access.mutations", logging.INFO):
            self.assertEqual(64 * MIB, self.start().limit)

    def test_the_raise_is_one_event_line_on_the_gateway_log(self):
        records = []
        self.gateway.events = SimpleNamespace(emit=records.append, clock=lambda: 0)
        self.registry.set_setting(Mutations.PREVIOUS_LIMIT_SETTING, UPLOAD_LIMIT_PREVIOUS)
        self.assertEqual(250 * MIB, self.start().limit)
        self.assertEqual([{"time": "1970-01-01T00:00:00.000Z", "event": "upload-limit-raised", "from_bytes": 64 * MIB,
                           "to_bytes": 250 * MIB, "staging_bytes": 600 * MIB}], records)
        self.start()
        self.assertEqual(1, len(records), "once")

    def test_any_other_saved_limit_stays(self):
        self.registry.set_setting(Mutations.PREVIOUS_LIMIT_SETTING, 32 * MIB)
        with self.assertNoLogs("services.access.mutations", logging.INFO):
            self.assertEqual(32 * MIB, self.start({"ANJ_MAX_TRANSFER_BYTES": str(250 * MIB)}).limit)
        self.assertEqual(str(32 * MIB), self.registry.setting(Mutations.PREVIOUS_LIMIT_SETTING))
        self.registry.set_setting(Mutations.PREVIOUS_LIMIT_SETTING, UPLOAD_LIMIT_PREVIOUS)
        self.assertEqual(64 * MIB, self.start().limit, "the raise is considered once per registry")

    def test_a_fresh_install_starts_at_250_mib(self):
        self.assertIsNone(self.registry.setting(Mutations.LIMIT_SETTING))
        self.assertEqual(250 * MIB, self.start().limit)
        self.assertIsNone(self.registry.setting(Mutations.LIMIT_SETTING), "the default is not written as a choice")
        self.assertIsNone(self.registry.setting(Mutations.PREVIOUS_LIMIT_SETTING))

    def test_a_staging_budget_too_small_for_250_mib_keeps_64_mib(self):
        self.registry.set_setting(Mutations.PREVIOUS_LIMIT_SETTING, UPLOAD_LIMIT_PREVIOUS)
        with self.assertLogs("services.access.mutations", logging.WARNING) as logs:
            mutations = self.start({"ANJ_STAGING_BYTES": str(128 * MIB)})
        self.assertEqual(64 * MIB, mutations.limit)
        self.assertEqual(1, len(logs.output))
        self.assertIn("staging budget", logs.output[0])


# The registry key the previous gateway (origin/main 20c86586) reads its limit from.
PREVIOUS_KEY = "upload_limit_bytes"


def previous_gateway_starts(registry, environment):
    """The previous gateway's startup validation, transcribed from 20c86586
    services/access/mutations.py:115-120 (UPLOAD_LIMIT was 64 MiB, the budget default 128 MiB).
    Returns the limit it would serve; raises ValueError where it would refuse to start."""
    stored = registry.setting(PREVIOUS_KEY)
    limit = int(stored) if stored is not None else int(environment.get("ANJ_MAX_TRANSFER_BYTES", 64 * MIB))
    capacity = int(environment.get("ANJ_STAGING_BYTES", 128 * MIB))
    if limit <= 0 or capacity < limit:
        raise ValueError("Invalid development staging budget")
    return limit


class UpgradeAndRollbackTests(unittest.TestCase):
    """Review findings 1 and 2: a configuration that started the previous gateway starts this one,
    and the previous gateway starts against a registry this one has used."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.registry = Registry(self.temporary.name)
        self.records = []
        self.gateway = SimpleNamespace(registry=self.registry, throttle=0,
                                       events=SimpleNamespace(emit=self.records.append, clock=lambda: 0))

    def tearDown(self):
        self.registry.db.close()
        self.temporary.cleanup()

    def start(self, environment=None):
        with patch.dict(os.environ, environment or {}, clear=True):
            return Mutations(self.gateway)

    def events(self):
        return [{key: value for key, value in record.items() if key != "time"} for record in self.records]

    def test_an_80_mib_budget_that_started_the_previous_gateway_starts_at_the_largest_limit_it_holds(self):
        budget = {"ANJ_STAGING_BYTES": str(80 * MIB)}
        self.registry.set_setting(PREVIOUS_KEY, 64 * MIB)
        self.assertEqual(64 * MIB, previous_gateway_starts(self.registry, budget))
        mutations = self.start(budget)
        self.assertEqual(80 * MIB - STAGING_FLOOR, mutations.limit, "budget - 32 MiB is applied and advertised")
        self.assertEqual([{"event": "upload-limit-kept", "from_bytes": 64 * MIB, "to_bytes": 64 * MIB, "staging_bytes": 80 * MIB},
                          {"event": "upload-limit-capped", "saved_bytes": 64 * MIB, "applied_bytes": 48 * MIB,
                           "staging_bytes": 80 * MIB}], self.events())
        self.assertEqual(str(64 * MIB), self.registry.setting(PREVIOUS_KEY), "the owner's saved value is not rewritten")
        self.records.clear()
        self.assertEqual(48 * MIB, self.start(budget).limit)
        self.assertEqual(["upload-limit-capped"], [record["event"] for record in self.events()], "one line per start")
        # Setting a limit above what the budget holds is still refused.
        with self.assertRaises(Rejection):
            mutations.set_limit(49 * MIB)
        self.assertEqual(48 * MIB, mutations.set_limit(48 * MIB))

    def test_an_environment_limit_above_the_budget_is_capped_too(self):
        mutations = self.start({"ANJ_STAGING_BYTES": str(128 * MIB)})        # an old explicit budget, new default limit
        self.assertEqual(96 * MIB, mutations.limit)
        self.assertEqual([{"event": "upload-limit-capped", "saved_bytes": 250 * MIB, "applied_bytes": 96 * MIB,
                           "staging_bytes": 128 * MIB}], self.events())

    def test_only_a_budget_below_the_minimum_limit_plus_the_floor_refuses_to_start(self):
        self.start({"ANJ_STAGING_BYTES": str(UPLOAD_LIMIT_MIN + STAGING_FLOOR)})
        with self.assertRaises(ValueError) as caught:
            self.start({"ANJ_STAGING_BYTES": str(UPLOAD_LIMIT_MIN + STAGING_FLOOR - 1)})
        self.assertIn("ANJ_STAGING_BYTES", str(caught.exception))
        self.assertIn(str(UPLOAD_LIMIT_MIN + STAGING_FLOOR), str(caught.exception))

    def test_the_previous_gateway_starts_after_the_one_time_raise(self):
        self.registry.set_setting(PREVIOUS_KEY, 64 * MIB)
        self.assertEqual(250 * MIB, self.start().limit)
        # Rolled back with its own default configuration (128 MiB budget) or the old production one.
        for environment in ({}, {"ANJ_MAX_TRANSFER_BYTES": str(64 * MIB), "ANJ_STAGING_BYTES": str(128 * MIB)}):
            self.assertEqual(64 * MIB, previous_gateway_starts(self.registry, environment))
        self.assertEqual(250 * MIB, self.start().limit, "forward again: still 250 MiB, no second raise")
        self.assertEqual(["upload-limit-raised"], [record["event"] for record in self.events()])

    def test_the_previous_gateway_starts_after_the_owner_sets_any_limit(self):
        mutations = self.start()
        for value, previous in ((250 * MIB, 64 * MIB), (100 * MIB, 64 * MIB), (64 * MIB, 64 * MIB), (32 * MIB, 32 * MIB)):
            with self.subTest(value=value):
                mutations.set_limit(value)
                self.assertEqual(previous, previous_gateway_starts(self.registry, {}))
                self.assertEqual(value, self.start().limit, "this version keeps the owner's value")

    def test_a_limit_the_previous_gateway_changed_after_a_rollback_wins_going_forward(self):
        self.start().set_limit(200 * MIB)
        self.registry.set_setting(PREVIOUS_KEY, 16 * MIB)                    # the owner, on the previous version
        self.assertEqual(16 * MIB, self.start().limit)
        self.assertEqual(16 * MIB, previous_gateway_starts(self.registry, {}))

    def test_an_owner_who_picks_64_mib_after_the_raise_keeps_it(self):
        self.registry.set_setting(PREVIOUS_KEY, 64 * MIB)
        self.start().set_limit(64 * MIB)
        self.assertEqual(64 * MIB, self.start().limit)
        self.assertEqual(["upload-limit-raised"], [record["event"] for record in self.events()])


if __name__ == "__main__":
    unittest.main()
