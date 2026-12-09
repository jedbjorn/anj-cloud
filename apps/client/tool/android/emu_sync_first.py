#!/usr/bin/env python3
"""Spec #62 row 7 on the host emulator: rows 1 and 2 with the Android boundary, run by anj-emu-run:

  APK=<QA apk built with -t integration_test/sync_first_android_test.dart> OUT=<evidence dir> \\
  anj-emu-run <tag> <n> <checkout>/deploy/.local/access-venv/bin/python \\
      tool/android/emu_sync_first.py --repo <checkout> --project anj-cloud-review-<tag> --port <p>

Pairs two synthetic devices for Alice on the review stack (their keys stay in the evidence-free work
directory and the app's files), makes `Documents/anj-f29-<nonce>` in Alice's cloud, installs the APK
with All files access, reaches the stack with adb reverse and puts the config in the app's files (run-as).
The app's first start runs row 1 and seeds row 2, then kills itself mid-purge; the second start finishes
the purge and checks the end state. Logcat, the verdict and the phone-folder listing go to OUT. Afterwards
the cloud folders and their trash items, the devices, the shared-storage leftovers and the app are removed.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import pwd
import secrets
import subprocess
import sys
import time

PKG = "cloud.anj.anj_cloud.qa"
ADB = os.environ["ADB"]
OUT = Path(os.environ["OUT"])
APK = os.environ["APK"]


def adb(*args, check=True, timeout=120, data=None):
    result = subprocess.run([ADB, *args], capture_output=True, timeout=timeout, input=data)
    if check and result.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)}: {result.stderr.decode(errors='replace')[:400]}")
    return result.stdout.decode(errors="replace")


def logcat():
    return adb("logcat", "-d", "-s", "flutter:I", check=False, timeout=60)


def wait_for(predicate, seconds, what):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(3)
    raise RuntimeError("timed out waiting for " + what)


def running():
    return adb("shell", "pidof", PKG, check=False).strip() != ""


def start():
    adb("shell", "am", "start", "-W", "-n", PKG + "/cloud.anj.anj_cloud.MainActivity", timeout=120)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    repo = Path(args.repo)
    sys.path.insert(0, str(repo))
    from deploy.access_fixture import pair
    from deploy.access_operator import Operator
    from deploy.dev import FIXTURE_USERS, Stack, private_directory
    from deploy.sync_first_client_fixture import href, remove_tree

    OUT.mkdir(parents=True, exist_ok=True)
    stack = Stack(args.project, args.port)
    # anj-emu-run points HOME at the Android toolchain; Docker needs the user's.
    stack.environment["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    stack.check()
    stack.accounts()
    operator = Operator(stack)
    nonce = secrets.token_hex(4)
    clients = stack.local / "operator/clients" / ("f29-android-" + nonce)
    private_directory(clients)
    folder = "Documents/anj-f29-" + nonce
    actors = []
    verdict = {"nonce": nonce}
    try:
        a = await pair(stack, operator, FIXTURE_USERS[0], clients / "alice-a")
        actors.append(a)
        b = await pair(stack, operator, FIXTURE_USERS[0], clients / "alice-b")
        actors.append(b)
        await a.request("MKCOL", href(folder), headers={"If-None-Match": "*"}, expected=(201,))
        config = {
            "origin": stack.origin, "ca": (stack.local / "operator/issuer.crt").read_text(),
            "a": {"certificate": (clients / "alice-a/device.crt").read_text(),
                  "key": (clients / "alice-a/device.key").read_text()},
            "b": {"certificate": (clients / "alice-b/device.crt").read_text(),
                  "key": (clients / "alice-b/device.key").read_text()},
            "folder": folder, "nonce": nonce}
        adb("uninstall", PKG, check=False)
        adb("install", "-r", "-t", "-g", APK, timeout=300)
        adb("shell", "appops", "set", PKG, "MANAGE_EXTERNAL_STORAGE", "allow")
        adb("reverse", f"tcp:{args.port}", f"tcp:{args.port}")
        adb("shell", "run-as", PKG, "mkdir", "-p", "files/f29")
        # adb shell joins its arguments into one command line: quote the redirect for run-as's shell.
        adb("shell", f"run-as {PKG} sh -c 'cat > files/f29/config.json'", data=json.dumps(config).encode())
        adb("logcat", "-c")
        start()
        try:
            wait_for(lambda: "F29 row2 chunk" in logcat() or "Some tests failed" in logcat(), 2400,
                     "the purge's first chunk")
        finally:
            (OUT / "first-start.log").write_text(logcat())
        if "F29 row2 chunk" not in logcat():
            raise RuntimeError("the first start failed; see first-start.log")
        verdict["killed"] = "SIGKILL" in logcat()
        # Android may relaunch the killed app by itself (the second start);
        # otherwise it is started here.
        wait_for(lambda: "F29 phase killed" in logcat() or not running(), 180, "the kill")
        if "F29 phase killed" not in logcat():
            start()
        try:
            wait_for(lambda: "F29-RESULT" in logcat() or "Some tests failed" in logcat(), 900,
                     "the second start's verdict")
            time.sleep(5)
        finally:
            (OUT / "both-starts.log").write_text(logcat())
        second = logcat()
        result = [line.split("F29-RESULT ", 1)[1] for line in second.splitlines() if "F29-RESULT " in line]
        verdict["row2"] = json.loads(result[-1]) if result else None
        verdict["row1"] = [line.split("F29 ", 1)[1] for line in second.splitlines() if "F29 row1" in line]
        verdict["passed"] = ("F29 row1 PASS" in second and "Some tests failed" not in second
                             and "F29-RESULT" in second and verdict["killed"]
                             and verdict["row2"] is not None and verdict["row2"].get("failed") is None)
        listing = adb("shell", "ls", "-laR", "/storage/emulated/0/Music", "/storage/emulated/0/Movies",
                      "/storage/emulated/0/Documents", "/storage/emulated/0/Android/media/" + PKG, check=False)
        (OUT / "phone-folders.txt").write_text(listing)
    finally:
        (OUT / "verdict.json").write_text(json.dumps(verdict, indent=1))
        adb("logcat", "-d", check=False, timeout=60)
        # The app owns what it wrote in shared storage; the shell user cannot remove it. The emulator image
        # is userdebug: as root, only this run's names go.
        adb("root", check=False)
        adb("wait-for-device", check=False)
        adb("shell", f"rm -rf /storage/emulated/0/Music/anj-f29-*{nonce}* /storage/emulated/0/Movies/anj-f29-*{nonce}* "
            f"/storage/emulated/0/Documents/anj-f29-*{nonce}* /storage/emulated/0/Download/anj-f29-*{nonce}*",
            check=False)
        adb("uninstall", PKG, check=False)
        adb("reverse", "--remove", f"tcp:{args.port}", check=False)
        for actor in actors:
            try:
                await actor.close()
                await actor.open()
            except Exception:  # noqa: BLE001 - cleanup continues
                pass
        if actors:
            await remove_tree(actors[0], folder)
            for top in ("Music", "Videos", "Documents"):
                await remove_tree(actors[0], f"{top}/anj-f29-keep-{nonce}")
        for actor in actors:
            await actor.close()
            await asyncio.to_thread(operator.revoke, actor.identity)
        await asyncio.to_thread(operator.reconcile)
    print(json.dumps(verdict)[:4000])
    sys.exit(0 if verdict.get("passed") else 1)


if __name__ == "__main__":
    asyncio.run(main())
