"""Emit only whitelisted numeric timings and boolean claims from the synthetic run."""

import json
from pathlib import Path
import sys

SAMPLE_TIMES = ("firstScreen", "rootReply", "connected", "settled", "upToDate")
OPEN_TIMES = ("listingStarted", "selectionStarted", "selectionUsable", "editorAccepted", "auditSettled")


def timings(row, keys):
    return {key: row[key] for key in keys if type(row.get(key)) in (int, float)}


def main():
    path, status = Path(sys.argv[1]), int(sys.argv[2])
    result = json.loads(path.read_text()) if path.is_file() else {}
    prime = result.get("prime_verified", {})
    fixture = result.get("fixture", {})
    cleanup = result.get("app_created_keychain_items_absent_after_cleanup", {})
    rows = result.get("samples", [])
    audit = timings(result.get("open_elapsed_micros", {}), OPEN_TIMES)
    audit_ordered = (len(audit) == len(OPEN_TIMES) and
                     all(audit[a] <= audit[b] for a, b in zip(OPEN_TIMES, OPEN_TIMES[1:])) and
                     audit["listingStarted"] < audit["selectionStarted"] and
                     audit["editorAccepted"] < audit["auditSettled"])
    approved = {
        "paired": result.get("app_enrolled") is True,
        "resident_and_cloud_states_verified": prime.get("resident_verified") is True and
            prime.get("cloud_catalogued") is True and prime.get("cloud_present") is False,
        "five_matched_processes": len(rows) == 5 and
            len({row.get("pid") for row in rows if type(row.get("pid")) is int}) == 5 and
            all(row.get("state_after_exit") == prime and row.get("process_termination") == "stopped after the request" and
                len(timings(row, SAMPLE_TIMES)) == len(SAMPLE_TIMES) and row.get("window") for row in rows),
        "open_during_audit": audit_ordered and result.get("open_handoff_while_webdav_held") is True and
            result.get("open_content_sha256") == fixture.get("selected_expected_sha256") and
            result.get("resident_after_open_sha256") == fixture.get("resident_expected_sha256"),
        "test_keychain_items_removed": cleanup.get("device-key") is True and cleanup.get("invitation") is True,
    }
    print(json.dumps({
        "passed": status == 0 and all(approved.values()),
        "claims": approved,
        "starts_ms_from_dart_entry": [timings(row, SAMPLE_TIMES) for row in rows],
        "open_during_audit_us_from_dart_entry": audit,
    }, indent=2))
    if status or not all(approved.values()):
        raise SystemExit("Synthetic installed macOS qualification did not pass")


if __name__ == "__main__":
    main()
