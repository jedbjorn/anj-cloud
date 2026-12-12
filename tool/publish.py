#!/usr/bin/env python3
"""Check a development snapshot, publish checked files, or promote a reviewed public candidate."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import client_version, deployment_profile  # noqa: E402
from deploy.release import GITHUB_REPOSITORY, WINDOWS_WORKFLOW, Refused, public_remote  # noqa: E402
from tool import export_gate, publish_release  # noqa: E402

MAIN = "refs/heads/main"
CANDIDATE_TAG = re.compile(r"(v[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]*)-rc\.[1-9][0-9]*")
CANDIDATE_WORKFLOWS = {
    WINDOWS_WORKFLOW: {"Signed Windows x86_64"},
    "client-tag-builds.yml": {"linux-x86_64", "macos-arm64", "android-arm64"},
}
DEFAULT_KEY = "~/.local/share/anj-cloud/publish-key"
# A user-level attributes file (text, eol, ident, filters) must not change the bytes read or written.
NO_USER_ATTRIBUTES = "core.attributesFile=" + os.devnull
# The line forms tool/export_gate.py documents as its output. Nothing else is relayed.
PLAIN = re.compile(r"NOTE  [\w ,:-]+|SKIP  [^\x00-\x1f]+|pass  [\w ]+|ERROR  [\w ]+")
FAILED = re.compile(r"FAIL  [\w ]+ \((\d+)\)")
FINDING = re.compile(r"    [^\x00-\x1f]+: [\w .-]+")
LAST = re.compile(r"Export gate: (\d+) finding\(s\)")
# A failure of tool/export_public.sh itself: one line of its own fixed words, which never hold a path.
SCRIPT_FAILURE = re.compile(r"export_public: ([\w ';()-]+)")
SCRIPT_EXITS = {64: "the export script refused its arguments or the temporary checkout",
                65: "the commit holds a nested git repository or submodule, and the export copies files only",
                66: "the export script could not read the temporary checkout or copy its files"}
# Inputs of the check that only a test may set.
SCANNER, TEST_ADDRESSES = "GITLEAKS", "ANJ_GATE_TEST_ADDRESSES"


def git(repo, *args, env=None, message=None):
    done = subprocess.run(["git", "-c", NO_USER_ATTRIBUTES, "-C", repo, *args], env=env, capture_output=True)
    if done.returncode:
        # Remote diagnostics and local configuration can contain household values.
        raise Refused(message or f"Git {args[0]} failed.")
    return done.stdout.decode("utf-8", "surrogateescape").strip()


def isolated_git_env():
    # The disposable repositories use no local user's filters, URL rewrites, signing or push defaults.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # The counted setting also reaches the git calls of the export script.
    return dict(env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
                GIT_TEMPLATE_DIR="", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="core.attributesFile", GIT_CONFIG_VALUE_0=os.devnull)


def source_commit(checkout, requested, publishing, repository, stand_in, *, current_main=False):
    env = {key: value for key, value in os.environ.items() if not current_main or not key.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    if publishing:
        if git(checkout, "status", "--porcelain", "--untracked-files=" + ("normal" if current_main else "no"), env=env):
            raise Refused("Promotion requires a clean development checkout." if current_main
                          else "Commit or restore tracked changes before publishing.")
        if stand_in is None:
            owner = repository.split("/")[0]
            private = f"{owner}/anj-cloud-private"
            urls = [prefix + private + suffix for prefix in ("https://github.com/", "git@github.com:",
                                                               "ssh://git@github.com/") for suffix in ("", ".git")]
            if git(checkout, "remote", "get-url", "origin", env=env) not in urls:
                raise Refused("The checkout's origin must be the development repository on GitHub.")
        git(checkout, "fetch", "--no-tags", "--no-recurse-submodules", "origin", MAIN, env=env,
            message="Could not fetch development main.")
        main = git(checkout, "rev-parse", "--verify", "FETCH_HEAD^{commit}", env=env)
        if current_main:
            if git(checkout, "rev-parse", "HEAD", env=env) != main:
                raise Refused("Promotion requires the current development main.")
        else:
            git(checkout, "merge-base", "--is-ancestor", "HEAD", main, env=env,
                message="The running checkout's HEAD must be on fetched development main.")
        git(checkout, "ls-files", "--error-unmatch", "--", "tool/publish.py", "tool/export_public.sh",
            "tool/export_gate.py", "tool/gitleaks.toml", "tool/gate_allowlist.txt", "tool/approved_binaries.txt",
            env=env, message="The running publish and export tools and their lists must be tracked on main.")
    if requested is not None and not re.fullmatch(r"[a-fA-F0-9]{4,64}", requested):
        raise Refused("Supply a hexadecimal development commit ID.")
    commit = git(checkout, "rev-parse", "--verify", (requested or "HEAD") + "^{commit}", env=env,
                 message="Cannot resolve the development commit ID.")
    if publishing:
        git(checkout, "merge-base", "--is-ancestor", commit, main, env=env,
            message="The requested commit must be on fetched development main.")
        # The export rules and the check that run must not be older than the files they are applied to.
        git(checkout, "merge-base", "--is-ancestor", commit, "HEAD", env=env,
            message="The requested commit must be the running checkout's HEAD or one of its ancestors.")
    return commit


def relay_check(output):
    """Print the check's own lines. Return its final finding count (None without one) and whether it gave an error."""
    count, error, expected = None, False, 0
    for line in output.splitlines():
        if count is not None:
            break  # the count is the last line of a completed check
        failed, last = FAILED.fullmatch(line), LAST.fullmatch(line)
        if expected and FINDING.fullmatch(line):
            # Only the lines a failed section counts are findings.
            expected -= 1
        elif failed:
            expected = int(failed[1])
        elif last:
            count = int(last[1])
        elif PLAIN.fullmatch(line):
            expected, error = 0, error or line.startswith("ERROR")
        else:
            expected = 0
            continue
        print(line)
    return count, error


def checked_export(checkout, commit, temporary, profile, env, *, strict=False, test_inputs=False):
    """Export the commit with the running checkout's rules and check it. A publish to the public repository is
    strict; test_inputs passes a rehearsal's scanner and address override on to the check."""
    source, export = temporary / "source", temporary / "export"
    failed = "Export failed before the check: "
    git(temporary, "clone", "--quiet", "--shared", "--no-checkout", str(checkout), str(source), env=env,
        message=failed + "could not make a temporary checkout of the commit.")
    git(source, "checkout", "--quiet", "--detach", commit, env=env,
        message=failed + "could not make a temporary checkout of the commit.")
    if (source / "EXPORT-MANIFEST.txt").is_symlink() or (source / ".gitignore").is_symlink():
        raise Refused("The export manifest and .gitignore must not be symbolic links.")
    if git(source, "status", "--porcelain", "--untracked-files=no", env=env):
        raise Refused(failed + "the temporary checkout of the commit shows changed files. "
                      "A git attribute in the commit may rewrite them.")
    # Pin the resolved profile as the exporter changes directory (ANJ_PROFILE may have been relative).
    gate_env = dict(env, ANJ_PROFILE=str(Path(profile["source"]).resolve()))
    if not test_inputs:
        # Check and a publish use gitleaks from the path. Check keeps the address override: the check's NOTE line
        # shows it, and nothing is pushed. A publish to the public repository takes neither.
        for name in (SCANNER, TEST_ADDRESSES) if strict else (SCANNER,):
            gate_env.pop(name, None)
    done = subprocess.run([checkout / "tool/export_public.sh", export, "--source", source,
                           *(["--strict"] if strict else [])], env=gate_env, capture_output=True, text=True,
                          errors="replace")
    # Raw tool diagnostics stay private.
    count, error = relay_check(done.stdout)
    if done.returncode or count != 0:
        if count and done.returncode == 1:
            raise Refused("Export check failed. Review the findings.")
        if error:
            raise Refused("The export check could not run. Its ERROR line says why.")
        if done.returncode in SCRIPT_EXITS:
            # The script names its failed step when that line is all it wrote. Anything else is not repeated.
            stated = SCRIPT_FAILURE.fullmatch(done.stderr.strip())
            raise Refused(failed + (stated[1] if stated else SCRIPT_EXITS[done.returncode]) + ".")
        raise Refused("Export failed: the check stopped before it reported a result.")
    with (export / "EXPORT-MANIFEST.txt").open("rb") as stream:
        if stream.readline() != f"source commit: {commit}\n".encode():
            raise Refused("The export manifest does not identify the requested commit.")
    (export / "EXPORT-MANIFEST.txt").unlink()
    return export


def github(path, timeout=30):
    try:
        done = subprocess.run(["gh", "api", "--hostname", "github.com", path], capture_output=True,
                              timeout=timeout, check=True)
        return json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused("Could not read the GitHub API.") from None


def identity(settings, stand_in):
    owner = settings["github"].split("/")[0]
    login, user_id = settings.get("publish_login"), settings.get("publish_id")
    if login is None and user_id is None:
        if stand_in is not None:
            raise Refused("Provide both public identity fields for a local stand-in.")
        user = github(f"users/{owner}")
        login, user_id = user["login"], user["id"]
    if (not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9-]+", login)
            or login.lower() != owner.lower() or type(user_id) is not int or user_id < 1):
        raise Refused("The public identity must contain the repository owner's login and numeric GitHub ID.")
    return login, f"{user_id}+{login}@users.noreply.github.com"


def ci_status(repository, commit, deadline):
    def read(endpoint):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused("CI timed out.")
        return github(f"repos/{repository}/{endpoint}", timeout=min(30, remaining))

    # A successful unrelated workflow, or one early green job, cannot qualify this commit.
    runs = read(f"actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={commit}&per_page=1")
    if not runs["workflow_runs"]:
        return "pending"
    run = runs["workflow_runs"][0]
    if run["head_sha"] != commit or run["status"] != "completed":
        return "pending"
    if run["conclusion"] != "success":
        return "failed"
    suite = int(run["check_suite_id"])
    page, seen, succeeded = 1, False, False
    while True:
        checks = read(f"check-suites/{suite}/check-runs?filter=latest&per_page=100&page={page}")
        for check in checks["check_runs"]:
            if check["head_sha"] != commit or check["status"] != "completed":
                return "pending"
            # A job that did not apply to this repository or commit is not a failure.
            if check["conclusion"] not in ("success", "skipped", "neutral"):
                return "failed"
            seen, succeeded = True, succeeded or check["conclusion"] == "success"
        if page * 100 >= checks["total_count"]:
            return "pending" if not seen else "passed" if succeeded else "failed"
        page += 1


def wait_for_ci(repository, commit, reader, timeout=3600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = reader(repository, commit, deadline)
        if status == "passed":
            return
        if status != "pending":
            raise Refused("CI failed.")
        time.sleep(max(0, min(10, deadline - time.monotonic())))
    raise Refused("CI timed out.")


def public_destination(settings, stand_in, env):
    address = public_remote(settings["github"], stand_in)
    if stand_in is not None:
        # git -C in an ordinary subdirectory would silently discover its parent's repository.
        if Path(git(address, "rev-parse", "--absolute-git-dir", env=env)) != Path(address).resolve():
            top = git(address, "rev-parse", "--show-toplevel", env=env)
            if Path(top) != Path(address).resolve():
                raise Refused("The stand-in must be a Git repository root.")
        return address
    key = Path(settings.get("publish_key", DEFAULT_KEY)).expanduser()
    if not key.is_absolute() or not key.is_file():
        raise Refused("The public repository deploy key must exist at an absolute path.")
    env["GIT_SSH_COMMAND"] = shlex.join(["ssh", "-F", os.devnull, "-o", "BatchMode=yes", "-o",
                                        "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o",
                                        "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no", "-i", str(key)])
    return f"git@github.com:{settings['github']}.git"


def export_tree(export, env):
    git(export, "init", "--quiet", "--initial-branch=main", env=env)
    # git add must record the exact scanned bytes, even for paths carrying text/filter attributes.
    (export / ".git/info").mkdir(exist_ok=True)
    (export / ".git/info/attributes").write_text("* -text -crlf -ident -filter -working-tree-encoding\n")
    git(export, "add", "--force", "--all", env=env)
    return git(export, "write-tree", env=env)


def publish_tree(export, remote, settings, stand_in, source, env):
    tree = export_tree(export, env)
    listed = git(export, "ls-remote", "--refs", remote, env=env)
    parents = []
    if listed:
        refs = {ref: oid for oid, ref in (line.split("\t") for line in listed.splitlines())}
        if MAIN not in refs:
            raise Refused("The public repository has refs but no main.")
        git(export, "fetch", "--no-tags", remote, MAIN, env=env)
        parent = git(export, "rev-parse", "FETCH_HEAD", env=env)
        if parent != refs[MAIN]:
            raise Refused("Public main advanced during fetch. Retry the publish.")
        if git(export, "rev-parse", f"{parent}^{{tree}}", env=env) == tree:
            print(f"Export equals public main. No new commit. Published commit {parent}.")
            return parent
        parents = ["-p", parent]
    name, email = identity(settings, stand_in)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    author = dict(env, GIT_AUTHOR_NAME=name, GIT_COMMITTER_NAME=name, GIT_AUTHOR_EMAIL=email,
                  GIT_COMMITTER_EMAIL=email, GIT_AUTHOR_DATE=now.isoformat(), GIT_COMMITTER_DATE=now.isoformat())
    message = f"Publish {now.date().isoformat()}\n\nDevelopment commit {source}"
    commit = git(export, "commit-tree", tree, *parents, "-m", message, env=author)
    git(export, "push", remote, f"{commit}:{MAIN}", env=env,
        message="Public main push failed. Check whether main advanced before retrying.")
    print(f"Published commit {commit}.")
    return commit


def publish_tag(export, remote, settings, stand_in, commit, rc, env, reader):
    try:
        _, version = client_version.release_version(export, commit)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused(f"Published commit {commit}. No tag was made. Could not read its release version.") from None
    try:
        tag = f"v{version}" + (f"-rc.{rc}" if rc is not None else "")
        if reader is not None or stand_in is None:
            wait_for_ci(settings["github"], commit, reader or ci_status)
        git(export, "push", remote, f"{commit}:refs/tags/{tag}", env=env,
            message="Tag push failed. Check for an existing tag or a rejected push.")
    except Refused as error:
        raise Refused(f"Published commit {commit}. No tag was made. {error}") from None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise Refused(f"Published commit {commit}. No tag was made. Could not verify CI.") from None
    print(f"Tag {tag} points to {commit}.")


def check_candidate_builds(repository, tag, commit):
    for workflow, required in CANDIDATE_WORKFLOWS.items():
        runs = github(f"repos/{repository}/actions/workflows/{workflow}/runs"
                      f"?branch={tag}&event=push&head_sha={commit}&per_page=1")["workflow_runs"]
        if not runs:
            raise Refused(f"The candidate has no matching {workflow} run.")
        run = runs[0]
        if (run["head_sha"] != commit or run["head_branch"] != tag or run["event"] != "push"
                or run["head_repository"]["full_name"] != repository or run["head_repository"]["private"] is not False
                or run["status"] != "completed" or run["conclusion"] != "success"):
            raise Refused(f"The candidate's matching {workflow} run has not succeeded.")
        run_id, attempt = run["id"], run["run_attempt"]
        if type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1:
            raise Refused("Could not verify the candidate's workflow run identity.")
        jobs = github(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")["jobs"]
        passed = {job["name"] for job in jobs if job["head_sha"] == commit
                  and job["status"] == "completed" and job["conclusion"] == "success"}
        if not required <= passed:
            raise Refused(f"The candidate's required {workflow} jobs have not succeeded.")


def promote_candidate(export, remote, repository, tag, commit, env, reader):
    final = CANDIDATE_TAG.fullmatch(tag)[1]
    rc_ref, final_ref = f"refs/tags/{tag}", f"refs/tags/{final}"
    tree = export_tree(export, env)

    def public_refs():
        listed = git(export, "ls-remote", remote, MAIN, rc_ref, rc_ref + "^{}", final_ref, final_ref + "^{}",
                     env=env, message="Could not read the public candidate and final refs.")
        return {ref: oid for oid, ref in (line.split("\t") for line in listed.splitlines())}

    def peeled(refs, ref):
        return refs.get(ref + "^{}", refs.get(ref))

    refs = public_refs()
    if MAIN not in refs or rc_ref not in refs or peeled(refs, rc_ref) != commit:
        raise Refused("The public candidate ref does not identify the expected commit on public main.")
    if final_ref in refs and peeled(refs, final_ref) != commit:
        raise Refused("The final tag already identifies a different commit.")
    fetched_main, fetched_rc = "refs/anj-publish/main", "refs/anj-publish/candidate"
    git(export, "fetch", "--quiet", "--no-tags", remote, f"{MAIN}:{fetched_main}", f"{rc_ref}:{fetched_rc}", env=env,
        message="Could not fetch public main and the candidate.")
    if (git(export, "rev-parse", fetched_main, env=env) != refs[MAIN]
            or git(export, "rev-parse", fetched_rc, env=env) != refs[rc_ref]
            or git(export, "rev-parse", f"{fetched_rc}^{{commit}}", env=env) != commit):
        raise Refused("Public main or the candidate ref changed during fetch. Retry the promotion.")
    git(export, "merge-base", "--is-ancestor", commit, fetched_main, env=env,
        message="The reviewed candidate is not on public main.")
    if git(export, "rev-parse", f"{commit}^{{tree}}", env=env) != tree:
        raise Refused("The strict export does not equal the public candidate tree.")
    _, version = client_version.release_version(export, commit, env=env)
    if final != f"v{version}":
        raise Refused("The candidate tag does not match the release version in its source.")
    if (reader or ci_status)(repository, commit, time.monotonic() + 120) != "passed":
        raise Refused("Public main CI for the reviewed candidate has not succeeded.")
    check_candidate_builds(repository, tag, commit)
    if public_refs() != refs:
        raise Refused("The public refs changed during verification. Retry the promotion.")
    existing = final_ref in refs
    if not existing:
        # A non-forced push can create this tag or accept an identical concurrent creation.
        git(export, "push", "--no-follow-tags", remote, f"{commit}:{final_ref}", env=env,
            message="Final tag push failed. Verify the public tag before retrying.")
        refs[final_ref] = commit
    if public_refs() != refs:
        raise Refused("The final tag and public refs could not be verified after promotion.")
    print(f"{'Existing tag' if existing else 'Tag'} {final} points to {commit}.")


def interrupt_release(_signal, _frame):
    # A normal termination takes the same rollback path as Ctrl-C.
    raise KeyboardInterrupt


def main(argv=None, *, checkout=ROOT, ci_reader=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check the committed files")
    check.add_argument("commit", nargs="?")
    source = commands.add_parser("source", help="publish a checked snapshot", allow_abbrev=False)
    source.add_argument("commit")
    source.add_argument("--stand-in-repo", type=Path)
    source.add_argument("--tag", action="store_true")
    source.add_argument("--rc", type=int)
    promote = commands.add_parser("promote-rc", help="create the final tag for a reviewed public candidate",
                                  allow_abbrev=False)
    promote.add_argument("commit", metavar="DEVELOPMENT_COMMIT")
    promote.add_argument("candidate", metavar="PUBLIC_RC_TAG")
    promote.add_argument("expected", metavar="EXPECTED_PUBLIC_SHA")
    release = commands.add_parser("release", help="publish a checked assembled release", allow_abbrev=False)
    release.add_argument("directory", type=Path)
    signing = commands.add_parser("configure-signing", help="verify public tag signing settings", allow_abbrev=False)
    signing.add_argument("--apply", action="store_true", help="create the approved public signing configuration")
    args = parser.parse_args(argv)
    promoting = args.command == "promote-rc"
    publishing = args.command in ("source", "promote-rc")
    if args.command == "source" and args.rc is not None and (not args.tag or args.rc < 1):
        parser.error("--rc requires --tag and a positive candidate number")
    if promoting and (not CANDIDATE_TAG.fullmatch(args.candidate) or not re.fullmatch(r"[a-f0-9]{40}", args.expected)):
        parser.error("promote-rc requires a release candidate tag and its full public commit SHA")
    try:
        profile = deployment_profile.load()
        if profile["placeholder"]:
            raise Refused("A real deployment profile is required to check household values.")
        if args.command == "configure-signing":
            if not (checkout / "tool/configure_signing.py").is_file():
                raise Refused("Signing configuration is available in the private development checkout.")
            from tool import configure_signing
            if args.apply:
                source_commit(checkout, None, True, publish_release.PUBLIC_REPOSITORY, None)
                git(checkout, "ls-files", "--error-unmatch", "--", "tool/configure_signing.py",
                    message="The running signing configuration tool must be tracked on development main.")
            configure_signing.configure(profile, apply=args.apply)
            return 0
        if args.command == "release":
            source_commit(checkout, None, True, publish_release.PUBLIC_REPOSITORY, None)
            git(checkout, "ls-files", "--error-unmatch", "--", "tool/publish_release.py", "tool/release_gate.py",
                message="The running release tools must be tracked on development main.")
            previous = signal.signal(signal.SIGTERM, interrupt_release)
            try:
                publish_release.publish(args.directory, profile, isolated_git_env())
            finally:
                signal.signal(signal.SIGTERM, previous)
            return 0
        settings = profile["repo"]
        if not GITHUB_REPOSITORY.fullmatch(settings["github"]):
            raise Refused("Invalid public repository in the deployment profile.")
        if promoting and settings["github"] != publish_release.PUBLIC_REPOSITORY:
            raise Refused("Promotion requires the project's public repository in the deployment profile.")
        stand_in = getattr(args, "stand_in_repo", None)
        commit = source_commit(checkout, args.commit, publishing, settings["github"], stand_in, current_main=promoting)
        with tempfile.TemporaryDirectory(prefix="anj-publish-") as directory:
            env = isolated_git_env()
            export = checked_export(checkout, commit, Path(directory), profile, env,
                                    strict=publishing and stand_in is None,
                                    test_inputs=publishing and stand_in is not None)
            if publishing:
                remote = public_destination(settings, stand_in, env)
                if promoting:
                    promote_candidate(export, remote, settings["github"], args.candidate, args.expected, env, ci_reader)
                else:
                    published = publish_tree(export, remote, settings, stand_in, commit, env)
                    if args.tag:
                        publish_tag(export, remote, settings, stand_in, published, args.rc, env, ci_reader)
    except (Refused, export_gate.GateError) as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print("Refused: could not read the configuration or complete the operation.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
