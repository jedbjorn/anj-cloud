"""Emit only whitelisted numeric timings and boolean claims from the synthetic run."""

import json
from pathlib import Path
import sys

SAMPLE_TIMES = ("firstScreen", "rootReply", "connected", "settled", "upToDate")
OPEN_TIMES = ("listingStarted", "selectionStarted", "selectionUsable", "editorAccepted", "listingCompleted", "auditSettled")
OPEN_PHASES = ("open-marker-ok", "open-launch-requested", "open-launch-returned", "open-pid-found",
               "open-app-active", "audit-started", "open-window", "open-search", "open-file-visible",
               "open-double-click", "open-handed-off")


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
    phases = result.get("open_ui_phases", {})
    folder_counts = timings(result, ("audit_folders_expected", "audit_folders_read"))
    test_status = result.get("open_test_status")
    audit_ordered = (len(audit) == len(OPEN_TIMES) and
                     all(audit[a] <= audit[b] for a, b in zip(OPEN_TIMES, OPEN_TIMES[1:])) and
                     audit["listingStarted"] < audit["selectionStarted"] and
                     audit["editorAccepted"] < audit["listingCompleted"])
    approved = {
        "paired": result.get("app_enrolled") is True,
        "resident_and_cloud_states_verified": prime.get("resident_verified") is True and
            prime.get("cloud_catalogued") is True and prime.get("cloud_present") is False,
        "five_matched_processes": len(rows) == 5 and
            len({row.get("pid") for row in rows if type(row.get("pid")) is int}) == 5 and
            all(row.get("state_after_exit") == prime and row.get("process_termination") == "stopped after the request" and
                len(timings(row, SAMPLE_TIMES)) == len(SAMPLE_TIMES) and row.get("window") for row in rows),
        "open_during_audit": audit_ordered and all(phases.get(phase) is True for phase in OPEN_PHASES) and
            folder_counts.get("audit_folders_read", 0) > 0 and
            folder_counts["audit_folders_read"] == folder_counts.get("audit_folders_expected") and
            result.get("audit_replied_after_editor") is True and
            result.get("selected_file_read") is True and result.get("selected_file_downloaded") is True and
            result.get("open_content_sha256") == fixture.get("selected_expected_sha256") and
            result.get("resident_after_open_sha256") == fixture.get("resident_expected_sha256"),
        "test_keychain_items_removed": cleanup.get("device-key") is True and cleanup.get("invitation") is True,
        "native_helpers_exited": result.get("owned_native_helpers_exited") is True,
    }
    print(json.dumps({
        "passed": status == 0 and all(approved.values()),
        "claims": approved,
        "starts_ms_from_dart_entry": [timings(row, SAMPLE_TIMES) for row in rows],
        "open_during_audit_us_from_dart_entry": audit,
        "open_observations": {
            "ui": {phase: phases.get(phase) is True for phase in OPEN_PHASES},
            "activation_requested": phases.get("open-activate-requested") is True,
            "test_status": test_status if test_status in ("passed", "test-failed", "timed-out") else "not-started",
            "test_source_lines": [line for line in result.get("open_test_source_lines", [])
                                  if type(line) is int and 0 < line < 1000],
            "audit_folders": folder_counts,
            "audit_replied_after_editor": result.get("audit_replied_after_editor") is True,
            "selected_file_read": result.get("selected_file_read") is True,
            "selected_file_downloaded": result.get("selected_file_downloaded") is True,
            "refusals_us": timings(result.get("open_elapsed_micros", {}), ("selectionRefused", "editorRefused")),
        },
    }, indent=2))
    if status or not all(approved.values()):
        raise SystemExit("Synthetic installed macOS qualification did not pass")


if __name__ == "__main__":
    main()
