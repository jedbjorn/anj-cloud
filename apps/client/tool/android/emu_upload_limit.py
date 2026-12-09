#!/usr/bin/env python3
"""Spec #61 row 7 (Android Add files right after launch) on the emulator, run by anj-emu-run as its payload:

  APKS=<dir with app.apk> OUT=<evidence dir> \\
  flock /tmp/anj-cloud-emulator.lock anj-emu-run <tag> <n> <checkout>/deploy/.local/access-venv/bin/python \\
      tool/android/emu_upload_limit.py --repo <checkout> --project anj-cloud-review-<tag> --port <p>

app.apk: tool/android/build_apk.sh. The review stack must be up at the 250 MiB default limit; this script starts
and stops its console backend (the gateway approves the pairing code through it).

The QA app is paired by code and syncs once, so it has seen the server's X-Anj-Upload-Limit (250 MiB). Then
the app is killed and the gateway is made unreachable (the adb reverse is removed), so no response can tell
the relaunched app the limit: Add files of a 120 MiB file right after the relaunch must still be accepted, as
the limit comes from the profile; the 64 MiB assumed for a gateway that never advertised one would refuse it.
The gateway is then reachable again and the file must reach the server with the same SHA-256. Every step
writes a screenshot to OUT; steps.json is the verdict. The app is uninstalled and the fixture removed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parent))
import emu_updater as u  # noqa: E402  (shared adb and uiautomator helpers)
from emu_add_files import confirm_add, dump, find_now, pick_files, row_menu  # noqa: E402

PKG = u.PKG
UID = u.UID
MIB = 1024 * 1024
SIZE = 120 * MIB
NAME = "video120m.bin"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    repo = Path(args.repo)
    sys.path.insert(0, str(repo))
    from deploy.dev import Stack
    from deploy.access_operator import Operator
    host = {**os.environ, "HOME": pwd.getpwuid(os.getuid()).pw_dir}
    stack = Stack(args.project, args.port)
    stack.environment["HOME"] = host["HOME"]
    python = str(repo / "deploy/.local/access-venv/bin/python")
    cli = [python, "-m", "deploy.access_operator", "--project", args.project, "--port", str(args.port)]
    u.OUT.mkdir(parents=True, exist_ok=True)
    stamp = "f30-" + time.strftime("%H%M%S")
    device = f"/sdcard/Download/{stamp}"
    backend = None
    socket = stack.local / "console/backend.sock"

    def op(*argv):
        result = subprocess.run([*cli, *argv], capture_output=True, text=True, cwd=repo, env=host)
        if result.returncode:
            raise RuntimeError(f"operator {argv[0]} failed: {result.stdout[-300:]} {result.stderr[-300:]}")
        return json.loads(result.stdout) if result.stdout.strip().startswith(("{", "[")) else result.stdout

    def server_hash(path):
        """SHA-256 of the file Nextcloud stored (hashed in its container: the PHP fixture helper,
        Stack.dav, buffers a whole body in memory and cannot return 120 MiB)."""
        try:
            stack.dav("PROPFIND", UID, f"anj-cloud/{path}", headers={"Depth": "0"}, expected=(207,))
            out = stack.compose("exec", "-T", "--user", "www-data", "nextcloud", "sha256sum",
                                f"/var/www/html/data/{UID}/files/anj-cloud/{path}")
        except RuntimeError:
            return None
        return out.split()[0]

    try:
        backend = subprocess.Popen([python, "-m", "deploy.vm.console_backend", "--project", args.project,
                                    "--port", str(args.port), "--socket", str(socket)],
                                   cwd=repo, env=host, stdout=(u.OUT / "console-backend.txt").open("w"),
                                   stderr=subprocess.STDOUT)
        deadline = time.time() + 60
        while Operator(stack).call("status").get("backend") != "ready":
            if time.time() > deadline or backend.poll() is not None:
                raise RuntimeError("console backend not ready")
            time.sleep(1)
        settings = Operator(stack).call("settings-get")
        (u.OUT / "settings.json").write_text(json.dumps(settings) + "\n")
        u.step("the gateway advertises 250 MiB", settings["upload_limit_bytes"] == 250 * MIB, settings=settings)

        # The 120 MiB fixture on the phone, recorded with its SHA-256.
        with tempfile.TemporaryDirectory(prefix="f30-fixture-", dir=str(u.OUT)) as scratch:
            base = Path(scratch) / stamp
            base.mkdir()
            digest = hashlib.sha256()
            with open(base / NAME, "wb") as target:
                for _ in range(SIZE // (4 * MIB)):
                    block = os.urandom(4 * MIB)
                    digest.update(block)
                    target.write(block)
            source = digest.hexdigest()
            (u.OUT / "df-before.txt").write_text(u.adb("shell", "df", "-h", "/data", "/sdcard", check=False))
            for attempt in range(4):
                try:
                    u.adb("push", str(base), "/sdcard/Download/", timeout=300)
                    break
                except RuntimeError:
                    if attempt == 3:
                        raise
                    u.adb("shell", "rm", "-rf", device, check=False)
                    time.sleep(15)
        u.adb("shell", "content", "call", "--uri", "content://media", "--method", "scan_volume",
              "--arg", "external_primary", check=False, timeout=120)
        (u.OUT / "fixture.json").write_text(json.dumps({NAME: {"bytes": SIZE, "sha256": source}}) + "\n")
        stack.dav("DELETE", UID, f"anj-cloud/Documents/{NAME}", expected=(204, 404))
        for folder in ("anj-cloud", "anj-cloud/Documents"):
            stack.dav("MKCOL", UID, folder, expected=(201, 405))

        # Pair the QA app by code and let it sync once: it sees the server's limit.
        u.adb("uninstall", PKG, check=False)
        u.adb("reverse", f"tcp:{args.port}", f"tcp:{args.port}")
        u.adb("install", "-r", "-t", "-g", str(u.APKS / "app.apk"), timeout=300)
        # Music, Videos and Documents live in the phone's own folders (spec #52): All files access.
        u.adb("shell", "appops", "set", PKG, "MANAGE_EXTERNAL_STORAGE", "allow")
        for setting in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            u.adb("shell", "settings", "put", "global", setting, "0")
        u.adb("logcat", "-c")
        u.launch()
        u.tap(r"^Pair device", timeout=90)
        u.tap("Server", cls="EditText")
        u.adb("shell", "input", "keyevent", "KEYCODE_MOVE_END")
        for _ in range(60):
            u.adb("shell", "input", "keyevent", "KEYCODE_DEL")
        u.type_text(f"https://127.0.0.1:{args.port}")
        invite = op("invite", UID, "--rights", "write")
        u.tap("Pairing code", cls="EditText")
        u.type_text(invite["code"])
        u.hide_keyboard()
        u.tap(r"^Pair$")
        u.step("paired by code: the first-sync screen",
               u.find(r"Choose what stays on this device", timeout=90) is not None)
        u.scroll_tap(r"^Start sync")
        u.step("paired and synced once", u.find(r"^Up to date", timeout=180) is not None)
        time.sleep(5)

        # Kill the app; the gateway becomes unreachable, so only the profile can know the limit.
        u.adb("shell", "am", "force-stop", PKG)
        u.adb("reverse", "--remove", f"tcp:{args.port}")
        killed = u.adb("shell", "pidof", PKG, check=False).strip()
        u.step("the app is killed and the gateway unreachable", killed == "",
               reverse=u.adb("reverse", "--list", check=False).strip())
        launched = time.monotonic()
        u.launch()
        row_menu("Documents")
        u.tap(r"^Add files")
        pick_files(stamp, [NAME])
        confirm = u.find(r"^Add to Documents", timeout=60)
        dump("confirm")
        screen = u.screen_text()
        u.step("Add files right after launch accepts 120 MiB: no 'too large' refusal",
               confirm is not None and "Larger than" not in screen and "too large" not in screen.lower(),
               seconds_after_launch=round(time.monotonic() - launched, 1), screen=screen[:400])
        confirm_add()
        added = find_now(r"Added 1 file to Documents", timeout=300)
        dump("summary")
        # Documents is the phone's own folder (spec #52); the copy lands there.
        copied = u.adb("shell", "ls", "-l", f"/sdcard/Documents/{NAME}", check=False).strip()
        u.step("the file is added to Documents", added is not None or NAME in copied, summary_seen=added is not None,
               copy=copied[:200])

        # The gateway is reachable again: the file uploads.
        u.adb("reverse", f"tcp:{args.port}", f"tcp:{args.port}")
        uploaded, deadline = None, time.time() + 600
        while time.time() < deadline and uploaded is None:
            uploaded = server_hash(f"Documents/{NAME}")
            if uploaded is None:
                time.sleep(5)
        phone = u.adb("shell", "sha256sum", f"{device}/{NAME}").split()[0]
        u.step("uploaded with the same SHA-256; the source unchanged", uploaded == source == phone,
               server=uploaded, source=source, phone_source=phone)
        log = u.adb("logcat", "-d", check=False)
        (u.OUT / "logcat.txt").write_text(log)
        u.step("no pairing code or key material in logcat", invite["code"] not in log
               and "PRIVATE KEY" not in log and "BEGIN CERTIFICATE" not in log)
    finally:
        u.adb("shell", "rm", "-rf", device, f"/sdcard/Documents/{NAME}", check=False)
        u.adb("reverse", "--remove-all", check=False)
        try:
            stack.dav("DELETE", UID, f"anj-cloud/Documents/{NAME}", expected=(204, 404))
        except RuntimeError:
            pass
        if backend is not None:
            backend.terminate()
            try:
                backend.wait(timeout=15)
            except subprocess.TimeoutExpired:
                backend.kill()
                backend.wait(timeout=10)


if __name__ == "__main__":
    status = 1
    try:
        main()
        status = 0 if all(step["ok"] for step in u.STEPS) else 1
    except SystemExit as error:
        print(error, flush=True)
    except Exception as error:  # evidence first, then the failure
        u.STEPS.append({"step": "driver error", "ok": False, "error": f"{type(error).__name__}: {error}"[:400]})
        print(f"ERROR {type(error).__name__}: {error}", flush=True)
        traceback.print_exc()
    finally:
        if status:
            (u.OUT / "screen.txt").write_text(u.screen_text() + "\n")
            (u.OUT / "logcat-failure.txt").write_text(u.adb("logcat", "-d", check=False))
        u.adb("uninstall", PKG, check=False)
        (u.OUT / "steps.json").write_text(json.dumps(u.STEPS, indent=2) + "\n")
    sys.exit(status)
