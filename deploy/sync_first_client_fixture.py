"""Deleted means gone, no stuck rows, in real Linux clients against a review stack (spec #62 rows 1, 3, 4, 5).

    deploy/.local/access-venv/bin/python -m deploy.sync_first_client_fixture --project anj-cloud-review-<tag> \
        --port <port> --evidence <dir>

Pairs two synthetic devices for Alice (A and B: two sync engines) and one for Bob, works only in a fresh
`Documents/anj-f29-<nonce>` folder plus a folder Bob shares with Alice View only, runs
`apps/client/tool/sync_first_fixture.dart` (row 1: a 200-file folder deleted from device B and a file moved out
of the root, gone in one pass with no row, operation or private name, the folder back from the server Trash;
row 3: edit/edit, deletion vs edit, folder deletion vs a changed child, a type change, a View only edit; row 4:
Too large, Can't sync this name, Finish pending and a forced error, each cleared; row 5: a never-uploaded
delete, Undo, and a gateway without /trash/ stubbed in the client), then deletes the folders, removes their
items from the trash, unshares and revokes the devices. Prints PASS lines and writes `client-result.json`;
no credential or code is printed.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
from urllib.parse import quote

from deploy.access_fixture import pair
from deploy.access_operator import Operator
from deploy.dev import FIXTURE_USERS, Stack, private_directory

CLIENT = Path(__file__).resolve().parent.parent / "apps/client"
FLUTTER = Path(os.environ.get("FLUTTER_SDK", os.path.expanduser("~/.local/share/anj-cloud/toolchains/flutter-3.47.9")))


def href(relative):
    return "/dav/" + "/".join(quote(part, safe="-._~") for part in relative.split("/"))


async def remove_tree(actor, folder):
    try:
        etag = await actor.etag(folder + "/")
        await actor.request("DELETE", href(folder), headers={"If-Match": etag}, expected=(204,))
    except RuntimeError:
        pass
    body, _ = await actor.request("GET", "/trash/", expected=(200,))
    for item in json.loads(body)["items"]:
        if item["path"] == folder or item["path"].startswith(folder + "/"):
            await actor.request("DELETE", "/trash/" + item["id"], expected=(204, 404))


async def scenario(stack, run):
    stack.check()
    stack.accounts()
    operator = Operator(stack)
    nonce = secrets.token_hex(4)
    clients = stack.local / "operator/clients" / ("sync-first-" + nonce)
    private_directory(clients)
    folder = "Documents/anj-f29-" + nonce
    shared = "Documents/anj-f29-view-" + nonce
    actors = []
    share = None
    try:
        a = await pair(stack, operator, FIXTURE_USERS[0], clients / "alice-a")
        actors.append(a)
        b = await pair(stack, operator, FIXTURE_USERS[0], clients / "alice-b")
        actors.append(b)
        bob = await pair(stack, operator, FIXTURE_USERS[1], clients / "bob")
        actors.append(bob)
        await a.request("GET", "/trash/", expected=(200,))
        await a.request("MKCOL", href(folder), headers={"If-None-Match": "*"}, expected=(201,))
        # Bob's folder, shared with Alice View only (row 3's View only edit).
        await bob.request("MKCOL", href(shared), headers={"If-None-Match": "*"}, expected=(201,))
        await bob.request("PUT", href(shared + "/view-only.txt"), data=b"Bob's version\n",
                          headers={"If-None-Match": "*"}, expected=(201,))
        share = await asyncio.to_thread(operator.call, "share", device_id=bob.identity, path=shared,
                                        recipient=FIXTURE_USERS[0], rights="read")
        config = clients / "client.json"
        config.write_text(json.dumps({
            "origin": stack.origin, "ca": str(stack.local / "operator/issuer.crt"),
            "a": {"certificate": str(clients / "alice-a/device.crt"), "key": str(clients / "alice-a/device.key")},
            "b": {"certificate": str(clients / "alice-b/device.crt"), "key": str(clients / "alice-b/device.key")},
            "work": str(run / ("client-" + nonce)), "folder": folder, "viewOnly": "view-only.txt"}))
        config.chmod(0o600)
        result = subprocess.run([str(FLUTTER / "bin/dart"), "run", "tool/sync_first_fixture.dart", str(config)],
                                cwd=CLIENT, capture_output=True, text=True, timeout=2400,
                                env={**os.environ, "ANJ_ROOTFS_LIBRARY": str(CLIENT / ".dart_tool/libanj_rootfs.so")})
        (run / "client-stderr.txt").write_text(result.stderr[-20000:])
        lines = [line for line in result.stdout.splitlines() if "{" in line]
        line = lines[-1][lines[-1].index("{"):] if lines else "{}"
        (run / "client-result.json").write_text(line + "\n")
        if result.returncode != 0:
            raise RuntimeError("Linux client claims failed: " + line[:3000])
        for name in json.loads(line)["claims"]:
            print("PASS " + name, flush=True)
    finally:
        for actor in actors:
            try:
                # A fresh session: the gateway closed the idle one while the clients ran.
                await actor.close()
                await actor.open()
            except Exception:  # noqa: BLE001 - cleanup continues
                pass
        if actors:
            await remove_tree(actors[0], folder)
        if share is not None:
            try:
                await asyncio.to_thread(operator.call, "unshare", device_id=actors[2].identity,
                                        share_id=share["share_id"])
            except RuntimeError:
                pass
        if len(actors) > 2:
            await remove_tree(actors[2], shared)
        for actor in actors:
            await actor.close()
            await asyncio.to_thread(operator.revoke, actor.identity)
        await asyncio.to_thread(operator.reconcile)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--evidence", required=True)
    args = parser.parse_args()
    run = Path(args.evidence)
    run.mkdir(parents=True, exist_ok=True)
    asyncio.run(scenario(Stack(args.project, args.port), run))


if __name__ == "__main__":
    main()
