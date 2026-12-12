"""Publish real snapshots between disposable local repositories."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import hashlib
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tool import publish
from deploy import client_version


# What the test profile's host "resolves" to, through the check's test override. Addresses of a public shape are
# put together at run time, so that this source passes the check.
LAN = "10.42.0.12"
RESOLVED = ".".join(("45", "71", "29", "77"))
OTHER_V4 = ".".join(("45", "71", "29", "19"))
OTHER_V6 = ":".join(("2a01", "1234", "", "19"))
SECRET = "ghp_" + "aB3dE6fG9hJ2" * 3


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout.decode().strip()


class PublishSource(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "dev"
        self.checkout.mkdir()
        self.origin = self.root / "development.git"
        self.public = self.root / "public.git"
        self.profile = self.root / "fixture.toml"
        self.host = "gateway.fixture.example"
        self.profile.write_text(f'[gateway]\nhost = "{self.host}"\n[repo]\ngithub = "example-owner/product"\n'
                                'publish_login = "example-owner"\npublish_id = 12345\n')
        env = dict(ANJ_PROFILE=str(self.profile), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   PYTHONDONTWRITEBYTECODE="1", ANJ_GATE_TEST_ADDRESSES=f"{LAN},{RESOLVED}",
                   GIT_AUTHOR_NAME="Fixture writer", GIT_COMMITTER_NAME="Fixture writer",
                   GIT_AUTHOR_EMAIL="writer@development.test", GIT_COMMITTER_EMAIL="writer@development.test",
                   GIT_AUTHOR_DATE="2001-02-03T01:00:00-11:00", GIT_COMMITTER_DATE="2001-02-03T01:00:00-11:00")
        if not shutil.which("gitleaks"):
            # Exercise the gate's scanner/report boundary on runners without gitleaks. The stand-in scanner is
            # found on the path, as gitleaks is: a publish does not accept a scanner named by a variable.
            self.script("bin/gitleaks", """#!/usr/bin/env python3
import json, sys
from pathlib import Path
file = Path(sys.argv[2]) / "record.txt"
if file.exists() and any(line.startswith("ghp_") for line in file.read_text().splitlines()):
    json.dump([{"File": str(file), "StartLine": 2, "RuleID": "github-pat"}], sys.stdout)
    sys.exit(int(sys.argv[sys.argv.index("--exit-code") + 1]))
""")
            env["PATH"] = str(self.root / "bin") + os.pathsep + os.environ["PATH"]
        environment = patch.dict(os.environ, env)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("GITLEAKS", None)
        for bare in (self.origin, self.public):
            git(self.root, "init", "--bare", "-b", "main", str(bare))
        git(self.checkout, "init", "-b", "main")
        git(self.checkout, "remote", "add", "origin", str(self.origin))
        for file in ("tool/publish.py", "tool/export_public.sh", "tool/export_gate.py", "tool/gitleaks.toml",
                     "tool/gate_allowlist.txt", "tool/approved_binaries.txt",
                     "deploy/deployment_profile.py", "deploy/profile.example.toml"):
            path = self.checkout / file
            path.parent.mkdir(exist_ok=True)
            shutil.copy2(publish.ROOT / file, path)
        self.write(client_version.VERSION_PATH, '{"version_code": 187}\n')
        self.write("record.txt", "first\n")
        self.write(".gitignore", "kept.bin\n")
        self.write("kept.bin", "tracked despite ignore\n")
        self.write("docs_sc/private.txt", "private plan\n")
        self.write("executable", "#!/bin/sh\n").chmod(0o755)
        (self.checkout / "alias").symlink_to("record.txt")
        self.first = self.commit()

    def write(self, name, content):
        path = self.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def script(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o755)
        return path

    def commit(self, push=True):
        git(self.checkout, "add", "-f", ".")
        git(self.checkout, "commit", "-m", "Orchid shell drafted this in private")
        if push:
            git(self.checkout, "push", "origin", "HEAD:refs/heads/main")
        return git(self.checkout, "rev-parse", "HEAD")

    def invoke(self, *args, ci=None, ok=True):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = publish.main(args, checkout=self.checkout, ci_reader=ci)
        self.assertEqual(code, 0 if ok else 1, output.getvalue())
        return output.getvalue()

    def source(self, commit, *args, **kwargs):
        return self.invoke("source", commit, "--stand-in-repo", str(self.public), *args, **kwargs)

    def candidate(self):
        self.source(self.first, "--tag", "--rc", "2")
        reviewed = git(self.public, "rev-parse", "main")
        tag = "v" + client_version.release_version(self.public, reviewed)[1] + "-rc.2"
        self.write("qa.txt", "Later qualification-only work\n")
        self.source(self.commit())
        return reviewed, tag, git(self.public, "rev-parse", "main")

    def promote(self, commit, tag, reviewed, *, ci=None, workflow_fields=None, job_fields=None, ok=True):
        project = publish.publish_release.PUBLIC_REPOSITORY
        profile_text = self.profile.read_text()
        self.profile.write_text(profile_text.replace("example-owner/product", project))
        checked_export, publisher_git = publish.checked_export, publish.git

        def verify_export(*args, strict, test_inputs):
            self.assertTrue(strict)
            self.assertFalse(test_inputs)
            # Use the same exporter with its fixture resolver once the command selected its strict path.
            return checked_export(*args, strict=False, test_inputs=True)

        def private_origin(repository, *args, **kwargs):
            if repository == self.checkout and args == ("remote", "get-url", "origin"):
                return "https://github.com/" + project + "-private"
            return publisher_git(repository, *args, **kwargs)

        workflows = list(publish.CANDIDATE_WORKFLOWS)

        def github(endpoint, **kwargs):
            if "/workflows/" in endpoint:
                workflow = endpoint.split("/workflows/", 1)[1].split("/", 1)[0]
                self.assertTrue(endpoint.endswith(f"?branch={tag}&event=push&head_sha={reviewed}&per_page=1"))
                run = dict(head_sha=reviewed, head_branch=tag, event="push", status="completed", conclusion="success",
                           head_repository={"full_name": project, "private": False},
                           id=workflows.index(workflow) + 1, run_attempt=2)
                run.update(workflow_fields or {})
                return {"workflow_runs": [run]}
            _prefix, run, _attempts, attempt, _jobs = endpoint.split("/")[-5:]
            self.assertEqual(attempt, "2")
            return {"jobs": [
                dict(name=name, head_sha=reviewed, status="completed", conclusion="success")
                | (job_fields or {}) for name in publish.CANDIDATE_WORKFLOWS[workflows[int(run) - 1]]
            ]}

        def main_ci(repository, public_commit, deadline):
            self.assertEqual((repository, public_commit), (project, reviewed))
            return "passed" if ci is None else ci()

        try:
            with patch.object(publish, "git", side_effect=private_origin), \
                    patch.object(publish, "public_destination", return_value=self.public), \
                    patch.object(publish, "checked_export", side_effect=verify_export), \
                    patch.object(publish, "github", side_effect=github):
                return self.invoke("promote-rc", commit, tag, reviewed, ci=main_ci, ok=ok)
        finally:
            self.profile.write_text(profile_text)

    def test_promotes_exact_older_public_candidate_and_retries(self):
        reviewed, tag, newer = self.candidate()
        self.assertNotEqual(reviewed, newer)
        final = tag.removesuffix("-rc.2")
        git(self.public, "tag", "-fa", tag, reviewed, "-m", "Reviewed candidate")
        rc_object = git(self.public, "rev-parse", "refs/tags/" + tag)
        result = self.promote(self.first, tag, reviewed)
        self.assertIn(f"Tag {final} points to {reviewed}.", result)
        self.assertEqual(git(self.public, "rev-parse", "main"), newer)
        self.assertEqual(git(self.public, "rev-parse", "refs/tags/" + tag), rc_object)
        self.assertEqual(git(self.public, "rev-parse", "refs/tags/" + final), reviewed)
        self.assertIn("Existing tag", self.promote(self.first, tag, reviewed))
        self.assertEqual(git(self.public, "rev-list", "--all", "--count"), "2")

    def test_promotion_refuses_wrong_tree_commit_version_or_ancestry(self):
        reviewed, tag, newer = self.candidate()
        refs = git(self.public, "show-ref")
        new_private = git(self.checkout, "rev-parse", "HEAD")
        self.assertIn("does not equal", self.promote(new_private, tag, reviewed, ok=False))
        self.assertIn("expected commit", self.promote(self.first, tag, newer, ok=False))
        self.assertEqual(git(self.public, "show-ref"), refs)
        wrong_name = "v2001.02.03.199-rc.2"
        git(self.public, "tag", wrong_name, reviewed)
        self.assertIn("release version", self.promote(self.first, wrong_name, reviewed, ok=False))
        root = git(self.public, "commit-tree", git(self.public, "rev-parse", reviewed + "^{tree}"), "-m", "Outside main")
        git(self.public, "update-ref", "refs/tags/" + tag, root)
        self.assertIn("not on public main", self.promote(self.first, tag, root, ok=False))
        self.assertEqual(set(git(self.public, "tag").splitlines()), {tag, wrong_name})

    def test_promotion_refuses_when_public_checks_are_incomplete(self):
        reviewed, tag, _ = self.candidate()
        refs = git(self.public, "show-ref")
        self.assertIn("Public main CI", self.promote(self.first, tag, reviewed, ci=lambda: "pending", ok=False))
        for fields in ({"head_branch": tag + "9"}, {"head_sha": "a" * 40}, {"event": "workflow_dispatch"},
                       {"conclusion": "failure"}, {"status": "in_progress"}):
            with self.subTest(fields=fields):
                result = self.promote(self.first, tag, reviewed, workflow_fields=fields, ok=False)
                self.assertIn("matching windows-release.yml run has not succeeded", result)
        result = self.promote(self.first, tag, reviewed, job_fields={"conclusion": "skipped"}, ok=False)
        self.assertIn("required windows-release.yml jobs have not succeeded", result)
        self.assertEqual(git(self.public, "show-ref"), refs)

    def test_promotion_refuses_ref_moves_and_a_conflicting_final_tag(self):
        reviewed, tag, newer = self.candidate()
        final_ref = "refs/tags/" + tag.removesuffix("-rc.2")
        git(self.public, "update-ref", final_ref, newer)
        self.assertIn("already identifies a different commit", self.promote(self.first, tag, reviewed, ok=False))
        self.assertEqual(git(self.public, "rev-parse", final_ref), newer)
        git(self.public, "update-ref", "-d", final_ref)

        def move_candidate():
            git(self.public, "tag", "-fa", tag, reviewed, "-m", "Moved tag object, same commit")
            return "passed"

        result = self.promote(self.first, tag, reviewed, ci=move_candidate, ok=False)
        self.assertIn("public refs changed", result)
        self.assertEqual(git(self.public, "tag"), tag)
        self.assertEqual(git(self.public, "rev-parse", "main"), newer)

    def test_promotion_requires_clean_current_development_main(self):
        reviewed, tag, _ = self.candidate()
        file = self.write("untracked.txt", "local edit\n")
        self.assertIn("clean development checkout", self.promote(self.first, tag, reviewed, ok=False))
        file.unlink()
        git(self.checkout, "checkout", "--detach", self.first)
        self.assertIn("current development main", self.promote(self.first, tag, reviewed, ok=False))
        self.assertEqual(git(self.public, "tag"), tag)

    def test_promotion_cannot_overwrite_a_concurrently_created_final_tag(self):
        reviewed, tag, newer = self.candidate()
        final_ref = "refs/tags/" + tag.removesuffix("-rc.2")
        original = publish.git

        def race_before_push(repo, *args, **kwargs):
            if args[0] == "push":
                git(self.public, "update-ref", final_ref, newer)
            return original(repo, *args, **kwargs)

        with patch.object(publish, "git", side_effect=race_before_push):
            result = self.promote(self.first, tag, reviewed, ok=False)
        self.assertIn("Final tag push failed", result)
        self.assertEqual(git(self.public, "rev-parse", final_ref), newer)
        self.assertEqual(git(self.public, "rev-parse", "refs/tags/" + tag), reviewed)

    def test_snapshots_and_metadata(self):
        self.write("record.txt", "second\n")
        second = self.commit()
        self.source(self.first)
        first_public = git(self.public, "rev-parse", "main")
        self.assertEqual(git(self.public, "rev-list", "--all", "--parents"), first_public)
        raw = git(self.public, "cat-file", "commit", first_public)
        author, committer = raw.splitlines()[1:3]
        self.assertRegex(author, r"^author example-owner <12345\+example-owner@users\.noreply\.github\.com> \d+ \+0000$")
        self.assertEqual(committer, author.replace("author ", "committer ", 1))
        date = datetime.fromisoformat(git(self.public, "show", "-s", "--format=%cI", first_public)).date()
        self.assertEqual(raw.split("\n\n", 1)[1], f"Publish {date}\n\nDevelopment commit {self.first}")
        self.assertNotIn("Orchid", raw)
        git(self.checkout, "checkout", "--detach", self.first)
        expected = self.root / "expected"
        subprocess.run([self.checkout / "tool/export_public.sh", expected], check=True, capture_output=True,
                       env=dict(os.environ, ANJ_EXPORT_SOURCE=str(self.root / "elsewhere")))
        self.assertEqual((expected / "EXPORT-MANIFEST.txt").read_text().splitlines()[0],
                         f"source commit: {self.first}")
        (expected / "EXPORT-MANIFEST.txt").unlink()
        git(expected, "init", "-b", "main")
        git(expected, "add", "-f", ".")
        self.assertEqual(git(self.public, "rev-parse", "main^{tree}"), git(expected, "write-tree"))
        git(self.checkout, "checkout", "main")
        self.source(second)
        tip = git(self.public, "rev-parse", "main")
        self.assertEqual(git(self.public, "rev-list", "--parents", "--all"), f"{tip} {first_public}\n{first_public}")
        self.assertIn("No new commit", self.source(second))
        self.assertEqual(git(self.public, "rev-parse", "main"), tip)

    def test_household_values_and_secrets_stop_the_publish(self):
        """Spec #66 row 2: four commits, each refused with path, line and kind, and nothing of the value."""
        self.source(self.first)
        refs = git(self.public, "show-ref")
        for lines, kinds in (([self.host], ["record.txt:2: gateway host", "record.txt:2: household domain"]),
                             ([RESOLVED], ["record.txt:2: gateway address"]),
                             ([OTHER_V4, OTHER_V6], ["record.txt:2: public IPv4", "record.txt:3: public IPv6"]),
                             ([SECRET], ["record.txt:2: gitleaks github-pat"])):
            with self.subTest(kinds=kinds):
                self.write("record.txt", "".join(f"{line}\n" for line in ["first", *lines]))
                result = self.source(self.commit(), ok=False)
                self.assertEqual([line[4:] for line in result.splitlines() if line.startswith("    ")], kinds)
                self.assertIn(f"Export gate: {len(kinds)} finding(s)\nRefused: Export check failed.", result)
                for value in (*lines, "fixture.example"):
                    self.assertNotIn(value, result)
                self.assertEqual(git(self.public, "show-ref"), refs)

    def test_an_image_needs_approval(self):
        """Spec #66 row 3: refused naming the file, published once its digest is on the list."""
        image = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
        (self.checkout / "picture.png").write_bytes(image)
        result = self.source(self.commit(), ok=False)
        self.assertIn("FAIL  binary files (1)\n    picture.png: unapproved binary\n", result)
        self.assertEqual(git(self.public, "for-each-ref"), "")
        with (self.checkout / "tool/approved_binaries.txt").open("a") as approvals:
            approvals.write(f"{hashlib.sha256(image).hexdigest()}  picture.png\n")
        self.assertIn("pass  binary files\n", self.source(self.commit()))
        self.assertEqual(subprocess.check_output(["git", "-C", self.public, "show", "main:picture.png"]), image)

    def test_checkout_and_profile(self):
        self.write("record.txt", "unmerged\n")
        self.assertIn("tracked changes", self.source(self.first, ok=False))
        other = self.commit(push=False)
        self.assertIn("checkout's HEAD", self.source(self.first, ok=False))
        git(self.checkout, "checkout", "--detach", self.first)
        self.assertIn("requested commit", self.source(other, ok=False))
        with patch.dict(os.environ, ANJ_PROFILE=str(publish.deployment_profile.EXAMPLE)):
            self.assertIn("real deployment profile", self.source(self.first, ok=False))
            self.assertIn("real deployment profile", self.invoke("check", ok=False))
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_check_uses_committed_files_and_running_tools(self):
        self.write("record.txt", self.host)
        self.invoke("check")
        self.write("tool/export_public.sh", "#!/bin/sh\nexit 0\n")
        old = self.commit()
        shutil.copy2(publish.ROOT / "tool/export_public.sh", self.checkout / "tool/export_public.sh")
        self.write("record.txt", "clean\n")
        self.commit()
        self.assertIn("record.txt:1: gateway host", self.invoke("check", old, ok=False))
        self.assertIn("record.txt:1: gateway host", self.source(old, ok=False))
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_untracked_publisher_and_wrong_source_manifest(self):
        exporter = self.checkout / "tool/export_public.sh"
        own_checkout = exporter.read_text().replace('cd "$source_dir"', 'cd "$repo"')
        self.assertNotEqual(own_checkout, exporter.read_text())
        exporter.write_text(own_checkout)
        self.commit()
        self.assertIn("export manifest", self.source(self.first, ok=False))
        git(self.checkout, "rm", "--cached", "tool/publish.py")
        git(self.checkout, "commit", "-m", "Earlier tooling")
        git(self.checkout, "push", "origin", "main")
        self.assertIn("must be tracked on main", self.source(self.first, ok=False))
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_ci_failure_retry_and_candidate(self):
        fixed_time = patch.object(publish, "datetime", wraps=datetime)
        clock = fixed_time.start()
        self.addCleanup(fixed_time.stop)
        clock.now.return_value = datetime.fromisoformat("2030-01-02T03:04:05+00:00")

        def failed(repo, commit, deadline):
            self.assertEqual(repo, "example-owner/product")
            self.assertEqual(commit, git(self.public, "rev-parse", "main"))
            return "failed"

        result = self.source(self.first, "--tag", ci=failed, ok=False)
        tip = git(self.public, "rev-parse", "main")
        self.assertIn(f"Published commit {tip}. No tag was made. CI failed.", result)
        candidate = self.source(self.first, "--tag", "--rc", "2", ci=failed, ok=False)
        self.assertIn(f"Published commit {tip}. No tag was made. CI failed.", candidate)
        self.assertEqual(git(self.public, "tag"), "")
        version = client_version.release_version(self.public, tip)[1]
        for flags, suffix in (([], ""), (["--rc", "2"], "-rc.2")):
            result = self.source(self.first, "--tag", *flags, ci=lambda *args: "passed")
            self.assertIn("No new commit", result)
            self.assertEqual(git(self.public, "rev-parse", "refs/tags/v" + version + suffix), tip)
        self.assertEqual(git(self.public, "rev-list", "--all"), tip)
        self.write("record.txt", "later\n")
        result = self.source(self.commit(), "--tag", ok=False)
        later = git(self.public, "rev-parse", "main")
        self.assertIn(f"Published commit {later}. No tag was made. Tag push failed", result)
        self.assertEqual(git(self.public, "rev-parse", "refs/tags/v" + version), tip)

    def test_rejected_push(self):
        hook = self.public / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("Public main push failed", self.source(self.first, ok=False))
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_concurrent_main_advance(self):
        self.source(self.first)
        previous = git(self.public, "rev-parse", "main")
        tree = git(self.public, "rev-parse", "main^{tree}")
        competing = git(self.public, "commit-tree", tree, "-p", previous, "-m", "Concurrent publish")
        self.write("record.txt", "second\n")
        second = self.commit()
        original = publish.git

        def advance_before_push(repo, *args, **kwargs):
            if args[0] == "push":
                git(self.public, "update-ref", publish.MAIN, competing, previous)
            return original(repo, *args, **kwargs)

        with patch.object(publish, "git", side_effect=advance_before_push):
            self.assertIn("Public main push failed", self.source(second, ok=False))
        self.assertEqual(git(self.public, "show-ref"), f"{competing} {publish.MAIN}")

    def test_identity_failure_before_push(self):
        self.profile.write_text(self.profile.read_text().replace('publish_login = "example-owner"',
                                                                'publish_login = "other-owner"'))
        self.assertIn("public identity", self.source(self.first, ok=False))
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_public_tree_keeps_checked_bytes(self):
        self.write(".gitattributes", "*.bin text eol=crlf\n")
        tip = self.commit()
        self.source(tip)
        blob = subprocess.check_output(["git", "-C", self.public, "show", "main:kept.bin"])
        self.assertEqual(blob, b"tracked despite ignore\r\n")

    def test_user_attributes_file_is_not_applied(self):
        settings = self.root / "user-settings"
        (settings / "git").mkdir(parents=True)
        (settings / "git/attributes").write_text("*.txt text eol=crlf\n")
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(settings)):
            self.source(self.first)
        blob = subprocess.check_output(["git", "-C", self.public, "show", "main:record.txt"])
        self.assertEqual(blob, b"first\n")
        self.assertEqual(git(self.public, "rev-parse", "main:record.txt"),
                         git(self.checkout, "rev-parse", f"{self.first}:record.txt"))

    def test_checkout_older_than_commit(self):
        # The newer commit brings a private file together with the rule that keeps it out.
        exporter = self.checkout / "tool/export_public.sh"
        rules = exporter.read_text().replace("  docs/implementation-plan.md\n",
                                             "  docs/implementation-plan.md docs/private-plan2.md\n")
        self.assertNotEqual(rules, exporter.read_text())
        exporter.write_text(rules)
        self.write("docs/private-plan2.md", "kept in development\n")
        newer = self.commit()
        git(self.checkout, "checkout", "--detach", self.first)
        self.assertIn("HEAD or one of its ancestors", self.source(newer, ok=False))
        self.assertEqual(git(self.public, "for-each-ref"), "")
        git(self.checkout, "checkout", "main")
        self.source(newer)
        files = git(self.public, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertIn("record.txt", files)
        self.assertNotIn("docs/private-plan2.md", files)

    def test_check_inputs_by_mode(self):
        called = self.root / "scanner-called"
        substitute = self.script("substitute", f"#!/bin/sh\necho called > {shlex.quote(str(called))}\n")
        self.write("record.txt", f"first\n{SECRET}\n")
        secret = self.commit()
        calls, run = [], subprocess.run

        def answer_for_the_check(command, *args, **kwargs):
            if Path(command[0]).name != "export_public.sh":
                return run(command, *args, **kwargs)
            calls.append(([str(part) for part in command[1:]], kwargs["env"]))
            return subprocess.CompletedProcess(command, 1, "ERROR  stopped by the test\nnot a line of the check\n", "")

        note = "NOTE  a test override replaced the gateway address lookup\n"
        with patch.dict(os.environ, GITLEAKS=str(substitute)):
            # No stand-in: the development fetch is answered here and the check's answer stops the run, so
            # nothing reaches a network. The check is strict and gets neither test input.
            with patch.object(publish, "source_commit", return_value=secret), \
                    patch.object(publish.subprocess, "run", side_effect=answer_for_the_check):
                result = self.invoke("source", secret, ok=False)
            self.assertEqual(result, "ERROR  stopped by the test\n"
                                     "Refused: The export check could not run. Its ERROR line says why.\n")
            (arguments, env), = calls
            self.assertEqual(arguments[1:], ["--source", arguments[2], "--strict"])
            self.assertNotIn("GITLEAKS", env)
            self.assertNotIn("ANJ_GATE_TEST_ADDRESSES", env)
            # Check: not strict, gitleaks from the path, and the override is visible.
            result = self.invoke("check", secret, ok=False)
            self.assertTrue(result.startswith(note), result)
            self.assertIn("record.txt:2: gitleaks github-pat", result)
            self.assertFalse(called.exists())
            # Only a rehearsal against a stand-in takes the named scanner.
            self.assertTrue(self.source(secret).startswith(note))
            self.assertTrue(called.exists())
        with patch.dict(os.environ):
            del os.environ["ANJ_GATE_TEST_ADDRESSES"]
            with patch.object(publish.subprocess, "run", side_effect=answer_for_the_check):
                self.invoke("check", ok=False)
                self.source(self.first, ok=False)
        self.assertEqual([("--strict" in arguments, "GITLEAKS" in env) for arguments, env in calls[1:]],
                         [(False, False), (False, False)])

    def test_scanner_diagnostics_are_not_relayed(self):
        noisy = self.script("noisy", "#!/bin/sh\nprintf 'boom\\n    inner.fixture.example: private text\\n"
                                     "    notes/plan.txt:7: private text\\n' >&2\nexit 2\n")
        unreadable = self.script("unreadable", "#!/bin/sh\necho '    notes/plan.txt:7: private text'\nexit 23\n")
        for scanner, error in ((noisy, "the gitleaks scan failed"), (unreadable, "the gitleaks report could not be read")):
            with self.subTest(error=error), patch.dict(os.environ, GITLEAKS=str(scanner)):
                self.assertEqual(self.source(self.first, ok=False), f"ERROR  {error}\n"
                                 "Refused: The export check could not run. Its ERROR line says why.\n")
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_failure_before_the_check_names_its_step(self):
        git(self.checkout, "update-index", "--add", "--cacheinfo", f"160000,{self.first},vendored")
        (self.checkout / "vendored").mkdir()
        git(self.checkout, "commit", "-m", "Nested repository")
        submodule = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "rm", "--cached", "vendored")
        self.write("EXPORT-MANIFEST.txt/file", "in the manifest's place\n")
        occupied = self.commit(push=False)
        git(self.checkout, "rm", "-r", "EXPORT-MANIFEST.txt")
        (self.checkout / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        blob = git(self.checkout, "hash-object", "-w", "--no-filters", "crlf.txt")
        git(self.checkout, "update-index", "--add", "--cacheinfo", f"100644,{blob},crlf.txt")
        self.write(".gitattributes", "*.txt text\n")
        git(self.checkout, "add", ".gitattributes")
        git(self.checkout, "commit", "-m", "Rewritten on checkout")
        rewritten = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "rm", ".gitattributes")
        self.commit()
        before = "Refused: Export failed before the check: "
        for commit, cause in ((submodule, "a nested git repository or submodule cannot be exported."),
                              (occupied, "could not write the manifest."),
                              (rewritten, "the temporary checkout of the commit shows changed files. "
                                          "A git attribute in the commit may rewrite them.")):
            with self.subTest(cause=cause):
                self.assertEqual(self.source(commit, ok=False), f"{before}{cause}\n")
        # The export script's exits, answered by a stand-in for the script. Its own fixed line is repeated only
        # when that is all it wrote; a tool's text never is, and an exit without the check's final line is no pass.
        copy = "could not copy entry 3 of the listing (git ls-files --deduplicate --cached)"
        stopped = "Refused: Export failed: the check stopped before it reported a result.\n"
        for script, expected in (
                (f"echo 'export_public: {copy}' >&2; exit 66", f"{before}{copy}.\n"),
                ("echo 'cp: cannot stat notes/plan.txt' >&2; echo 'export_public: could not copy entry 3' >&2; exit 66",
                 f"{before}the export script could not read the temporary checkout or copy its files.\n"),
                ("echo 'export_public: could not copy notes/plan.txt' >&2; exit 66",
                 f"{before}the export script could not read the temporary checkout or copy its files.\n"),
                ("echo 'usage: tool/export_public.sh <out-dir>' >&2; exit 64",
                 f"{before}the export script refused its arguments or the temporary checkout.\n"),
                ("exit 65", f"{before}the commit holds a nested git repository or submodule, and the export copies "
                            "files only.\n"),
                ("echo 'export_public: the check could not be started' >&2; exit 3", stopped),
                ("echo 'pass  secret scan'", "pass  secret scan\n" + stopped)):
            with self.subTest(script=script):
                self.write("tool/export_public.sh", f"#!/bin/sh\n{script}\n")
                self.commit()
                self.assertEqual(self.source(self.first, ok=False), expected)
        self.assertEqual(git(self.public, "for-each-ref"), "")

    def test_hostile_git_environment(self):
        home, log = self.root / "home", self.root / "calls"
        hook = self.script("hooks/commit-msg", f"""#!/bin/sh
echo "$(basename "$0") $PWD" >> {shlex.quote(str(log))}
case "$0" in */commit-msg) echo "Reviewed-by: Orchid shell <orchid@development.test>" >> "$1" ;; esac
""")
        for name in ("pre-commit", "prepare-commit-msg", "post-commit", "post-checkout", "pre-push",
                     "reference-transaction", "post-index-change"):
            shutil.copy2(hook, hook.with_name(name))
        signer = self.script("signer", f"""#!/bin/sh
echo "signer $PWD" >> {shlex.quote(str(log))}
cat > /dev/null
echo "[GNUPG:] SIG_CREATED fixture" >&2
printf -- '-----BEGIN PGP SIGNATURE-----\\nfixture\\n-----END PGP SIGNATURE-----\\n'
""")
        template = self.root / "template"
        template.write_text("Template line from the development host\n")
        home.mkdir()
        (home / ".gitconfig").write_text(f"""[core]
\thooksPath = {hook.parent}
[commit]
\tgpgSign = true
\ttemplate = {template}
[gpg]
\tprogram = {signer}
[user]
\tname = Config writer
\temail = config@development.test
""")
        hostile = dict(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), TZ="Pacific/Kiritimati",
                       GIT_AUTHOR_NAME="Hostile author", GIT_AUTHOR_EMAIL="author@development.test",
                       GIT_AUTHOR_DATE="2001-02-03T04:05:06+14:00", GIT_COMMITTER_NAME="Hostile committer",
                       GIT_COMMITTER_EMAIL="committer@development.test",
                       GIT_COMMITTER_DATE="2001-02-03T04:05:06+14:00", GIT_CONFIG_COUNT="2",
                       GIT_CONFIG_KEY_0="commit.gpgSign", GIT_CONFIG_VALUE_0="true",
                       GIT_CONFIG_KEY_1="i18n.commitEncoding", GIT_CONFIG_VALUE_1="ISO-8859-1")
        fixed_time = patch.object(publish, "datetime", wraps=datetime)
        fixed_time.start().now.return_value = datetime.fromisoformat("2030-01-02T03:04:05+00:00")
        self.addCleanup(fixed_time.stop)
        with patch.dict(os.environ, hostile):
            del os.environ["GIT_CONFIG_GLOBAL"]
            # The environment does reach an ordinary commit in the development checkout.
            self.write("record.txt", "second\n")
            second = self.commit()
            development = git(self.checkout, "cat-file", "commit", second)
            for expected in ("author Hostile author <author@development.test>", "gpgsig -----BEGIN PGP SIGNATURE",
                             "encoding ISO-8859-1", "Reviewed-by: Orchid shell", " +1400\n"):
                self.assertIn(expected, development)
            self.assertIn("signer ", log.read_text())
            self.assertIn("commit-msg ", log.read_text())
            log.unlink()
            for commit in (self.first, second):
                self.source(commit)
            raw = subprocess.check_output(["git", "-C", self.public, "cat-file", "commit", "main"]).decode()
            calls = log.read_text().splitlines() if log.exists() else []
        tree, parent = git(self.public, "rev-parse", "main^{tree}"), git(self.public, "rev-parse", "main^")
        who = "example-owner <12345+example-owner@users.noreply.github.com> 1893553445 +0000"
        self.assertEqual(raw, f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\n\n"
                              f"Publish 2030-01-02\n\nDevelopment commit {second}\n")
        self.assertEqual(git(self.public, "cat-file", "commit", parent),
                         f"tree {git(self.public, 'rev-parse', parent + '^{tree}')}\nauthor {who}\ncommitter {who}\n\n"
                         f"Publish 2030-01-02\n\nDevelopment commit {self.first}")
        # Hooks of the development checkout may run for its own status and fetch. No commit, checkout or push
        # hook and no signing ran, and nothing ran in the temporary repositories of the published commits.
        for call in calls:
            name, directory = call.split(" ", 1)
            self.assertIn(name, ("reference-transaction", "post-index-change"), calls)
            self.assertTrue(Path(directory).resolve().is_relative_to(self.checkout.resolve()), calls)


class CheckOutput(unittest.TestCase):
    def relay(self, text):
        output = io.StringIO()
        with redirect_stdout(output):
            result = publish.relay_check(text)
        return result, output.getvalue()

    def test_only_the_documented_line_forms_are_relayed(self):
        documented = ("NOTE  a test override replaced the gateway address lookup\nSKIP  clones/[name withheld]\n"
                      "pass  secret scan\nFAIL  identifier scan (2)\n    notes/plan.txt:7: gateway host\n"
                      "    certs/: household domain in a file or directory name\npass  binary files\n"
                      "Export gate: 2 finding(s)\n")
        self.assertEqual(self.relay(documented), ((2, False), documented))
        other = ("Traceback (most recent call last):\n  File \"notes/plan.txt\", line 7\nWARNING: private text\n"
                 "    notes/plan.txt:7: private text\nidentifier patterns checked: 3\nFAIL  identifier scan\n"
                 "ERROR  private: text\nNOTE  quoted \"text\"\n pass  secret scan\n")
        self.assertEqual(self.relay(other), ((None, False), ""))
        # Finding lines are relayed only directly under a failed section, and only as many as it counts.
        counted = ("FAIL  secret scan (1)\n    record.txt:2: gitleaks github-pat\n    notes/plan.txt: private text\n"
                   "pass  engine paths\n    notes/plan.txt: private text\nExport gate: 1 finding(s)\n"
                   "pass  after the last line\n")
        self.assertEqual(self.relay(counted), ((1, False), "FAIL  secret scan (1)\n    record.txt:2: gitleaks "
                                                           "github-pat\npass  engine paths\nExport gate: 1 finding(s)\n"))
        self.assertEqual(self.relay("ERROR  gitleaks not found\n"), ((None, True), "ERROR  gitleaks not found\n"))


class GitHubCI(unittest.TestCase):
    def test_public_api_identity(self):
        with patch.object(publish, "github", return_value={"login": "Example-Owner", "id": 12345}) as api:
            self.assertEqual(publish.identity({"github": "example-owner/product"}, None),
                             ("Example-Owner", "12345+Example-Owner@users.noreply.github.com"))
            api.assert_called_once_with("users/example-owner")

    def test_ci_workflow_and_its_checks(self):
        sha = "a" * 40
        run = dict(head_sha=sha, status="completed", conclusion="success", check_suite_id=123)
        check = dict(head_sha=sha, status="completed", conclusion="success")
        for runs, checks, expected in (
                ([], [], "pending"), ([dict(run, status="queued")], [], "pending"),
                ([dict(run, conclusion="failure")], [], "failed"), ([run], [], "pending"),
                ([dict(run, conclusion="skipped")], [], "failed"),
                ([run], [dict(check, conclusion="failure")], "failed"), ([run], [check], "passed"),
                ([run], [dict(check, conclusion="skipped"), check], "passed"),
                ([run], [check, dict(check, conclusion="neutral")], "passed"),
                ([run], [dict(check, conclusion="skipped"), dict(check, conclusion="neutral")], "failed"),
                ([run], [check, dict(check, conclusion="cancelled")], "failed"),
                ([run], [check, dict(check, conclusion="timed_out")], "failed"),
                ([run], [check, dict(check, conclusion="action_required")], "failed"),
                ([run], [check, dict(check, status="in_progress", conclusion=None)], "pending")):
            with self.subTest(runs=runs, checks=checks), patch.object(publish, "github", side_effect=[
                {"workflow_runs": runs}, {"total_count": len(checks), "check_runs": checks}
            ]) as api:
                self.assertEqual(publish.ci_status("owner/product", sha, float("inf")), expected)
                self.assertIn("ci.yml/runs?", api.call_args_list[0].args[0])
                self.assertIn(f"head_sha={sha}", api.call_args_list[0].args[0])
                if api.call_count > 1:
                    self.assertIn("check-suites/123/check-runs", api.call_args.args[0])

    def test_success_on_a_later_page_counts(self):
        sha = "a" * 40
        run = dict(head_sha=sha, status="completed", conclusion="success", check_suite_id=123)
        skipped = dict(head_sha=sha, status="completed", conclusion="skipped")
        pages = [{"workflow_runs": [run]}, {"total_count": 101, "check_runs": [skipped] * 100},
                 {"total_count": 101, "check_runs": [dict(skipped, conclusion="success")]}]
        with patch.object(publish, "github", side_effect=pages):
            self.assertEqual(publish.ci_status("owner/product", sha, float("inf")), "passed")

    def test_waiting_limit_and_ssh_options(self):
        self.assertEqual(publish.wait_for_ci.__defaults__, (3600,))
        with tempfile.TemporaryDirectory() as directory:
            key, env = Path(directory) / "key", {}
            key.write_text("")
            remote = publish.public_destination({"github": "owner/product", "publish_key": str(key)}, None, env)
        self.assertEqual(remote, "git@github.com:owner/product.git")
        options = shlex.split(env["GIT_SSH_COMMAND"])
        for option in ("UpdateHostKeys=no", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes"):
            self.assertEqual(options[options.index(option) - 1], "-o")

    def test_pending_ci_times_out(self):
        with patch.object(publish.time, "monotonic", side_effect=[0, 0, 4, 5]), patch.object(publish.time, "sleep"):
            with self.assertRaisesRegex(publish.Refused, "CI timed out"):
                publish.wait_for_ci("owner/product", "a" * 40, lambda *args: "pending", timeout=5)
