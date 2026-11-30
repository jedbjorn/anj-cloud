"""Deleted means gone, no stuck rows, on the Windows seat against a review stack (spec #62 row 6, Windows part).

    ANJ_WIN_OWNER=<tag> deploy/.local/access-venv/bin/python -m deploy.sync_first_windows_fixture \\
        --project anj-cloud-review-<tag> --port <port> --evidence <dir>

Needs a started Windows seat lease of this lane (tool/windows_seat.sh, with ANJ_WIN_DOMAIN/HOST/
KNOWN_HOSTS for the seat) with the candidate pushed and built (tool/windows/build.ps1), and an `up`
review stack. Pairs two synthetic devices for Alice (A and B), works only in a fresh
`Documents/anj-f29w-<nonce>` folder, copies the devices' throwaway certificates and the stack's issuer
to the guest, opens the reverse forward (guest 127.0.0.1:<port> to this host's gateway, which the dev
certificate names), and runs `tool/windows/sync_first_windows.ps1 -Mode live`: both engines on the
guest with the Windows root boundary, unelevated (`tool/sync_first_windows_fixture.dart`: row 1, a
staging name held open during a pass, a held user file meeting a remote deletion). Afterwards, each
step on its own: the forward is stopped, the guest's copies of the keys and the run are removed, the
folder and its trash items are deleted, the devices revoked. Prints PASS lines; writes
`client-result.json`, `sequence.txt` and the guest run's output; no credential is printed.
"""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

from deploy.dev import FIXTURE_USERS, private_directory

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "apps/client"
SEAT = CLIENT / "tool/windows_seat.sh"
GUEST = r"C:\anj\work\f29w"
EVIDENCE = r"C:\anj\evidence\f29win\live"
RUN_TIMEOUT = 2400
HOST = os.environ.get("ANJ_WIN_HOST", "192.168.122.100")
USER = os.environ.get("ANJ_WIN_USER", "Public")
KEY = os.environ.get("ANJ_WIN_KEY", str(Path.home() / ".ssh/sc_win_test"))
KNOWN = os.environ.get("ANJ_WIN_KNOWN_HOSTS",
                       str(Path.home() / "Repos/rst-c/.sc-state/local/vm/W10C-Testing.known_hosts"))
SSH = ["-i", KEY, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", f"UserKnownHostsFile={KNOWN}", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15"]


def seat(*args, check=True, timeout=600):
    result = subprocess.run([str(SEAT), *args], capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"seat {args[0]} failed: {result.stdout[-300:]} {result.stderr[-300:]}")
    return result.stdout


def cleanup(steps):
    """Run every step on its own; one that raises never skips the rest. Returns the failed names."""
    failed = []
    for name, action in steps:
        try:
            action()
            print(f"PASS cleanup: {name}", flush=True)
        except BaseException as error:  # Report, keep cleaning.
            failed.append(name)
            print(f"FAIL cleanup: {name}: {type(error).__name__}: {str(error)[-200:]}", flush=True)
    return failed


def guest_ps(command, check=False):
    """A PowerShell command on the guest, encoded so that no shell quoting applies."""
    encoded = base64.b64encode(command.encode("utf-16-le")).decode()
    return seat("ssh", f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}", check=check)


def guest_path(name):
    return GUEST + "\\" + name


def send(local, name):
    """One file into the guest's run folder (scp; the folder is under C:\\anj)."""
    subprocess.run(["scp", "-q", *SSH, str(local), f"{USER}@{HOST}:{guest_path(name).replace(chr(92), '/')}"],
                   check=True, timeout=120)


async def scenario(stack, evidence):
    from deploy.access_fixture import pair  # The issuer's crypto: the access venv only.
    from deploy.access_operator import Operator
    from deploy.sync_first_client_fixture import href, remove_tree

    stack.check()
    stack.accounts()
    lease = seat("lease")
    if f"owner={os.environ.get('ANJ_WIN_OWNER', '')}\n" not in lease or not os.environ.get("ANJ_WIN_OWNER"):
        raise SystemExit("The seat is not leased by this lane (ANJ_WIN_OWNER): start it first.")
    operator = Operator(stack)
    nonce = secrets.token_hex(4)
    clients = stack.local / "operator/clients" / ("sync-first-win-" + nonce)
    private_directory(clients)
    folder = "Documents/anj-f29w-" + nonce
    actors, forward, runner = [], None, None
    completed = False

    def stop_forward():
        if forward is None:
            return
        forward.terminate()
        try:
            forward.wait(timeout=10)
        except subprocess.TimeoutExpired:
            forward.kill()
            forward.wait(timeout=10)

    def stop_runner():
        if runner is None or runner.poll() is not None:
            return
        # The guest run first, then the local driver of it.
        # Only this run's processes: their command line names the run folder.
        guest_ps("Get-CimInstance Win32_Process -Filter \"Name='dart.exe'\" | "
                 f"Where-Object {{ $_.CommandLine -like '*{GUEST}*' }} | "
                 "ForEach-Object { taskkill /T /F /PID $_.ProcessId }")
        runner.terminate()
        runner.wait(timeout=60)

    def remove_guest_files():
        seat("ssh", f"if exist {GUEST} rmdir /s /q {GUEST}")
        left = seat("ssh", f"if exist {GUEST} (echo left) else (echo gone)")
        if "gone" not in left:
            raise RuntimeError(f"{GUEST} still exists")

    try:
        a = await pair(stack, operator, FIXTURE_USERS[0], clients / "alice-a")
        actors.append(a)
        b = await pair(stack, operator, FIXTURE_USERS[0], clients / "alice-b")
        actors.append(b)
        await a.request("GET", "/trash/", expected=(200,))
        await a.request("MKCOL", href(folder), headers={"If-None-Match": "*"}, expected=(201,))
        print(f"PASS two of {FIXTURE_USERS[0]}'s devices paired; folder {folder} made", flush=True)
        seat("ssh", f"if exist {GUEST} rmdir /s /q {GUEST}")
        seat("ssh", f"mkdir {GUEST}\\keys")
        config = {
            "origin": stack.origin, "ca": guest_path(r"keys\issuer.crt"),
            "a": {"certificate": guest_path(r"keys\a.crt"), "key": guest_path(r"keys\a.key")},
            "b": {"certificate": guest_path(r"keys\b.crt"), "key": guest_path(r"keys\b.key")},
            "work": guest_path("run"), "folder": folder,
        }
        with tempfile.TemporaryDirectory(prefix="anj-f29w-") as temp:
            (Path(temp) / "config.json").write_text(json.dumps(config))
            send(Path(temp) / "config.json", "config.json")
        send(stack.local / "operator/issuer.crt", r"keys\issuer.crt")
        for device in ("a", "b"):
            send(clients / f"alice-{device}/device.crt", rf"keys\{device}.crt")
            send(clients / f"alice-{device}/device.key", rf"keys\{device}.key")
        forward = subprocess.Popen(["ssh", *SSH, "-N", "-o", "ExitOnForwardFailure=yes",
                                    "-R", f"127.0.0.1:{stack.port}:127.0.0.1:{stack.port}", f"{USER}@{HOST}"])
        time.sleep(3)
        if forward.poll() is not None:
            raise RuntimeError("reverse forward did not start")
        print(f"PASS reverse forward: guest 127.0.0.1:{stack.port} -> {stack.origin}", flush=True)
        with (evidence / "guest-run.txt").open("w") as log:
            runner = subprocess.Popen([str(SEAT), "ps", str(CLIENT / "tool/windows/sync_first_windows.ps1"),
                                       "-Mode", "live", "-Config", guest_path("config.json"),
                                       "-Work", guest_path("run"), "-Evidence", EVIDENCE,
                                       "-Timeout", str(RUN_TIMEOUT)],
                                      stdout=log, stderr=subprocess.STDOUT)
            runner.wait(timeout=RUN_TIMEOUT + 300)
        code = runner.returncode
        pulled = evidence / "guest"
        print(seat("pull", EVIDENCE, str(pulled), check=False).strip()[-200:], flush=True)
        result = pulled / "client-result.json"
        verdict = json.loads(result.read_text(encoding="utf-8-sig")) if result.exists() else {}
        (evidence / "client-result.json").write_text(json.dumps(verdict, indent=1) + "\n")
        for line in verdict.get("sequence", []):
            print(line, flush=True)
        if code != 0 or not verdict or verdict.get("failed"):
            raise SystemExit(f"Windows run failed (exit {code}): {verdict.get('failed')}")
        completed = True
    finally:
        failed = cleanup([
            ("guest run stopped", stop_runner),
            ("reverse forward stopped", stop_forward),
            ("guest keys and run removed", remove_guest_files),
        ])
        if actors:
            try:
                for actor in actors:
                    # A fresh session: the gateway closed the idle one while the guest ran.
                    await actor.close()
                    await actor.open()
                await remove_tree(actors[0], folder)
                print("PASS cleanup: folder and its trash items removed", flush=True)
            except Exception as error:  # noqa: BLE001 - cleanup continues
                failed.append("folder removal")
                print(f"FAIL cleanup: folder removal: {error}", flush=True)
        for actor in actors:
            try:
                await actor.close()
                await asyncio.to_thread(operator.revoke, actor.identity)
                print(f"PASS cleanup: device {actor.identity[:8]} revoked", flush=True)
            except Exception as error:  # noqa: BLE001 - cleanup continues
                failed.append("revoke")
                print(f"FAIL cleanup: revoke: {error}", flush=True)
        await asyncio.to_thread(operator.reconcile)
        if failed and completed:
            raise SystemExit("cleanup incomplete: " + ", ".join(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    if not args.project.startswith("anj-cloud-review-"):
        raise SystemExit("Use a disposable anj-cloud-review-<tag> stack.")
    from deploy.dev import Stack
    args.evidence.mkdir(parents=True, exist_ok=True)
    asyncio.run(scenario(Stack(args.project, args.port), args.evidence))


if __name__ == "__main__":
    sys.exit(main())
