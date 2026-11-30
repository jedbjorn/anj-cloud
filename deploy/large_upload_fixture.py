"""Uploads up to 250 MB on a review stack (spec #61 acceptance rows 1-6 and 8).

    deploy/.local/access-venv/bin/python -m deploy.large_upload_fixture --project anj-cloud-review-<tag> \
        --port <port> --evidence <dir> [--scratch <dir>] [--case row1,row2,row3,row4,row5,row6,row8]

Pairs two synthetic devices for the first fixture user. Random source files are written to the scratch directory
(default: <evidence>/scratch, on disk rather than a RAM-backed /tmp) and removed at the end, with every fixture
file on the server; the devices are revoked. Linux client claims run tool/large_upload_fixture.dart: a real
sync engine with its own disposable profile and root. Each case writes <case>.json to the evidence directory.

    row1  a 249 MiB file syncs from a Linux client, the cloud holds identical bytes, a second profile downloads it
    row2  a 251 MiB PUT is refused 413 before its body; the client row says too large (limit 250 MB); no staging
    row3  device A sends 200 MiB at about 2 MiB/s; device B's MKCOL, PUT, MOVE and DELETE each finish within 5 s
    row4  a budget for one upload: the second gets 503 Retry-After, a killed upload releases everything, the
          retry succeeds, and a restart removes a leftover staging file (the gateway is recreated twice)
    row5  a saved 64 MiB limit becomes 250 MiB with one event line, 32 MiB stays; the console takes 250, not 251
    row6  a 100 MiB file held under a 64 MiB limit uploads by itself after the console raises the limit to 250
    row8  the time from the end of a 249 MiB body to the response, against the client's wait for that size

Prints PASS lines or raises; no credential or code is printed.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import sys
import time

import aiohttp
from yarl import URL

from deploy.access_fixture import pair, reopen
from deploy.access_operator import Operator
from deploy.dev import FIXTURE_USERS, Stack, private_directory
from deploy.name_fixture import CLIENT, FLUTTER, href

MIB = 1024 * 1024
LIMIT = 250 * MIB
FLOOR = 32 * MIB
CASES = ("row1", "row2", "row3", "row4", "row5", "row6", "row8")
TRANSFER = aiohttp.ClientTimeout(total=1800, sock_read=600)


def client_wait(size):
    """The client's response wait after an upload body (spec #61 Client 1; dav_api.uploadResponseTimeout)."""
    return min(30 + -(-size // (4 * MIB)), 180)


def random_file(path, size):
    with open(path, "wb") as target:
        left = size
        while left:
            chunk = os.urandom(min(left, 4 * MIB))
            target.write(chunk)
            left -= len(chunk)
    return sha256(path)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(4 * MIB), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Fixture:
    def __init__(self, stack, run, scratch):
        self.stack, self.run, self.scratch = stack, run, scratch
        self.operator = Operator(stack)
        self.nonce = secrets.token_hex(4)
        self.folder = "Music/f30-" + self.nonce
        self.cloud_folder = "Documents/f30-" + self.nonce
        self.clients = stack.local / "operator/clients" / ("large-" + self.nonce)
        self.devices = []

    # Helpers ------------------------------------------------------------------------------------

    def activity(self):
        return self.operator.call("activity")

    def staging(self):
        """Names in the staging directory, the gateway's open staging files and the disk's free bytes."""
        code = ("import glob,json,os\nd='/var/lib/anj/uploads'\nopen_=[]\n"
                "for p in glob.glob('/proc/[0-9]*/fd/*'):\n"
                " try:\n  t=os.readlink(p)\n except OSError:\n  continue\n"
                " if t.startswith(d+'/'):\n  open_.append(t)\n"
                "s=os.statvfs(d)\nprint(json.dumps({'files':sorted(os.listdir(d)),'open':open_,'free':s.f_bavail*s.f_frsize}))")
        return json.loads(self.stack.compose("exec", "-T", "access", "python", "-c", code))

    async def settle(self, what):
        for _ in range(200):
            state = await asyncio.to_thread(self.activity)
            if state["mutations"] == 0 and state["staging_reserved_bytes"] == 0 and state["uploads_receiving"] == 0:
                return state
            await asyncio.sleep(0.1)
        raise RuntimeError(what + ": the gateway still holds an upload")

    async def wait_receiving(self, count=1):
        for _ in range(600):
            state = await asyncio.to_thread(self.activity)
            if state["uploads_receiving"] >= count:
                return state
            await asyncio.sleep(0.05)
        raise RuntimeError("No upload started receiving")

    async def server_hash(self, actor, relative):
        digest = hashlib.sha256()
        async with actor.session.get(URL(self.stack.origin + href(relative), encoded=True), timeout=TRANSFER) as response:
            if response.status != 200:
                raise RuntimeError(f"Server copy unavailable: HTTP {response.status}")
            async for chunk in response.content.iter_chunked(4 * MIB):
                digest.update(chunk)
        return digest.hexdigest()

    async def remove(self, actor, relative):
        try:
            etag = await actor.etag(relative)
            await actor.request("DELETE", href(relative), headers={"If-Match": etag}, expected=(204,))
        except RuntimeError:
            pass  # Never uploaded, or already gone.

    async def put_file(self, actor, relative, source, rate=None, progress=None, chunk=64 * 1024):
        """PUT `source` as one streamed body, at most `rate` bytes/s; returns (status, headers, timings)."""
        progress = progress if progress is not None else {}
        size = source.stat().st_size

        async def body():
            started, sent = time.monotonic(), 0
            with open(source, "rb") as data:
                while block := data.read(chunk):
                    yield block
                    sent += len(block)
                    progress["sent"] = sent
                    if rate:
                        ahead = sent / rate - (time.monotonic() - started)
                        if ahead > 0:
                            await asyncio.sleep(ahead)
            progress["body_end"] = time.monotonic()
        progress["start"] = time.monotonic()
        async with actor.session.put(URL(self.stack.origin + href(relative), encoded=True), data=body(), timeout=TRANSFER,
                                     headers={"If-None-Match": "*", "Content-Length": str(size)}) as response:
            progress["response"] = time.monotonic()
            await response.read()
            return response.status, dict(response.headers), progress

    async def raw_put(self, actor, relative, length, send=0):
        """Headers for a `length`-byte PUT, then up to `send` body bytes while the answer is read."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.stack.port, ssl=actor.context(),
                                                       server_hostname="127.0.0.1")
        sent, started = 0, time.monotonic()
        try:
            writer.write((f"PUT {href(relative)} HTTP/1.1\r\nHost: 127.0.0.1:{self.stack.port}\r\nIf-None-Match: *\r\n"
                          f"Content-Length: {length}\r\n\r\n").encode())
            await writer.drain()
            received = bytearray()

            async def collect():
                # Chunk by chunk: what arrived stays when the closed connection breaks the stream.
                try:
                    while chunk := await reader.read(65536):
                        received.extend(chunk)
                except (ConnectionError, ssl.SSLError):
                    pass
            answer = asyncio.ensure_future(collect())
            block = os.urandom(256 * 1024)
            while sent < send and not answer.done():
                try:
                    writer.write(block)
                    await asyncio.wait_for(writer.drain(), timeout=5)
                    sent += len(block)
                except (ConnectionError, asyncio.TimeoutError, ssl.SSLError):
                    break
            await asyncio.wait_for(answer, timeout=15)
            raw = bytes(received)
        finally:
            writer.close()
        head = raw.partition(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
        headers = {name.lower(): value for name, _, value in (line.partition(": ") for line in head[1:])}
        return {"status_line": head[0], "headers": headers, "body_bytes_sent": sent,
                "answered_s": round(time.monotonic() - started, 3), "body": raw.partition(b"\r\n\r\n")[2].decode()[:400]}

    def client(self, mode, device, path, **extra):
        """Run the Dart sync-engine fixture once with a fresh profile and root; returns its claims."""
        name = f"{mode}-{secrets.token_hex(3)}"
        config = self.clients / (name + ".json")
        config.write_text(json.dumps({
            "mode": mode, "origin": self.stack.origin, "ca": str(self.stack.local / "operator/issuer.crt"),
            "certificate": str(device.directory / "device.crt"), "key": str(device.directory / "device.key"),
            "work": str(self.scratch / ("client-" + name)), "path": path, **extra}))
        config.chmod(0o600)
        return config

    async def run_client(self, config, on_ready=None):
        process = await asyncio.create_subprocess_exec(
            str(FLUTTER / "bin/dart"), "run", "tool/large_upload_fixture.dart", str(config), cwd=CLIENT,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "ANJ_ROOTFS_LIBRARY": str(CLIENT / ".dart_tool/libanj_rootfs.so")})
        lines = []

        async def read_out():
            async for line in process.stdout:
                text = line.decode().strip()
                lines.append(text)
                if text == '{"ready":true}' and on_ready is not None:
                    await on_ready()
        stderr = asyncio.ensure_future(process.stderr.read())
        try:
            await asyncio.wait_for(asyncio.gather(read_out(), process.wait()), timeout=1800)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        results = [json.loads(line) for line in lines if line.startswith("{") and line != '{"ready":true}']
        outcome = results[-1] if results else None
        work = Path(json.loads(Path(config).read_text())["work"])
        shutil.rmtree(work, ignore_errors=True)
        if process.returncode != 0 or outcome is None or "failed" in outcome:
            (self.run / (config.stem + "-stderr.txt")).write_text((await stderr).decode()[-20000:])
            raise RuntimeError("Linux client claims failed: " + json.dumps(outcome)[:3000])
        return outcome["claims"]

    def record(self, case, result):
        (self.run / (case + ".json")).write_text(json.dumps(result, indent=2) + "\n")
        print(f"PASS {case}: " + json.dumps(result.get("summary", {})), flush=True)

    async def recreate_access(self):
        await asyncio.to_thread(self.stack.compose, "up", "--detach", "--no-deps", "--force-recreate", "--wait",
                                "--wait-timeout", "120", "access")
        await reopen(self.devices)

    # Cases --------------------------------------------------------------------------------------

    async def row1(self, a, b):
        source = self.scratch / "row1-249MiB.bin"
        digest = await asyncio.to_thread(random_file, source, 249 * MIB)
        path = self.folder + "/row1-249MiB.bin"
        try:
            started = time.monotonic()
            upload = await self.run_client(self.client("upload", a, path, source=str(source), sha256=digest))
            uploaded_s = round(time.monotonic() - started, 1)
            server = await self.server_hash(b, path)
            if server != digest:
                raise RuntimeError("Server bytes differ from the source")
            download = await self.run_client(self.client("download", b, path, sha256=digest))
            self.record("row1", {"size": 249 * MIB, "sha256": digest, "server_sha256": server, "client_upload_s": uploaded_s,
                                 "upload_claims": upload, "second_profile_claims": download,
                                 "summary": {"sha256": digest, "upload_s": uploaded_s}})
        finally:
            source.unlink(missing_ok=True)
            await self.remove(a, path)

    async def row2(self, a, b):
        path = self.folder + "/row2-251MiB.bin"
        before = await asyncio.to_thread(self.staging)
        headers_only = await self.raw_put(a, path, 251 * MIB)
        streaming = await self.raw_put(a, path, 251 * MIB, send=251 * MIB)
        (self.run / "row2-raw.json").write_text(json.dumps({"headers_only": headers_only, "while_streaming": streaming}, indent=2))
        if not headers_only["status_line"].startswith("HTTP/1.1 413 ") or headers_only["headers"].get("x-anj-upload-limit") != str(LIMIT):
            raise RuntimeError("Over-limit PUT was not refused 413 up front: " + headers_only["status_line"])
        # A client still sending when the gateway answers and closes may lose the answer to the reset
        # (the client then reports "may be too large", SC-028); the body must not have been read.
        if streaming["status_line"] and not streaming["status_line"].startswith("HTTP/1.1 413 "):
            raise RuntimeError("Over-limit streaming PUT was answered " + streaming["status_line"])
        if streaming["body_bytes_sent"] >= 64 * MIB or streaming["answered_s"] > 10:
            raise RuntimeError("The gateway read the refused body")
        state = await self.settle("row2")
        after = await asyncio.to_thread(self.staging)
        if after["files"] or after["open"]:
            raise RuntimeError("A staging file remains")
        source = self.scratch / "row2-251MiB.bin"
        await asyncio.to_thread(random_file, source, 251 * MIB)
        try:
            claims = await self.run_client(self.client("toolarge", a, path, source=str(source), limit=LIMIT))
        finally:
            source.unlink(missing_ok=True)
        await a.request("GET", href(path), expected=(404,))
        self.record("row2", {"headers_only": headers_only, "while_streaming": streaming, "activity_after": state,
                             "staging_before": before, "staging_after": after, "client_claims": claims,
                             "summary": {"status": headers_only["status_line"], "answered_s": headers_only["answered_s"],
                                         "body_bytes_sent_before_close": streaming["body_bytes_sent"],
                                         "row": claims.get("row text")}})

    async def row3(self, a, b):
        source = self.scratch / "row3-200MiB.bin"
        digest = await asyncio.to_thread(random_file, source, 200 * MIB)
        path, base = self.cloud_folder + "/row3-200MiB.bin", self.cloud_folder + "/row3-b"
        await b.request("MKCOL", href(self.cloud_folder), headers={"If-None-Match": "*"}, expected=(201,))
        progress = {}
        upload = asyncio.ensure_future(self.put_file(a, path, source, rate=2 * MIB, progress=progress))
        writes = []
        try:
            await self.wait_receiving()
            await asyncio.sleep(3)

            async def timed(name, call):
                started = time.monotonic()
                await call
                writes.append({"write": name, "seconds": round(time.monotonic() - started, 3),
                               "a_sent_mib": round(progress.get("sent", 0) / MIB, 1), "a_still_sending": not upload.done()})
            await timed("MKCOL", b.request("MKCOL", href(base), headers={"If-None-Match": "*"}, expected=(201,)))
            await timed("PUT small", b.request("PUT", href(base + "/small.txt"), data=b"device B\n", headers={"If-None-Match": "*"},
                                               expected=(201,)))
            etag = await b.etag(base + "/small.txt")
            await timed("MOVE", b.request("MOVE", href(base + "/small.txt"), expected=(201,), headers={
                "If-Match": etag, "Overwrite": "F", "Destination": self.stack.origin + href(base + "/moved.txt")}))
            etag = await b.etag(base + "/moved.txt")
            await timed("DELETE", b.request("DELETE", href(base + "/moved.txt"), headers={"If-Match": etag}, expected=(204,)))
            during = await asyncio.to_thread(self.activity)
            if any(item["seconds"] >= 5 or not item["a_still_sending"] for item in writes):
                raise RuntimeError("Device B waited for device A's upload: " + json.dumps(writes))
            status, _, timing = await upload
            if status != 201:
                raise RuntimeError(f"Device A's upload ended {status}")
            server = await self.server_hash(b, path)
            if server != digest:
                raise RuntimeError("Device A's bytes differ")
            self.record("row3", {"size": 200 * MIB, "rate_bytes_s": 2 * MIB, "writes": writes, "activity_during": during,
                                 "a_seconds": round(timing["response"] - timing["start"], 1),
                                 "a_body_end_to_response_s": round(timing["response"] - timing["body_end"], 3),
                                 "sha256": digest, "server_sha256": server,
                                 "summary": {"writes": {item["write"]: item["seconds"] for item in writes},
                                             "a_seconds": round(timing["response"] - timing["start"], 1)}})
        finally:
            if not upload.done():
                upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)
            source.unlink(missing_ok=True)
            await self.remove(b, path)
            await self.remove(b, base)

    async def row4(self, a, b):
        budget = 300 * MIB                                  # one 200 MiB upload (232 MiB reserved), not two
        source = self.scratch / "row4-200MiB.bin"
        digest = await asyncio.to_thread(random_file, source, 200 * MIB)
        first, second = self.cloud_folder + "/row4-first.bin", self.cloud_folder + "/row4-second.bin"
        self.stack.environment["ANJ_STAGING_BYTES"] = str(budget)
        result = {}
        try:
            await self.recreate_access()
            settings = await asyncio.to_thread(self.operator.call, "settings-get")
            if settings["staging_bytes"] != budget:
                raise RuntimeError("The staging budget was not applied")
            await a.request("MKCOL", href(self.cloud_folder), headers={"If-None-Match": "*"}, expected=(201, 412))
            progress = {}
            killed = asyncio.ensure_future(self.put_file(a, first, source, rate=4 * MIB, progress=progress))
            receiving = await self.wait_receiving()
            # Headers only: the answer must come without any body byte. (A client still sending when the
            # gateway answers and closes can lose the answer to the reset; it then retries all the same.)
            refused = await self.raw_put(b, second, 200 * MIB)
            if not refused["status_line"].startswith("HTTP/1.1 503 ") or "retry-after" not in refused["headers"]:
                raise RuntimeError("The second upload was not refused 503 with Retry-After: " + refused["status_line"])
            await asyncio.sleep(2)
            mid = {"sent_mib": round(progress.get("sent", 0) / MIB, 1), "activity": await asyncio.to_thread(self.activity),
                   "staging": await asyncio.to_thread(self.staging)}
            killed.cancel()                                 # the client goes away mid-body
            await asyncio.gather(killed, return_exceptions=True)
            released = await self.settle("row4 kill")
            after_kill = await asyncio.to_thread(self.staging)
            if after_kill["files"] or after_kill["open"]:
                raise RuntimeError("The killed upload left a staging file")
            await a.request("GET", href(first), expected=(404,))
            await asyncio.sleep(int(refused["headers"]["retry-after"]))     # retried later, as Retry-After asks
            status, _, timing = await self.put_file(b, second, source)
            if status != 201 or await self.server_hash(a, second) != digest:
                raise RuntimeError(f"The retried upload did not succeed ({status})")
            result.update({"budget": budget, "receiving_when_refused": receiving, "second_refused": refused, "mid_body": mid,
                           "after_kill": {"activity": released, "staging": after_kill},
                           "retry": {"status": status, "seconds": round(timing["response"] - timing["start"], 1), "sha256": digest}})
            plant = ("import os\np='/var/lib/anj/uploads/stage-f30-leftover'\nf=open(p,'wb')\nf.write(os.urandom(1048576))\n"
                     "f.close()\nprint(sorted(os.listdir('/var/lib/anj/uploads')))")
            result["leftover_planted"] = await asyncio.to_thread(self.stack.compose, "exec", "-T", "access", "python", "-c", plant)
            await asyncio.to_thread(self.stack.compose, "restart", "--timeout", "30", "access")
            await asyncio.to_thread(self.stack.compose, "up", "--detach", "--no-deps", "--wait", "--wait-timeout", "120", "access")
            await reopen(self.devices)
            after_restart = await asyncio.to_thread(self.staging)
            if after_restart["files"]:
                raise RuntimeError("Startup kept a leftover staging file")
            result["after_restart"] = after_restart
            result["summary"] = {"second": refused["status_line"], "retry_after": refused["headers"]["retry-after"],
                                 "second_body_bytes_sent": refused["body_bytes_sent"], "killed_released": released["staging_reserved_bytes"] == 0,
                                 "retry_status": status, "leftover_removed": True}
            self.record("row4", result)
        finally:
            self.stack.environment.pop("ANJ_STAGING_BYTES", None)
            await self.recreate_access()
            source.unlink(missing_ok=True)
            await self.remove(a, first)
            await self.remove(a, second)

    async def set_registry_limit(self, value):
        """A saved limit as an older gateway left it: the value, and the one-time raise not yet considered."""
        code = ("import sys\nfrom access.registry import Registry\nr=Registry('/var/lib/anj')\n"
                "r.set_setting('upload_limit_bytes', int(sys.argv[1]))\n"
                "with r.db:\n r.db.execute(\"DELETE FROM settings WHERE key IN ('upload_limit_raised_250','upload_limit_v2_bytes')\")\n")
        await asyncio.to_thread(self.stack.compose, "exec", "-T", "access", "python", "-c", code, str(value))

    def gateway_log(self, since):
        return self.stack.run(["docker", "logs", "--since", since, self.stack.project + "-access-1"])

    async def ensure_admin(self):
        """The fixture user may open the owner console (granted through the recovery CLI)."""
        try:
            await asyncio.to_thread(self.operator.call, "admin", op="user-admin", uid=FIXTURE_USERS[0], admin=True)
        except RuntimeError as error:
            if "an admin already" not in str(error):
                raise

    async def console_settings(self, actor, mib):
        """The owner console route (spec #27): read the revision, then the confirmed change."""
        body, _ = await actor.request("GET", "/v1/admin/settings")
        view = json.loads(body)
        request = {"upload_limit_mib": mib, "expect": view["revision"]}
        async with actor.session.put(actor.stack.origin + "/v1/admin/settings", json=request) as response:
            first = response.status, await response.json(content_type=None)
        if first[0] != 428:
            return first
        async with actor.session.put(actor.stack.origin + "/v1/admin/settings",
                                     json={**request, "confirm": first[1]["confirm_token"]}) as response:
            return response.status, await response.json(content_type=None)

    async def row5(self, a, b):
        cases = []
        for value, expected in ((64 * MIB, LIMIT), (32 * MIB, 32 * MIB)):
            await self.set_registry_limit(value)
            since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            await self.recreate_access()
            limit = (await asyncio.to_thread(self.operator.call, "settings-get"))["upload_limit_bytes"]
            lines = [line for line in (await asyncio.to_thread(self.gateway_log, since)).splitlines() if "upload-limit-" in line]
            raised = [line for line in lines if '"upload-limit-raised"' in line]
            if limit != expected or len(raised) != (1 if value == 64 * MIB else 0):
                raise RuntimeError(f"Saved {value} became {limit} with {len(raised)} raise lines")
            again = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            await self.recreate_access()
            repeat = [line for line in (await asyncio.to_thread(self.gateway_log, again)).splitlines() if "upload-limit-" in line]
            if repeat or (await asyncio.to_thread(self.operator.call, "settings-get"))["upload_limit_bytes"] != expected:
                raise RuntimeError("The raise was not one-time")
            cases.append({"saved": value, "after_start": limit, "event_lines": lines, "second_start_lines": repeat})
        await self.ensure_admin()
        console = {}
        for mib in (251, 250):
            status, reply = await self.console_settings(a, mib)
            console[str(mib)] = {"status": status, "reply": {key: reply.get(key) for key in ("message", "upload_limit_mib", "max_mib")}}
        if console["251"]["status"] != 400 or console["250"]["status"] != 200 or console["250"]["reply"]["upload_limit_mib"] != 250:
            raise RuntimeError("Console range is not 1-250: " + json.dumps(console))
        operator = {}
        for value in (251 * MIB, 250 * MIB):
            try:
                operator[str(value)] = await asyncio.to_thread(self.operator.call, "settings-set", upload_limit_bytes=value)
            except RuntimeError as error:
                operator[str(value)] = {"refused": str(error)}
        if "refused" not in operator[str(251 * MIB)] or operator[str(250 * MIB)].get("upload_limit_bytes") != LIMIT:
            raise RuntimeError("Operator socket range is not 1-250 MiB: " + json.dumps(operator))
        self.record("row5", {"restarts": cases, "console": console, "operator_socket": operator,
                             "summary": {"64MiB->": cases[0]["after_start"], "32MiB->": cases[1]["after_start"],
                                         "console_251": console["251"]["status"], "console_250": console["250"]["status"]}})

    async def row6(self, a, b):
        await asyncio.to_thread(self.operator.call, "settings-set", upload_limit_bytes=64 * MIB)
        source = self.scratch / "row6-100MiB.bin"
        digest = await asyncio.to_thread(random_file, source, 100 * MIB)
        signal = self.scratch / ("row6-raised-" + self.nonce)
        path = self.folder + "/row6-100MiB.bin"
        raised = {}

        async def raise_limit():
            raised["console"] = await self.console_settings(b, 250)
            signal.write_text(str(int(time.time() * 1000)))
        try:
            await self.ensure_admin()
            claims = await self.run_client(self.client("held", a, path, source=str(source), sha256=digest, limit=64 * MIB,
                                                       signal=str(signal)), on_ready=raise_limit)
            status, reply = raised["console"]
            if status != 200 or reply.get("upload_limit_mib") != 250:
                raise RuntimeError("The console did not raise the limit")
            self.record("row6", {"size": 100 * MIB, "held_under": 64 * MIB, "console": {"status": status, "upload_limit_mib": 250},
                                 "client_claims": claims, "sha256": digest,
                                 "summary": {"uploaded_s_after_raise": claims["uploaded only after the raise"]["seconds after the raise"]}})
        finally:
            source.unlink(missing_ok=True)
            signal.unlink(missing_ok=True)
            await self.remove(a, path)
            await asyncio.to_thread(self.operator.call, "settings-set", upload_limit_bytes=LIMIT)

    async def row8(self, a, b):
        source = self.scratch / "row8-249MiB.bin"
        digest = await asyncio.to_thread(random_file, source, 249 * MIB)
        path = self.cloud_folder + "/row8-249MiB.bin"
        try:
            await a.request("MKCOL", href(self.cloud_folder), headers={"If-None-Match": "*"}, expected=(201, 412))
            runs = []
            for attempt in range(3):
                target = path + f".{attempt}"
                status, _, timing = await self.put_file(a, target, source, chunk=1024 * 1024)
                if status != 201:
                    raise RuntimeError(f"249 MiB PUT ended {status}")
                runs.append({"body_s": round(timing["body_end"] - timing["start"], 2),
                             "end_of_body_to_response_s": round(timing["response"] - timing["body_end"], 3)})
                if await self.server_hash(a, target) != digest:
                    raise RuntimeError("249 MiB bytes differ")
                await self.remove(a, target)
            wait = client_wait(249 * MIB)
            worst = max(run["end_of_body_to_response_s"] for run in runs)
            if worst >= wait:
                raise RuntimeError(f"Response took {worst}s, the client waits {wait}s")
            disk = await asyncio.to_thread(self.stack.run, ["df", "-h", str(Path.home() / ".local/share/docker")])
            self.record("row8", {"size": 249 * MIB, "runs": runs, "client_wait_s": wait, "docker_data_disk": disk,
                                 "summary": {"worst_end_of_body_to_response_s": worst, "client_wait_s": wait}})
        finally:
            source.unlink(missing_ok=True)

    async def scenario(self, cases):
        self.stack.check()
        self.stack.accounts()
        private_directory(self.clients)
        try:
            a = await pair(self.stack, self.operator, FIXTURE_USERS[0], self.clients / "a")
            self.devices.append(a)
            b = await pair(self.stack, self.operator, FIXTURE_USERS[0], self.clients / "b")
            self.devices.append(b)
            await a.request("MKCOL", href(self.folder), headers={"If-None-Match": "*"}, expected=(201,))
            for case in cases:
                await getattr(self, case)(a, b)
        finally:
            if self.devices:
                await self.remove(self.devices[0], self.folder)
                await self.remove(self.devices[0], self.cloud_folder)
            for device in self.devices:
                await device.close()
                await asyncio.to_thread(self.operator.revoke, device.identity)
            await asyncio.to_thread(self.operator.reconcile)
            print("Fixture files deleted and devices revoked", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--case", default=",".join(CASES))
    args = parser.parse_args()
    if not args.project.startswith("anj-cloud-review-"):
        sys.exit("Use a disposable anj-cloud-review-<tag> stack.")
    cases = [case for case in args.case.split(",") if case]
    if set(cases) - set(CASES):
        sys.exit("Unknown case; known: " + ",".join(CASES))
    args.evidence.mkdir(parents=True, exist_ok=True)
    scratch = args.scratch or args.evidence / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(scratch).free
    if free < 4 * 1024 ** 3:
        sys.exit("Less than 4 GiB free for the scratch files; choose another --scratch.")
    try:
        asyncio.run(Fixture(Stack(args.project, args.port), args.evidence, scratch).scenario(cases))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
