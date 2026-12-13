"""Read and verify a single immutable public macOS Actions archive."""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import zipfile

EXPECTED_REPOSITORY = "jedbjorn/anj-cloud"
WORKFLOW_PATH = ".github/workflows/client-tag-builds.yml"
TAG = re.compile(r"v(\d{4}\.\d{2}\.\d{2}\.(\d+))(?:-rc\.[1-9]\d*)?")
SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"sha256:([a-f0-9]{64})")
BUNDLE_RECEIPT = "AnJ Cloud.app/Contents/Resources/bundle-receipt.json"
RETEST = Path(__file__).with_name("mac-public-retest.json")
HTTP_STATUS = re.compile(rb"\bHTTP(?:/\d(?:\.\d)?)? ([1-5]\d\d)\b")
TRANSIENT_HTTP_STATUS = {408, 429, 500, 502, 503, 504}
TRANSIENT_NETWORK = re.compile(rb"connection reset|connection refused|timed? out|timeout|deadline exceeded|\bEOF\b|"
                               rb"temporary failure|no such host|error connecting to api\.github\.com", re.I)


def require(condition, error):
    if not condition:
        raise SystemExit(error)


def gh(*args, output=None):
    for delay in (1, 3, None):
        destination = output.open("wb") if output is not None else nullcontext(subprocess.PIPE)
        with destination as stream:
            try:
                timeout = 180 if output is not None else 45
                result = subprocess.run(["gh", *args], stdout=stream, stderr=subprocess.PIPE, timeout=timeout)
            except subprocess.TimeoutExpired:
                reason, transient = "timeout", True
            else:
                if result.returncode == 0:
                    return result.stdout
                status = HTTP_STATUS.search(result.stderr)
                if status:
                    code = int(status[1])
                    reason, transient = f"HTTP {code // 100}xx", code in TRANSIENT_HTTP_STATUS
                else:
                    transient = bool(TRANSIENT_NETWORK.search(result.stderr))
                    reason = "network error" if transient else "command failed"
        if delay is None or not transient:
            if output is not None:
                output.unlink(missing_ok=True)
            raise SystemExit(f"GitHub candidate read failed ({reason})")
        print(f"Retrying GitHub candidate read ({reason})", file=sys.stderr)
        time.sleep(delay)


def api(path):
    return json.loads(gh("api", f"repos/{EXPECTED_REPOSITORY}/{path}"))


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_artifact(artifact, destination):
    wrapper = destination / "actions-artifact.zip"
    gh("api", f"repos/{EXPECTED_REPOSITORY}/actions/artifacts/{artifact['id']}/zip", output=wrapper)
    expected = DIGEST.fullmatch(artifact["digest"])
    require(expected and sha256(wrapper) == expected[1], "The downloaded Actions container differs from its digest")
    with zipfile.ZipFile(wrapper) as container:
        candidates = [name for name in container.namelist() if name.endswith(".zip")]
        require(len(candidates) == 1, "Expected one macOS archive in the Actions artifact")
        archive = candidates[0]
        require(Path(archive).name == archive, "The archive must be at the root of the Actions artifact")
        expected_names = {archive, archive + ".sha256", "build-receipt.json"}
        require(len(container.namelist()) == len(expected_names) and set(container.namelist()) == expected_names,
                "The artifact does not contain the expected files")
        for name in expected_names:
            container.extract(name, destination)
    return archive


def main():
    os.umask(0o077)
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    require(event["repository"]["full_name"] == EXPECTED_REPOSITORY and event["repository"]["private"] is False,
            "Expected an event in the canonical public repository")
    trigger = event.get("workflow_run")
    retest = None
    if trigger is not None:
        require(event["action"] == "completed", "Expected completion of a public tag build")
        tag, expected = trigger["head_branch"], trigger["head_sha"]
        run_id, attempt = trigger["id"], trigger["run_attempt"]
    else:
        require(os.environ["GITHUB_EVENT_NAME"] == "push" and event["ref"] == "refs/heads/main" and
                event["repository"]["default_branch"] == "main" and event["after"] == os.environ["GITHUB_SHA"],
                "Only a trusted main push can request an exact public retest")
        retest = json.loads(RETEST.read_text())
        tag, expected = retest["tag"], retest["source_head"]
        run_id, attempt = retest["run_id"], retest["run_attempt"]
    parts = TAG.fullmatch(tag)
    require(parts and SHA.fullmatch(expected) and type(run_id) is int and run_id > 0 and
            type(attempt) is int and attempt > 0, "Invalid release tag, source SHA, run ID or attempt")
    version, code = parts[1], int(parts[2])
    workflow_run = f"actions/runs/{run_id}/attempts/{attempt}"
    run = api(workflow_run)
    for candidate in (run, trigger) if trigger is not None else (run,):
        require(candidate["name"] == "Client tag builds" and candidate["path"] == WORKFLOW_PATH and
                candidate["id"] == run_id and candidate["run_attempt"] == attempt and
                candidate["event"] == "push" and candidate["status"] == "completed" and
                candidate["head_branch"] == tag and candidate["head_sha"] == expected and
                candidate["repository"]["full_name"] == EXPECTED_REPOSITORY and
                candidate["head_repository"]["full_name"] == EXPECTED_REPOSITORY,
                "The event and immutable public workflow attempt disagree")
    ref = api(f"git/ref/tags/{tag}")["object"]
    if ref["type"] == "tag":
        ref = api(f"git/tags/{ref['sha']}")["object"]
    require(ref["type"] == "commit" and ref["sha"] == expected, "The release tag differs from the public run")
    comparison = api(f"compare/{expected}...main")
    require(comparison["merge_base_commit"]["sha"] == expected and comparison["status"] in ("ahead", "identical"),
            "The release tag is outside public main history")
    jobs = api(f"{workflow_run}/jobs")["jobs"]
    mac_jobs = [job for job in jobs if job["name"] == "macos-arm64"]
    require(len(mac_jobs) == 1 and mac_jobs[0]["status"] == "completed" and
            mac_jobs[0]["conclusion"] == "success" and mac_jobs[0]["head_sha"] == expected and
            mac_jobs[0]["run_attempt"] == attempt, "The exact macOS job did not succeed")
    approved_name = f"anj-cloud-macos-arm64-{run_id}-{attempt}"
    artifacts = api(f"actions/runs/{run_id}/artifacts?name={approved_name}")["artifacts"]
    matches = [artifact for artifact in artifacts if artifact["name"] == approved_name and not artifact["expired"]]
    require(len(matches) == 1, "The exact macOS artifact was not found in the candidate run")
    if retest is not None:
        require(matches[0]["id"] == retest["artifact_id"], "The immutable artifact differs from the audited retest")
    directory = Path(os.environ["RUNNER_TEMP"]) / "anj-reconnect-qa"
    directory.mkdir()
    name = read_artifact(matches[0], directory)
    require(re.fullmatch(rf"anj-cloud-macos-arm64-[0-9A-Za-z._]+\+{code}-{expected[:12]}\.zip", name),
            "The archive name differs from the tag's release identity")
    archive = directory / name
    checksum = sha256(archive)
    if retest is not None:
        require(checksum == retest["archive_sha256"], "The archive differs from the audited retest SHA-256")
    require((directory / (name + ".sha256")).read_text() == f"{checksum}  {name}\n",
            "The archive differs from the Actions checksum")
    candidate_identity = {"target": "macos-arm64", "source_head": expected, "version": version, "version_code": code}
    receipt = json.loads((directory / "build-receipt.json").read_text())
    require(all(receipt.get(key) == value for key, value in candidate_identity.items()) and
            receipt.get("artifact") == name and receipt.get("sha256") == checksum and
            receipt.get("size") == archive.stat().st_size and receipt.get("signature") == "adhoc" and
            receipt.get("repository") == EXPECTED_REPOSITORY and receipt.get("ref") == f"refs/tags/{tag}" and
            receipt.get("run_id") == str(run_id) and receipt.get("run_attempt") == str(attempt),
            "The Actions receipt differs from the exact candidate archive")
    with zipfile.ZipFile(archive) as bundle:
        embedded = json.loads(bundle.read(BUNDLE_RECEIPT))
    require(all(embedded.get(key) == value for key, value in candidate_identity.items()),
            "The bundle receipt differs from the public release tag")
    with Path(os.environ["GITHUB_ENV"]).open("a") as env:
        env.write(f"QA_SOURCE_HEAD={expected}\nQA_ARCHIVE={archive}\nQA_ARCHIVE_SHA256={checksum}\n")
    print(f"Public tag {tag}, source {expected}, run {run_id} attempt {attempt}, artifact ID {matches[0]['id']}, "
          f"ZIP SHA-256 {checksum}")


if __name__ == "__main__":
    main()
