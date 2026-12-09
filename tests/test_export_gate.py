"""The export check, with an invented profile and injected lookups of the gateway name.

Every host name here is under `.example`. Addresses of a public shape are put together at run time, so that
this source passes the check it tests.
"""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from deploy import golive
from tool import export_gate as gate

REPO = Path(__file__).resolve().parent.parent
HOST = "gateway.family.example"
LAN = "10.42.0.12"                                   # what the system resolver answers (a hosts-file entry)
PROFILE_LAN = "10.42.7.9"                            # the profile's own LAN address
RESOLVED_V4 = ".".join(("45", "71", "29", "77"))     # what the public resolvers answer
RESOLVED_V6 = "2001:db8::17"
OTHER_V4 = ".".join(("45", "71", "29", "19"))        # some other public address
OTHER_V6 = ":".join(("2a01", "1234", "", "19"))
TOKEN = "ghp_" + "aB4kqL9GcF7no2fe5nzJ3Tky91wR6QfxD7AV"
LINE_FORMS = re.compile(r"NOTE  [\w ,:-]+|SKIP  [^\x00-\x1f]+|pass  [\w ]+|FAIL  [\w ]+ \(\d+\)|ERROR  [\w ]+"
                        r"|    [^\x00-\x1f]+: [\w .-]+|Export gate: \d+ finding\(s\)")


def profile_text(host=HOST, export='public_hosts = ["docs.family.example"]\ndeny_regex = ["Internalword"]',
                 lan=PROFILE_LAN, accounts='["sam", "alex"]'):
    text = gate.deployment_profile.EXAMPLE.read_text()
    for old, new in ((gate.deployment_profile.PLACEHOLDER_HOST, host), ("public_hosts = []", export),
                     ('lan_addr = "192.168.0.10"', f'lan_addr = "{lan}"'), ('accounts = ["sam", "alex"]', f"accounts = {accounts}")):
        assert old in text
        text = text.replace(old, new)
    return text


def findings(output):
    return [line[4:] for line in output.splitlines() if line.startswith("    ")]


class GateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "tree"
        self.root.mkdir()
        self.profile = self.tmp / "profile.toml"
        self.profile.write_text(profile_text())
        self.system = Mock(return_value=[LAN])
        self.public = Mock(return_value=[RESOLVED_V4, RESOLVED_V6])
        env = patch.dict(os.environ, ANJ_PROFILE=str(self.profile))
        env.start()
        self.addCleanup(env.stop)
        for name in ("GITLEAKS", gate.TEST_ADDRESSES):
            os.environ.pop(name, None)

    def check(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = gate.main([*args, str(self.root)], system=self.system, public=self.public)
        for line in output.getvalue().splitlines():
            self.assertTrue(LINE_FORMS.fullmatch(line), line)   # only the documented line forms are printed
        return status, output.getvalue()

    def policy(self):
        return gate.Policy.from_profile(gate.deployment_profile.load(), self.system, self.public)

    def kinds(self, line):
        return sorted(gate.line_kinds(line, self.policy()))


class LineRules(GateCase):
    def test_host_addresses_and_shapes_end_to_end(self):
        cases = [
            (HOST, ["gateway host", "household domain"]),
            (LAN, ["gateway address"]),
            (RESOLVED_V4, ["gateway address"]),
            ("[2001:0DB8:0:0:0:0:0:17]:443", ["gateway address"]),
            (f"https://{OTHER_V4}:443/", ["public IPv4"]),
            (f"[{OTHER_V6}]/64", ["public IPv6"]),
            (f"ephemeral.endpoint.{OTHER_V4}", ["public IPv4"]),
            (f"peer:{OTHER_V6}", ["public IPv6"]),
            ("other.branch.FAMILY.example.", ["household domain"]),
            (PROFILE_LAN, ["LAN address"]),
            ("an Internalword here", ["deny_regex"]),
        ]
        for value, expected in cases:
            with self.subTest(kinds=expected):
                (self.root / "sample").write_text(f"heading\n{value}\n")
                status, output = self.check("--strict")
                self.assertEqual(status, 1)
                self.assertNotIn(value, output)
                self.assertEqual(findings(output), [f"sample:2: {kind}" for kind in expected])
                self.assertIn(f"FAIL  identifier scan ({len(expected)})", output)
                self.assertTrue(output.endswith(f"Export gate: {len(expected)} finding(s)\n"))
        self.system.assert_called_with(HOST)
        self.public.assert_called_with(HOST)

    def test_resolved_and_profile_addresses_in_other_spellings(self):
        def backwards(address):
            return ".".join(reversed(address.split(".")))

        padded = ".".join(octet.zfill(3) for octet in RESOLVED_V4.split("."))
        reverse = backwards(RESOLVED_V4)
        for line in (padded, RESOLVED_V4.replace(".", ".0", 1), f"c-{RESOLVED_V4.replace('.', '-')}.isp.example.net",
                     RESOLVED_V4.replace(".", "_"), f"{reverse}.in-addr.arpa", reverse.replace(".", "-"),
                     RESOLVED_V4.replace(".", r"\."), RESOLVED_V4.replace(".", "[.]"), f"::ffff:{RESOLVED_V4}",
                     "010.042.000.012", "ip-10-42-0-12.internal", f"{backwards(LAN)}.in-addr.arpa",
                     "2001:db8:0:0:0:0:0:17", "2001:0db8:0000:0000:0000:0000:0000:0017"):
            with self.subTest(line=line.replace(RESOLVED_V4, "resolved")):
                self.assertIn("gateway address", self.kinds(line))
        for line in ("010.042.007.009", "host-10-42-7-9", backwards(PROFILE_LAN), "10_42_7_9"):
            self.assertIn("LAN address", self.kinds(line))
        # A longer number is another address: refused by shape when public, never as the gateway's.
        for line in (f"1{RESOLVED_V4}", f"{RESOLVED_V4}0", f"1{LAN}", "10.42.0.123", "10.42.7.90"):
            self.assertFalse({"gateway address", "LAN address"} & set(self.kinds(line)))

    def test_zero_padded_public_address_is_refused_by_shape(self):
        for line in (".".join(octet.zfill(3) for octet in OTHER_V4.split(".")), OTHER_V4.replace(".", ".0", 2)):
            self.assertEqual(self.kinds(line), ["public IPv4"])
        self.assertEqual(self.kinds("010.000.000.007 192.000.002.001"), [])

    def test_host_and_domain_with_escaped_or_bracketed_dots(self):
        for line in (r"gateway\.family\.example", "gateway[.]family[.]example", r"^GATEWAY\.family[.]example$"):
            self.assertEqual(self.kinds(line), ["gateway host", "household domain"])
        for line in (r"nas\.family\.example", "nas[.]family[.]example", r"https://gateway\.family\.example/"):
            self.assertIn("household domain", self.kinds(line))
        self.assertEqual(self.kinds(r"https://gateway\.family\.example/"),
                         ["gateway host", "gateway origin", "household domain"])

    def test_a_name_under_the_domain_is_refused_whatever_follows(self):
        for line in ("nas.family.example.conf", "certs/nas.family.example.crt", "nas.family.example-backup.tar",
                     "nas.family.example_access.log", "see nas.family.example.Then", "family.example",
                     "https://family.example.outside.example/", "backup_family.example", "nas.family.example2",
                     # a listed public name is exempt only when it stands alone
                     "docs.family.example.conf", "docs.family.example-backup", "docs.family.example_access.log",
                     "see docs.family.example.Then", "x.docs.family.example", "x-docs.family.example",
                     "see docs.family.example.", "https://DOCS.family.example.:443/path",
                     "x_docs.family.example", "[.]docs.family.example", r"docs.family.example\.conf",
                     "docs.family.example nas.family.example"):
            with self.subTest(line=line):
                self.assertEqual(self.kinds(line), ["household domain"])

    def test_listed_public_names_other_domains_and_unreal_addresses_pass(self):
        for line in ("https://DOCS.family.example:443/path", "see docs.family.example", "(docs.family.example), then",
                     "\u00abdocs.family.example\u00bb \u2014 docs.family.example\u2019s",
                     r"docs[.]family\.example", "user@docs.family.example docs.family.example",
                     "myfamily.example x-family.example family.exampl.test",
                     "192.0.2.1 198.51.100.15 203.0.113.1 2001:db8::12 3fff:fff::1",
                     "10.0.0.7 127.0.0.1 100.64.10.2 169.254.5.7 224.0.0.1 0.0.0.0",
                     ":: ::1 fc00::1 fe80::1%eth1 ff02::1", "version 1.2.3 and 10.4.5.6.7", "internalword"):
            with self.subTest(line=line):
                self.assertEqual(self.kinds(line), [])
        (self.root / "notes").write_text("https://DOCS.family.example:443/path\n192.0.2.1 fe80::1%eth1\n")
        status, output = self.check("--strict")
        self.assertEqual(status, 0)
        self.assertEqual(output, "pass  secret scan\npass  file and directory names\npass  identifier scan\n"
                                 "pass  binary files\npass  engine paths\nExport gate: 0 finding(s)\n")

    def test_a_listed_public_name_is_exempt_only_between_characters_that_end_a_name(self):
        # Letters, digits and marks of any script, "-", "_" and "." on either side make it another name.
        for line in ("\u00e9docs.family.example", "docs.family.example\u00e9", "docs.family.example\u0301",
                     "\u0434docs.family.example", "docs.family.example\u0663", "\u200ddocs.family.example",
                     "docs.family.example\uff3fx", "docs.family.example.", ".docs.family.example"):
            with self.subTest(line=ascii(line)):
                self.assertEqual(self.kinds(line), ["household domain"])
        (self.root / "notes").write_text("\u00e9docs.family.example\ndocs.family.example\u00e9\n", encoding="utf-8")
        status, output = self.check("--strict")
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), ["notes:1: household domain", "notes:2: household domain"])

    def test_no_pattern_is_quadratic_on_one_long_line(self):
        size = 1 << 20
        lines = {"word": "a" * size, "labels": "ab." * (size // 3), "dashes": "a-_" * (size // 3),
                 "digits": "1" * size, "octets": "10." * (size // 3), "zeros": "0" * size, "colons": ":" * size,
                 "groups": "ab:" * (size // 3), "domain": "family.example." * (size // 15),
                 "public": "docs.family.example " * (size // 20), "brackets": "[.]" * (size // 3),
                 "slashes": "\\." * (size // 2), "mixed": "a1.-_:[\\]" * (size // 9)}
        policy = self.policy()
        for name, line in lines.items():
            started = time.monotonic()
            kinds = gate.line_kinds(line, policy)
            self.assertLess(time.monotonic() - started, 5, name)
            self.assertEqual(kinds, {"household domain"} if name == "domain" else set(), name)
        for name in ("word", "labels", "octets"):
            (self.root / name).write_text(lines[name] + HOST)
        started = time.monotonic()
        status, output = self.check()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), [f"{name}:1: {kind}" for name in ("labels", "octets", "word")
                                            for kind in ("gateway host", "household domain")])

    def test_secret(self):
        (self.root / "notes").write_text(f'header\napi_token = "{TOKEN}"\n')
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertIn("FAIL  secret scan (1)\n    notes:2: gitleaks github-pat\n", output)
        self.assertNotIn(TOKEN, output)
        self.assertEqual([str(hit) for hit in gate.secret_scan_items([("bundle/notes", f'token = "{TOKEN}"')], self.policy())],
                         ["bundle/notes:1: gitleaks github-pat"])

    def test_release_caller_can_omit_selected_profile_labels(self):
        profile = gate.deployment_profile.load()
        profile["release"]["key_id"] = "invented-release-id"
        policy = gate.Policy.from_profile(profile, self.system, self.public)
        items = [("bundle/notes", f"invented-release-id\n{HOST}")]
        self.assertIn("bundle/notes:1: release key id", map(str, gate.scan_items(items, policy, [], set())))
        hits = gate.scan_items(items, policy, [], set(), omit_labels={"release key id"})
        self.assertEqual([str(hit) for hit in hits], ["bundle/notes:2: gateway host", "bundle/notes:2: household domain"])
        self.assertEqual({hit.section for hit in hits}, {"identifier scan"})


class NamesAndFiles(GateCase):
    def test_a_value_in_a_file_or_directory_name_is_refused_without_the_name(self):
        def tree(path, *, link=False, directory=False):
            shutil.rmtree(self.root)
            target = self.root / path
            target.parent.mkdir(parents=True)
            if link:
                target.symlink_to("readme")
            elif directory:
                target.mkdir()
            else:
                target.write_text("clean\n")

        cases = [
            (dict(path="certs/nas.family.example.pem"), ["certs/: household domain in a file or directory name"]),
            (dict(path=HOST), ["./: gateway host in a file or directory name",
                               "./: household domain in a file or directory name"]),
            (dict(path=f"logs/day/log-{RESOLVED_V4}.txt"), ["logs/day/: gateway address in a file or directory name"]),
            (dict(path=f"logs/{OTHER_V4}/a/b.txt"), ["logs/: public IPv4 in a file or directory name"]),
            (dict(path=f"links/{HOST}", link=True), ["links/: gateway host in a file or directory name",
                                                    "links/: household domain in a file or directory name"]),
            (dict(path=f"empty/{HOST}", directory=True), ["empty/: gateway host in a file or directory name",
                                                         "empty/: household domain in a file or directory name"]),
            (dict(path="notes/Internalword.md"), ["notes/: deny_regex in a file or directory name"]),
            (dict(path="odd/line\nbreak"), ["odd/: unprintable character in a file or directory name"]),
        ]
        for options, expected in cases:
            with self.subTest(expected=expected):
                tree(**options)
                status, output = self.check()
                self.assertEqual(status, 1)
                self.assertEqual(findings(output), expected)
                self.assertIn(f"FAIL  file and directory names ({len(expected)})", output)
                for part in options["path"].split("/")[-1:] + [HOST, RESOLVED_V4, OTHER_V4, "family"]:
                    self.assertNotIn(part, output)

    def test_content_findings_below_a_refused_name_withhold_the_name(self):
        (self.root / "hosts" / HOST / "deep").mkdir(parents=True)
        (self.root / "hosts" / HOST / "deep" / "notes").write_text(f'{OTHER_V4}\ntoken = "{TOKEN}"\n')
        (self.root / "hosts" / HOST / "image").write_bytes(b"\0")
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), [
            "hosts/[name withheld]:2: gitleaks github-pat",
            "hosts/: gateway host in a file or directory name", "hosts/: household domain in a file or directory name",
            "hosts/[name withheld]:1: public IPv4", "hosts/[name withheld]: unapproved binary"])
        self.assertNotIn("family", output)

    def test_a_name_exemption_clears_a_false_hit_in_a_name(self):
        (self.root / "notes").mkdir()
        (self.root / "notes" / "Internalword.md").write_text("clean\n")
        policy = self.policy()
        rule = (re.compile(r"^notes/Internalword\.md$"), re.compile(r"^notes/Internalword\.md$"))
        self.assertEqual(gate.scan_items(gate.directory_items(self.root), policy, [rule], set()), [])
        self.assertEqual(len(gate.scan_items(gate.directory_items(self.root), policy, [], set())), 1)

    def test_symlink_target_is_checked_as_text(self):
        (self.root / "link").symlink_to(f"/srv/{HOST}/data")
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), ["link:1: gateway host", "link:1: household domain"])

    def test_ignore_file_of_the_scanner_is_never_honoured(self):
        (self.root / "notes").write_text(f'header\napi_token = "{TOKEN}"\n')
        ignore = f"{self.root}/notes:github-pat:2\n"
        elsewhere = self.tmp / "cwd"
        elsewhere.mkdir()
        (elsewhere / ".gitleaksignore").write_text(ignore)
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(elsewhere)
        status, output = self.check()
        self.assertEqual((status, findings(output)), (1, ["notes:2: gitleaks github-pat"]))
        os.chdir(before)
        # Inside the tree the file is itself refused, and the secret is still found.
        (self.root / ".gitleaksignore").write_text(ignore)
        (self.root / "sub").mkdir()
        (self.root / "sub" / ".gitleaksignore").write_text("anything\n")
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), ["notes:2: gitleaks github-pat", ".gitleaksignore: secret scan ignore file",
                                            "sub/.gitleaksignore: secret scan ignore file"])
        self.assertIn("FAIL  secret scan (3)", output)

    def test_the_two_list_files_are_checked_for_household_values_only(self):
        (self.root / "tool").mkdir()
        allow, approvals = self.root / "tool" / "gate_allowlist.txt", self.root / "tool" / "approved_binaries.txt"
        allow.write_text(f"# exempt shapes and words\n^a$\t^{re.escape(OTHER_V4)} {OTHER_V6} Internalword$\n")
        approvals.write_text("0" * 64 + f"  images/Internalword-{OTHER_V4}.png\n")
        self.assertEqual(self.check()[0], 0)
        (self.root / "other.txt").write_text(f"{OTHER_V4} Internalword\n")   # the same line anywhere else
        self.assertEqual(findings(self.check()[1]), ["other.txt:1: deny_regex", "other.txt:1: public IPv4"])
        (self.root / "other.txt").unlink()
        allow.write_text(f"^a$\t^{re.escape(HOST)}$\n^a$\t{PROFILE_LAN}\n")
        approvals.write_text("0" * 64 + f"  images/nas.family.example.png\n" + "1" * 64 + f"  {RESOLVED_V4}.png\n")
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), [
            "tool/approved_binaries.txt:1: household domain", "tool/approved_binaries.txt:2: gateway address",
            "tool/gate_allowlist.txt:1: gateway host", "tool/gate_allowlist.txt:1: household domain",
            "tool/gate_allowlist.txt:2: LAN address"])

    def test_lists_are_read_beside_the_check_not_from_the_tree(self):
        data = b"\x89PNG\r\n\x1a\n" + bytes(range(32))
        (self.root / "image.png").write_bytes(data)
        (self.root / "tool").mkdir()
        (self.root / "tool" / "approved_binaries.txt").write_text(hashlib.sha256(data).hexdigest() + "  image.png\n")
        status, output = self.check()
        self.assertEqual((status, findings(output)), (1, ["image.png: unapproved binary"]))
        self.assertIn("FAIL  binary files (1)", output)
        lists = self.tmp / "lists"
        lists.mkdir()
        (lists / "approved_binaries.txt").write_text(hashlib.sha256(data).hexdigest() + "  old-name.png\n")
        for name in ("gate_allowlist.txt", "gitleaks.toml"):
            shutil.copyfile(gate.HERE / name, lists / name)
        with patch.object(gate, "HERE", lists):
            self.assertEqual(self.check()[0], 0)
            (self.root / "image.png").write_bytes(data + b"changed")
            self.assertEqual(self.check()[0], 1)
            (lists / "approved_binaries.txt").unlink()
            status, output = self.check()
            self.assertEqual((status, output), (1, "ERROR  the binary approval list could not be read\n"))
        self.assertEqual([str(hit) for hit in gate.scan_items([("non-utf8", b"\xff")], self.policy(), [], [])],
                         ["non-utf8: unapproved binary"])

    def test_household_values_are_searched_in_the_bytes_of_every_binary(self):
        lists = self.tmp / "lists"
        lists.mkdir()
        for name in ("gate_allowlist.txt", "gitleaks.toml"):
            shutil.copyfile(gate.HERE / name, lists / name)
        head = b"\x89PNG\r\n\x1a\n\0\0"
        cases = [(HOST.encode(), ["gateway host", "household domain"]),
                 (HOST.upper().encode("utf-16-le"), ["gateway host", "household domain"]),
                 (b"x" + HOST.encode("utf-16-be"), ["gateway host", "household domain"]),
                 (b"xyz" + "nas.family.example".encode("utf-16-le"), ["household domain"]),
                 (RESOLVED_V4.encode("utf-16-le"), ["gateway address"]),
                 (PROFILE_LAN.encode(), ["LAN address"]),
                 # the address-shape rule and the deny list read text only
                 (f"{OTHER_V4} Internalword docs.family.example".encode(), [])]
        for payload, expected in cases:
            with self.subTest(expected=expected, size=len(payload)):
                data = head + payload + b"\0\xff\0"
                (self.root / "image.png").write_bytes(data)
                unapproved = self.check()[1]
                self.assertEqual(findings(unapproved), ["image.png: unapproved binary"] +
                                 [f"image.png: {kind} in binary content" for kind in expected])
                (lists / "approved_binaries.txt").write_text(hashlib.sha256(data).hexdigest() + "  image.png\n")
                with patch.object(gate, "HERE", lists):
                    status, output = self.check()
                self.assertEqual(status, int(bool(expected)))
                self.assertEqual(findings(output), [f"image.png: {kind} in binary content" for kind in expected])
                self.assertNotIn("family", output)
        # A chance match in reviewed bytes is cleared by a line that names the path and the kind.
        # (see also the next test: an IPv6 address in the bytes, in any spelling)
        items = [("image.png", head + PROFILE_LAN.encode() + b" nas.family.example")]
        rule = (re.compile(r"^image\.png$"), re.compile(r"^LAN address in binary content$"))
        self.assertEqual([str(hit) for hit in gate.scan_items(items, self.policy(), [rule], {hashlib.sha256(items[0][1]).hexdigest()})],
                         ["image.png: household domain in binary content"])

    def test_an_address_in_the_bytes_of_a_binary_is_found_in_any_spelling(self):
        self.profile.write_text(profile_text(lan="fd12:3456::9"))
        lists = self.tmp / "lists"
        lists.mkdir()
        for name in ("gate_allowlist.txt", "gitleaks.toml"):
            shutil.copyfile(gate.HERE / name, lists / name)
        head = b"\x89PNG\r\n\x1a\n\0\0"
        padded = ".".join(octet.zfill(3) for octet in RESOLVED_V4.split("."))
        cases = [("2001:db8:0:0:0:0:0:17".encode(), "gateway address"),            # resolved: 2001:db8::17
                 ("2001:DB8:0:0::17".encode("utf-16-le"), "gateway address"),
                 (b"x" + "2001:0db8::0:017".encode("utf-16-be"), "gateway address"),
                 (b"xyz" + "[2001:db8:0::17]:443".encode("utf-16-le"), "gateway address"),
                 ("fd12:3456:0:0:0::9".encode(), "LAN address"),
                 (padded.encode("utf-16-le"), "gateway address"), (padded.replace(".", ".0").encode(), "gateway address"),
                 # bytes around a value are noise: a letter or digit that touches it does not hide it
                 (b"ab" + b"2001:db8:0:0:0:0:0:17" + b"f0", "gateway address"), (b"7" + b"fd12:3456:0::9" + b"c", "LAN address"),
                 (b"9" + padded.encode() + b"4", "gateway address"), (b"1" + RESOLVED_V4.encode() + b"0", "gateway address")]
        self.assertEqual(self.kinds("2001:db8:0:0:0:0:0:17 fd12:3456:0:0:0::9"), ["LAN address", "gateway address"])
        for payload, kind in cases:
            with self.subTest(kind=kind, size=len(payload)):
                data = head + payload + b"\0\xff\0"
                (self.root / "image.png").write_bytes(data)
                (lists / "approved_binaries.txt").write_text(hashlib.sha256(data).hexdigest() + "  image.png\n")
                with patch.object(gate, "HERE", lists):
                    status, output = self.check("--strict")
                self.assertEqual((status, findings(output)), (1, [f"image.png: {kind} in binary content"]))
        # Another address, and the documentation range in general, is not the household's.
        data = head + b"2001:db8:0:0:0:0:0:18 fd12:3456::8" + b"\0"
        (self.root / "image.png").write_bytes(data)
        (lists / "approved_binaries.txt").write_text(hashlib.sha256(data).hexdigest() + "  image.png\n")
        with patch.object(gate, "HERE", lists):
            self.assertEqual(self.check("--strict")[0], 0)

    def test_the_address_pass_over_a_large_binary_is_fast(self):
        data = os.urandom(4 << 20) + b" 2001:db8:0:0:0:0:0:17 "
        started = time.monotonic()
        kinds = gate.binary_kinds(data, self.policy())
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(kinds, {"gateway address"})

    def test_engine_paths_and_unsupported_files(self):
        (self.root / "sc").touch()
        status, output = self.check()
        self.assertEqual((status, findings(output)), (1, ["sc: engine or agent path present"]))
        self.assertIn("FAIL  engine paths (1)", output)
        os.mkfifo(self.root / "pipe")
        self.assertEqual(self.check(), (1, "ERROR  the checked tree holds an unsupported file type\n"))


class ProfilesAndLookups(GateCase):
    def test_a_missing_named_profile_is_an_error(self):
        with patch.dict(os.environ, ANJ_PROFILE=str(self.tmp / "absent.toml")):
            for args in ((), ("--strict",)):
                self.assertEqual(self.check(*args), (1, "ERROR  ANJ_PROFILE names a missing file\n"))
        self.system.assert_not_called()

    def test_placeholder_profile_runs_the_independent_rules_and_says_so(self):
        (self.root / "snapshot").write_bytes(b"\0")
        (self.root / "sc").touch()
        (self.root / "notes").write_text(f'{OTHER_V4}\ntoken = "{TOKEN}"\n{HOST}\n')
        with patch.dict(os.environ, ANJ_PROFILE=str(gate.deployment_profile.EXAMPLE)):
            status, output = self.check()
            self.assertEqual(status, 1)
            self.assertTrue(output.startswith("NOTE  household values were NOT checked: no real deployment profile\n"))
            self.assertEqual(findings(output), ["notes:2: gitleaks github-pat", "notes:1: public IPv4",
                                                "snapshot: unapproved binary", "sc: engine or agent path present"])
            shutil.rmtree(self.root)
            self.root.mkdir()
            self.assertEqual(self.check()[0], 0)
            self.assertEqual(self.check("--strict"), (1, "ERROR  strict mode needs a real deployment profile with a "
                                                         "gateway host under a domain\n"))
            self.assertEqual(self.check("--require-profile")[0], 1)
        self.system.assert_not_called()
        self.public.assert_not_called()

    def test_placeholder_host_with_own_values_applies_them_and_names_the_gap(self):
        self.profile.write_text(profile_text(host=gate.deployment_profile.PLACEHOLDER_HOST,
                                             accounts='["sam", "alex", "quillon"]'))
        (self.root / "notes").write_text(f"Internalword\nuser quillon\n{PROFILE_LAN}\nnas.family.example\n")
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertTrue(output.startswith("NOTE  gateway host, gateway addresses and household domain were NOT checked: "
                                          "the profile keeps the placeholder host\n"))
        self.assertEqual(findings(output), ["notes:1: deny_regex", "notes:2: household account", "notes:3: LAN address"])
        self.assertEqual(self.check("--strict")[0], 1)
        self.system.assert_not_called()

    def test_host_without_a_domain_says_the_domain_rule_did_not_run(self):
        self.profile.write_text(profile_text(host="homegateway"))
        (self.root / "notes").write_text(f"ssh homegateway\n{RESOLVED_V4}\nnas.family.example\n")
        status, output = self.check()
        self.assertEqual(status, 1)
        self.assertTrue(output.startswith("NOTE  the household domain rule did NOT run: the gateway host has no domain\n"))
        self.assertEqual(findings(output), ["notes:1: gateway host", "notes:2: gateway address"])
        self.assertEqual(self.check("--strict")[0], 1)
        self.assertTrue(self.check("--strict")[1].startswith("ERROR  strict mode needs"))

    def test_two_label_host_is_its_own_domain(self):
        self.profile.write_text(profile_text(host="family.example", export="public_hosts = []"))
        self.assertEqual(self.kinds("nas.family.example"), ["gateway host", "household domain"])
        self.assertEqual(self.kinds("nas[.]family[.]example.conf"), ["gateway host", "household domain"])
        self.assertEqual(self.kinds("other.example myfamily.example.test"), ["gateway host"])

    def test_failed_lookups_fail_the_check_in_fixed_words(self):
        system_failed = "ERROR  the system lookup of the gateway name failed\n"
        public_failed = "ERROR  the public lookup of the gateway name failed or returned no public address\n"
        cases = [(dict(side_effect=OSError(HOST)), {}, system_failed), (dict(return_value=[]), {}, system_failed),
                 (dict(return_value=["not an address"]), {}, system_failed),
                 ({}, dict(side_effect=RuntimeError(HOST)), public_failed), ({}, dict(return_value=[]), public_failed),
                 # the public resolvers must name a public address: a LAN or documentation answer is a failure
                 ({}, dict(return_value=[LAN, RESOLVED_V6]), public_failed)]
        for system, public, expected in cases:
            with self.subTest(expected=expected):
                self.system.configure_mock(**{"side_effect": None, "return_value": [LAN], **system})
                self.public.configure_mock(**{"side_effect": None, "return_value": [RESOLVED_V4], **public})
                self.assertEqual(self.check(), (1, expected))

    def test_public_lookup_asks_every_public_resolver_for_both_record_types(self):
        answers = {("A", golive.PUBLIC_RESOLVERS[0]): [RESOLVED_V4], ("A", golive.PUBLIC_RESOLVERS[1]): [OTHER_V4],
                   ("AAAA", golive.PUBLIC_RESOLVERS[0]): [RESOLVED_V6], ("AAAA", golive.PUBLIC_RESOLVERS[1]): []}
        asked = []

        def runner(argv, **_):
            record, host, resolver = argv[-3], argv[-2], argv[-1].lstrip("@")
            asked.append((record, host, resolver))
            if (record, resolver) not in answers:
                return Mock(returncode=0, stdout=";; ->>HEADER<<- opcode: QUERY, status: SERVFAIL, id: 1\n")
            lines = [f"{host}. 60 IN CNAME alias.example.", *(f"alias.example. 60 IN {record} {value}"
                                                           for value in answers[record, resolver])]
            return Mock(returncode=0, stdout=";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n" + "\n".join(lines))

        self.assertEqual(gate.public_lookup(HOST, runner), {RESOLVED_V4, OTHER_V4, RESOLVED_V6})
        self.assertEqual(sorted(asked), sorted((record, HOST, resolver) for record in ("A", "AAAA")
                                               for resolver in golive.PUBLIC_RESOLVERS))
        del answers["AAAA", golive.PUBLIC_RESOLVERS[1]]      # one resolver without an answer fails the lookup
        with self.assertRaises(golive.CheckFailed):
            gate.public_lookup(HOST, runner)
        # The union of both lookups is refused: here the LAN answer and both public answers.
        self.public.return_value = [RESOLVED_V4, OTHER_V4]
        for line in (LAN, RESOLVED_V4, OTHER_V4):
            self.assertEqual(self.kinds(line), ["gateway address"])

    def test_scanner_errors_never_quote_its_diagnostics(self):
        result = Mock(returncode=1, stderr=HOST.encode(), stdout=HOST.encode())
        with patch.object(gate.subprocess, "run", return_value=result):
            self.assertEqual(self.check(), (1, "ERROR  the gitleaks scan failed\n"))
        result = Mock(returncode=23, stderr=b"", stdout=HOST.encode())
        with patch.object(gate.subprocess, "run", return_value=result):
            self.assertEqual(self.check(), (1, "ERROR  the gitleaks report could not be read\n"))
        with patch.object(gate.shutil, "which", return_value=None):
            self.assertEqual(self.check(), (1, "ERROR  gitleaks not found\n"))

    def test_an_unexpected_failure_prints_fixed_words_only(self):
        with patch.object(gate, "scan_items", side_effect=RuntimeError(HOST)):
            self.assertEqual(self.check(), (1, "ERROR  the check failed unexpectedly\n"))


class StrictAndTestOverride(GateCase):
    """The check as a child process, the way the publish command and its tests run it."""

    def run_gate(self, *args, **env):
        base = {key: value for key, value in os.environ.items() if key not in ("GITLEAKS", gate.TEST_ADDRESSES)}
        done = subprocess.run([sys.executable, str(REPO / "tool" / "export_gate.py"), *args, str(self.root)],
                              env={**base, "ANJ_PROFILE": str(self.profile), **env}, capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    def test_override_replaces_the_lookup_and_says_so(self):
        (self.root / "notes").write_text(f"{LAN}\n{RESOLVED_V4}\n")
        status, output = self.run_gate(**{gate.TEST_ADDRESSES: f"{LAN}, {RESOLVED_V4}"})
        self.assertEqual(status, 1)
        self.assertTrue(output.startswith("NOTE  a test override replaced the gateway address lookup\n"))
        self.assertEqual(findings(output), ["notes:1: gateway address", "notes:2: gateway address"])
        (self.root / "notes").write_text("clean\n")
        self.assertEqual(self.run_gate(**{gate.TEST_ADDRESSES: LAN})[0], 0)
        for value in ("", "not-an-address", f"{LAN},nonsense"):
            self.assertEqual(self.run_gate(**{gate.TEST_ADDRESSES: value}),
                             (1, "ERROR  the test override holds no valid address\n"))

    def test_strict_refuses_the_override_and_a_substitute_scanner(self):
        self.assertEqual(self.run_gate("--strict", **{gate.TEST_ADDRESSES: LAN}),
                         (1, "ERROR  a test override is not accepted in strict mode\n"))
        for option in ("--strict", "--require-profile"):
            with patch.dict(os.environ, GITLEAKS="/bin/true"):
                self.assertEqual(self.check(option), (1, "ERROR  the GITLEAKS variable is not accepted in strict mode\n"))
        (self.root / "notes").write_text(f'token = "{TOKEN}"\n')
        with patch.dict(os.environ, GITLEAKS="/bin/true"):
            self.assertEqual(self.check()[0], 0)      # outside strict mode a test may substitute the scanner
        self.assertEqual(self.check("--strict")[0], 1)

    def test_usage_error_exits_1(self):
        done = subprocess.run([sys.executable, str(REPO / "tool" / "export_gate.py")], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("usage error", done.stderr)


class ExportScript(unittest.TestCase):
    """tool/export_public.sh: the source option, strict, and lint on a nested repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("GITLEAKS", gate.TEST_ADDRESSES) and not key.startswith("GIT_")}
        self.env.update(ANJ_PROFILE=str(gate.deployment_profile.EXAMPLE), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1")

    def git(self, directory, *args):
        done = subprocess.run(["git", "-C", str(directory), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", "init.defaultBranch=main", *args], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def checkout(self, name, files):
        directory = self.tmp / name
        directory.mkdir()
        self.git(directory, "init", "--quiet")
        for path, text in files.items():
            (directory / path).parent.mkdir(parents=True, exist_ok=True)
            (directory / path).write_text(text)
        self.git(directory, "add", "--all")
        self.git(directory, "commit", "--quiet", "-m", "fixture")
        return directory

    def export(self, script, *args, **env):
        done = subprocess.run([str(script), *args], env={**self.env, **env}, capture_output=True, text=True, cwd=self.tmp)
        return done.returncode, done.stdout, done.stderr

    def test_source_names_another_clean_checkout_and_this_checkout_checks_it(self):
        script = REPO / "tool" / "export_public.sh"
        source = self.checkout("source", {"README.md": "clean\n", "docs/notes.txt": "clean\n", "sc": "private\n",
                                          "tool/approved_binaries.txt": "not the list that is used\n"})
        status, output, _ = self.export(script, "out", "--source", str(source))
        self.assertEqual(status, 0, output)
        self.assertTrue(output.endswith("Export gate: 0 finding(s)\n"))
        out = self.tmp / "out"
        self.assertEqual(sorted(path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()),
                         ["EXPORT-MANIFEST.txt", "README.md", "docs/notes.txt", "tool/approved_binaries.txt"])
        manifest = (out / "EXPORT-MANIFEST.txt").read_text()
        self.assertTrue(manifest.startswith(f"source commit: {self.git(source, 'rev-parse', 'HEAD')}\n"))
        # A finding in the source checkout stops it; a dirty or wrong source is refused before the check.
        (source / "docs/notes.txt").write_text(f"{OTHER_V4}\n")
        self.assertEqual(self.export(script, "dirty", "--source", str(source))[0], 64)
        self.git(source, "commit", "--quiet", "-am", "address")
        status, output, _ = self.export(script, "refused", "--source", str(source))
        self.assertEqual(status, 1)
        self.assertEqual(findings(output), ["docs/notes.txt:1: public IPv4"])
        self.assertEqual(self.export(script, "sub", "--source", str(source / "docs"))[0], 64)
        self.assertEqual(self.export(script, "none", "--source", str(self.tmp / "absent"))[0], 64)
        # No environment variable selects the source.
        status, output, _ = self.export(script, "variable", "--source", str(source), ANJ_EXPORT_SOURCE=str(self.tmp))
        self.assertEqual(findings(output), ["docs/notes.txt:1: public IPv4"])

    def test_strict_is_passed_on_and_bad_arguments_are_refused(self):
        script = REPO / "tool" / "export_public.sh"
        source = self.checkout("source", {"README.md": "clean\n"})
        status, output, _ = self.export(script, "out", "--strict", "--source", str(source))
        self.assertEqual((status, output), (1, "ERROR  strict mode needs a real deployment profile with a gateway host "
                                               "under a domain\n"))
        for args in ((), ("--strict",), ("out2", "--source"), ("out2", "--unknown"), ("out2", "extra"),
                     ("--lint-working-tree", "--strict"), ("--lint-working-tree", "out2")):
            status, output, error = self.export(script, *args)
            self.assertEqual((status, output), (64, ""), args)
            self.assertIn("usage: tool/export_public.sh", error)
            self.assertFalse((self.tmp / "out2").exists())

    def work_checkout(self, extra=None):
        """A checkout that holds its own copy of the export tools, as the development repository does."""
        files = {f"tool/{name}": (REPO / "tool" / name).read_text() for name in
                 ("export_public.sh", "export_gate.py", "gate_allowlist.txt", "approved_binaries.txt", "gitleaks.toml")}
        files.update({f"deploy/{name}": (REPO / "deploy" / name).read_text() for name in
                      ("deployment_profile.py", "profile.example.toml")})
        files[".gitignore"] = "__pycache__/\n"
        files.update(extra or {})
        work = self.checkout("work", files)
        (work / "tool" / "export_public.sh").chmod(0o755)
        self.git(work, "commit", "--quiet", "-am", "executable")
        return work, work / "tool" / "export_public.sh"

    @unittest.skipIf(os.geteuid() == 0, "root can read every file")
    def test_a_failed_copy_prints_fixed_words_and_a_position_never_the_name(self):
        name = "certs/nas.family.example.pem"
        work, script = self.work_checkout({name: "clean\n"})
        listing = self.git(work, "ls-files", "--deduplicate", "--cached").splitlines()
        position = listing.index(name) + 1
        expected = (f"export_public: could not copy entry {position} of the listing "
                    "(git ls-files --deduplicate --cached)\n")
        # git must not see the change of mode as a change of the file, or the export stops earlier.
        self.git(work, "update-index", "--assume-unchanged", name)
        (work / name).chmod(0)
        self.addCleanup((work / name).chmod, 0o644)
        self.assertEqual(self.export(script, "out"), (66, "", expected))
        self.assertEqual(self.export(REPO / "tool" / "export_public.sh", "out2", "--source", str(work)), (66, "", expected))
        status, output, error = self.export(script, "--lint-working-tree")
        self.assertEqual((status, output), (66, ""))
        self.assertEqual(error, expected.replace("--cached", "--cached --others --exclude-standard"))
        # The same when the directory for the copy cannot be made, and for an output directory that exists.
        (work / name).chmod(0o644)
        blocked = self.tmp / "blocked"
        blocked.mkdir()
        (blocked / "certs").write_text("a file where a directory is needed\n")
        status, output, error = self.export(script, str(blocked))
        self.assertEqual((status, output, error), (64, "", "export_public: the output directory already exists; "
                                                         "give a new directory\n"))

    def test_git_environment_does_not_select_the_source(self):
        work, script = self.work_checkout({"mine.txt": "this checkout\n"})
        decoy = self.checkout("decoy", {"theirs.txt": f"{OTHER_V4}\n"})
        redirect = {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy), "GIT_INDEX_FILE": str(decoy / ".git" / "index"),
                    "GIT_OBJECT_DIRECTORY": str(decoy / ".git" / "objects"), "GIT_COMMON_DIR": str(decoy / ".git"),
                    "GIT_NAMESPACE": "decoy"}
        status, output, error = self.export(script, "out", **redirect)
        self.assertEqual((status, error), (0, ""), output)
        out = self.tmp / "out"
        self.assertTrue((out / "mine.txt").is_file())
        self.assertFalse((out / "theirs.txt").exists())
        head = self.git(work, "rev-parse", "HEAD")
        self.assertNotEqual(head, self.git(decoy, "rev-parse", "HEAD"))
        self.assertTrue((out / "EXPORT-MANIFEST.txt").read_text().startswith(f"source commit: {head}\n"))
        # --source still decides, and lint from a linked worktree checks that worktree.
        status, output, _ = self.export(script, "chosen", "--source", str(decoy), **redirect)
        self.assertEqual((status, findings(output)), (1, ["theirs.txt:1: public IPv4"]))
        linked = self.tmp / "linked"
        self.git(work, "worktree", "add", "--quiet", "--detach", str(linked))
        (linked / "scratch.txt").write_text(f"{OTHER_V4}\n")
        for env in ({}, redirect):
            status, output, error = self.export(linked / "tool" / "export_public.sh", "--lint-working-tree", **env)
            self.assertEqual((status, error, findings(output)), (1, "", ["scratch.txt:1: public IPv4"]))
        self.assertEqual(self.export(script, "--lint-working-tree", **redirect)[0], 0)

    def test_lint_skips_a_nested_untracked_repository_and_names_it(self):
        work, script = self.work_checkout()
        profile = self.tmp / "profile.toml"
        profile.write_text(profile_text())
        env = {"ANJ_PROFILE": str(profile), gate.TEST_ADDRESSES: LAN}
        self.assertEqual(self.export(script, "--lint-working-tree", **env)[0], 0)
        for name in ("scratch-repo", f"clones/{HOST}"):
            (work / name).mkdir(parents=True)
            self.git(work / name, "init", "--quiet")
            (work / name / "notes.txt").write_text(f"{HOST}\n")
            self.git(work / name, "add", "--all")
            self.git(work / name, "commit", "--quiet", "-m", "nested")
        (work / "scratch.txt").write_text(f"heading\n{HOST}\n")
        status, output, error = self.export(script, "--lint-working-tree", **env)
        self.assertEqual((status, error), (1, ""))
        self.assertEqual([line for line in output.splitlines() if line.startswith("SKIP  ")],
                         ["SKIP  clones/[name withheld]", "SKIP  scratch-repo"])
        self.assertEqual(findings(output), ["clones/: gateway host in a file or directory name",
                                            "clones/: household domain in a file or directory name",
                                            "scratch.txt:2: gateway host", "scratch.txt:2: household domain"])
        self.assertNotIn("family", output)
        for line in output.splitlines():
            self.assertTrue(LINE_FORMS.fullmatch(line), line)


if __name__ == "__main__":
    unittest.main()
