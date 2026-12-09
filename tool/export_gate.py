#!/usr/bin/env python3
"""The export check: refuse a tree that holds a secret, a household value, a real address or an unreviewed binary.

    python3 tool/export_gate.py <dir> [--strict]

Exit 0 only when nothing was found. Any other exit means: do not publish <dir>. A finding names the place and
the kind of value, never the value. There is no skip option: a finding is cleared by fixing the content, by an
exemption line in tool/gate_allowlist.txt, or by a digest in tool/approved_binaries.txt. Both lists are read from
the directory of this program, not from <dir>, so an older tree is checked with the current lists.

What is refused
  secret scan               gitleaks with tool/gitleaks.toml. No ignore file is honoured, and a file named
                            .gitleaksignore in <dir> is itself a finding.
  file and directory names  Every path of <dir> is checked like a line of text. The finding shows the directory
                            above the first offending name, never the name.
  identifier scan           Every line of every text file (and every symbolic link target):
                            - the deployment profile's values: gateway host and origin (also written with "\\." or
                              "[.]"), zone id, interface, drive id, LAN and router address, release key and ids,
                              account names, and the `[export] deny_regex` list;
                            - every address the gateway name resolves to, through the system resolver and through
                              the public resolvers (A and AAAA), also zero-padded, joined by "-" or "_", or reversed;
                            - any public IPv4 or IPv6 address outside the documentation ranges;
                            - any name under the household's domain, whatever follows it. Only an exact name of
                              the profile's `[export] public_hosts` passes, and only where no letter, digit or
                              mark of any script, "-", "_" or "." touches it on either side.
  binary files              A file that is not plain UTF-8 text needs its SHA-256 in tool/approved_binaries.txt.
                            The household's values are searched in its raw bytes as well (UTF-8 and UTF-16),
                            approved or not; an IPv6 address is found there in any spelling.
  engine paths              Paths of the development tooling that never leave the development repository.

tool/gate_allowlist.txt and tool/approved_binaries.txt are exempt from the address-shape rule and the deny list
(they name what they exempt) and are checked for the household's own values like any other file.

The profile
  Found as deploy/deployment_profile.py describes. ANJ_PROFILE naming a missing file is an error. Without a real
  profile the profile-independent rules still run and a NOTE line says what was not checked.

--strict (alias: --require-profile), used by a real publish
  A real profile with a gateway host under a domain is required, the scanner is the gitleaks found on PATH (a set
  GITLEAKS variable is refused) and no test override is accepted.

Test override, never set by lint or CI
  ANJ_GATE_TEST_ADDRESSES="<address>[,<address>...]" replaces both lookups of the gateway name, so a test can run
  the check in a child process with a profile whose host does not resolve. It is refused in strict mode, and the
  check prints a NOTE line whenever it is used.

Output, on standard output. These line forms are stable; a caller may relay exactly these and nothing else:
  NOTE  <fixed text>             something was not checked, or a test override was used
  SKIP  <path>                   a nested git repository the caller left out; its content was not checked
  pass  <section>                a section without findings
  FAIL  <section> (<count>)      a section with findings, followed by one line per finding, indented four spaces:
      <path>:<line>: <kind>          a line of a text file
      <path>: <kind>                 a whole file, a binary file, or a name below the directory <path>
  ERROR  <fixed text>            the check could not run; no section line follows
  Export gate: <count> finding(s)   the last line of a completed check
The sections, in order: "secret scan", "file and directory names", "identifier scan", "binary files",
"engine paths". A path whose own name holds a refused value is shown as "<clean directory>/[name withheld]".
"""

import argparse
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from typing import NamedTuple
import unicodedata

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from deploy import deployment_profile  # noqa: E402

ENGINE_PATHS = ("sc", "CLAUDE.md", "AGENTS.md", "opencode.json", ".sc-state", ".subfloor", ".super-coder", ".claude",
                ".agents", ".opencode", "shared", "specs_sc", "docs_sc")
ALLOWLIST = "tool/gate_allowlist.txt"
APPROVALS = "tool/approved_binaries.txt"
MANIFEST = "EXPORT-MANIFEST.txt"
SCAN_IGNORE = ".gitleaksignore"
TEST_ADDRESSES = "ANJ_GATE_TEST_ADDRESSES"
WITHHELD = "[name withheld]"

SECRETS, NAMES, TEXT, BINARY, ENGINE = ("secret scan", "file and directory names", "identifier scan",
                                        "binary files", "engine paths")
DENY, GATEWAY_ADDRESS, DOMAIN = "deny_regex", "gateway address", "household domain"
# What the two list files may hold: they name the shapes and words they exempt.
NOT_IN_LISTS = frozenset({DENY, "public IPv4", "public IPv6"})

# Every pattern below does a bounded amount of work per character, so a line of any length takes linear time.
DOT = r"(?:\\?\.|\[\.\])"            # ".", "\." and "[.]" between the labels of a name
SEPARATOR = r"(?:\\?\.|\[\.\]|[-_])"  # the same, and "-" or "_" between the octets of an address
IPV4 = r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}"
V4_LITERAL = re.compile(rf"(?<![0-9])(?<![0-9]\.){IPV4}(?![0-9]|\.[0-9])")
# Unquoted log fields may put the address immediately after "field:".
V6_START = r"(?:(?<![\w:])|(?<=\w:)(?=[0-9a-f]{1,4}:))"
V6_LITERAL = re.compile(rf"{V6_START}(?:[\da-f]{{0,4}}:){{2,8}}(?:{IPV4}|[\da-f]{{0,4}})(?![\w:])", re.I)
# In raw bytes the neighbours of a value are noise, so a literal is looked for without regard to them.
V6_IN_BYTES = re.compile(rf"(?:[\da-f]{{0,4}}:){{2,8}}(?:{IPV4}|[\da-f]{{0,4}})", re.I)
DOC_V6 = ipaddress.ip_network("3fff::/20")
BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f]")
UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029\ud800-\udfff]")


class GateError(Exception):
    """Messages are fixed descriptions safe to show to the caller."""


class Finding(NamedTuple):
    section: str
    where: str
    kind: str

    def __str__(self):
        return f"{self.where}: {self.kind}"


# The gateway's addresses --------------------------------------------------------------------

def system_lookup(host):
    """What this machine's resolver answers. A hosts-file entry may make that a LAN address."""
    return {entry[4][0] for entry in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}


def public_lookup(host, runner=subprocess.run):
    """The A and AAAA answers of every public resolver, asked the way the go-live check asks them.
    A resolver that does not answer raises: the address it would have named is then unknown."""
    from deploy import golive
    return {answer for resolver in golive.PUBLIC_RESOLVERS for record in ("A", "AAAA")
            for answer in golive.dig(host, record, resolver, runner)}


def is_public(address):
    if address.version == 6:
        if address.ipv4_mapped:
            return is_public(address.ipv4_mapped)
        if address in DOC_V6 or address.is_site_local:
            return False
    return address.is_global and not address.is_multicast


def parse_addresses(values):
    return {ipaddress.ip_address(str(value).strip().partition("%")[0]) for value in values}


def gateway_addresses(host, system, public):
    try:
        local = parse_addresses(system(host))
    except Exception:
        local = set()
    if not local:
        raise GateError("the system lookup of the gateway name failed")
    try:
        remote = parse_addresses(public(host))
    except Exception:
        remote = set()
    if not any(is_public(address) for address in remote):
        raise GateError("the public lookup of the gateway name failed or returned no public address")
    return local | remote


def address_pattern(address, *, bounded=True):
    """The address as written, and for IPv4 its other common spellings: zero-padded octets, octets joined by
    "-" or "_" as in a provider's reverse name, and the reversed order. `bounded` keeps a longer number apart;
    raw bytes are searched without it."""
    if address.version == 6:
        spellings = sorted({str(address), address.exploded})
        return re.compile(rf"(?<![0-9a-f:])(?:{'|'.join(map(re.escape, spellings))})(?![0-9a-f:])", re.I)
    octets = [f"0*{int(octet)}" for octet in str(address).split(".")]
    orders = {SEPARATOR.join(octets), SEPARATOR.join(reversed(octets))}
    return re.compile(rf"(?<![0-9])(?:{'|'.join(sorted(orders))})(?![0-9])" if bounded else "|".join(sorted(orders)))


def name_pattern(name):
    return DOT.join(re.escape(label) for label in name.split("."))


# The policy ---------------------------------------------------------------------------------

def profile_patterns(profile):
    """[(label, compiled regex)] of this deployment's own values, its compiled deny list, and {address: label}
    of the values that are network addresses."""
    values = {
        "gateway host": profile["gateway"].get("host"), "gateway origin": profile["gateway"].get("origin"),
        "dns zone id": profile["dns"].get("zone_id"),
        "host interface": profile["host"].get("interface"), "backup drive uuid": profile["host"].get("backup_uuid"),
        "LAN address": profile["network"].get("lan_addr"), "router": profile["network"].get("router"),
        "release key id": profile["release"].get("key_id"),
        "release public key": (profile["release"].get("public_key") or "").split(" ")[-1],
        "android signer": profile["release"].get("android_signer_sha256"),
    }
    patterns, addresses = [], {}
    example = deployment_profile.load({"ANJ_PROFILE": str(deployment_profile.EXAMPLE)})
    placeholder_values = {example["gateway"]["host"], example["gateway"]["origin"], example["dns"]["zone_id"],
                          example["host"]["name"], example["host"]["interface"], example["host"]["backup_uuid"],
                          example["network"]["lan_addr"], example["network"]["router"], ""}
    for label, value in values.items():
        if not value or value in placeholder_values:
            continue
        if label in ("LAN address", "router"):
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                pass
            else:
                patterns.append((label, address_pattern(address)))
                addresses[address] = label
                continue
        # A name is also refused when its dots are written "\." or "[.]".
        patterns.append((label, re.compile(re.escape(value).replace(r"\.", DOT), re.I)))
    for account in profile["household"].get("accounts", []):
        if account not in example["household"]["accounts"]:
            patterns.append(("household account", re.compile(rf"\b{re.escape(account)}\b", re.I)))
    deny = [re.compile(expression) for expression in profile.get("export", {}).get("deny_regex", [])]
    return patterns, deny, addresses


@dataclass
class Policy:
    patterns: list = field(default_factory=list)   # the household's own values
    deny: list = field(default_factory=list)       # the profile's deny list
    addresses: dict = field(default_factory=dict)  # {address: label} of the gateway's and the profile's
                                                   # addresses, compared after parsing: any spelling is one address
    domain: re.Pattern | None = None
    public: re.Pattern | None = None               # exact public names under the domain
    notices: list = field(default_factory=list)
    real: bool = False                             # a real profile whose gateway host and domain were checked

    @classmethod
    def from_profile(cls, profile, system=system_lookup, public=public_lookup, *, test_addresses=None):
        try:
            host = profile["gateway"]["host"].lower().rstrip(".")
            patterns, deny, own = profile_patterns(profile)
            listed = {name.lower().rstrip(".") for name in profile.get("export", {}).get("public_hosts", [])}
        except (TypeError, ValueError, KeyError, AttributeError, re.error):
            raise GateError("the deployment profile holds an invalid value or pattern") from None
        policy = cls(patterns, deny, own)
        if profile["placeholder"]:
            policy.notices.append("household values were NOT checked: no real deployment profile")
            return policy
        if not host or host == deployment_profile.PLACEHOLDER_HOST:
            policy.notices.append("gateway host, gateway addresses and household domain were NOT checked: "
                                  "the profile keeps the placeholder host")
            return policy
        if test_addresses is None:
            addresses = gateway_addresses(host, system, public)
        else:
            addresses = test_addresses
            policy.notices.append("a test override replaced the gateway address lookup")
        policy.addresses.update((address, GATEWAY_ADDRESS) for address in addresses)
        policy.patterns.extend((GATEWAY_ADDRESS, address_pattern(address)) for address in sorted(addresses, key=str))
        labels = host.split(".")
        if len(labels) < 2:
            policy.notices.append("the household domain rule did NOT run: the gateway host has no domain")
            return policy
        # The domain is what follows the host's first label; a two-label host is its own domain.
        domain = ".".join(labels[1:]) if len(labels) > 2 else host
        policy.domain = re.compile(rf"(?<![a-z0-9-]){name_pattern(domain)}", re.I)
        under = sorted(name for name in listed if name == domain or name.endswith("." + domain))
        if under:
            policy.public = re.compile("|".join(map(name_pattern, under)), re.I)
        policy.real = True
        return policy


def test_override(strict):
    """The addresses of ANJ_GATE_TEST_ADDRESSES, or None when it is not set."""
    if TEST_ADDRESSES not in os.environ:
        return None
    if strict:
        raise GateError("a test override is not accepted in strict mode")
    try:
        addresses = parse_addresses(part for part in re.split(r"[,\s]+", os.environ[TEST_ADDRESSES]) if part)
    except ValueError:
        addresses = set()
    if not addresses:
        raise GateError("the test override holds no valid address")
    return addresses


# The rules ----------------------------------------------------------------------------------

def v6_addresses_in(text):
    for match in V6_LITERAL.finditer(text):
        try:
            yield ipaddress.ip_address(match[0])
        except ValueError:
            continue


def addresses_in(line):
    yield from v6_addresses_in(line)
    for match in V4_LITERAL.finditer(line):
        # int() drops the zero padding that the address parser refuses.
        octets = [int(octet) for octet in match[0].split(".")]
        if all(octet < 256 for octet in octets):
            yield ipaddress.IPv4Address(bytes(octets))


def name_character(character):
    """Letters, digits and marks of any script, "-", ".", "_" and its like, and invisible format characters."""
    return bool(character) and (character in "-." or unicodedata.category(character)[0] in "LNM"
                                or unicodedata.category(character) in ("Pc", "Cf"))


def stands_alone(match):
    """A listed public name is exempt only when no name character touches it on either side."""
    text, start, end = match.string, match.start(), match.end()
    before, after = text[max(0, start - 3):start], text[end:end + 3]
    return not (name_character(before[-1:]) or before == "[.]"
                or name_character(after[:1]) or after.startswith(("\\.", "[.]")))


def value_kinds(text, policy, omit_labels):
    """The household's own values in a text of any length."""
    kinds = {label for label, pattern in policy.patterns if label not in omit_labels and pattern.search(text)}
    if policy.domain and DOMAIN not in omit_labels:
        rest = policy.public.sub(lambda match: " " if stands_alone(match) else match[0], text) if policy.public else text
        if policy.domain.search(rest):
            kinds.add(DOMAIN)
    return kinds


def line_kinds(line, policy, omit_labels=frozenset()):
    kinds = value_kinds(line, policy, omit_labels)
    if DENY not in omit_labels and any(pattern.search(line) for pattern in policy.deny):
        kinds.add(DENY)
    for address in addresses_in(line):
        label = policy.addresses.get(address)
        if label and label not in omit_labels:
            kinds.add(label)
        elif is_public(address):
            kinds.add(f"public IPv{address.version}")
    return kinds


def v6_in_bytes(text):
    """Every address that a run of colon-separated groups can spell once stray characters at its ends are
    dropped: up to three on each side, which is all that can pass for part of a group."""
    for match in V6_IN_BYTES.finditer(text):
        for start in range(4):
            for end in range(len(match[0]), len(match[0]) - 4, -1):
                try:
                    yield ipaddress.ip_address(match[0][start:end])
                except ValueError:
                    continue


def binary_kinds(content, policy, omit_labels=frozenset()):
    """The household's own values in raw bytes, read as UTF-8 and as UTF-16 of either byte order and alignment."""
    kinds = set()
    known = {address: label for address, label in policy.addresses.items() if label not in omit_labels}
    # An IPv4 address is found by pattern in every padded spelling. An IPv6 address has many more spellings, so
    # each literal is parsed and compared as in a line of text; that pass is made only when there is one to find.
    v4 = [(label, address_pattern(address, bounded=False)) for address, label in known.items() if address.version == 4]
    any_v6 = any(address.version == 6 for address in known)
    for data, encoding in ((content, "utf-8"), (content, "utf-16-le"), (content[1:], "utf-16-le"),
                           (content, "utf-16-be"), (content[1:], "utf-16-be")):
        text = data.decode(encoding, "replace")
        kinds |= value_kinds(text, policy, omit_labels)
        kinds |= {label for label, pattern in v4 if pattern.search(text)}
        if any_v6 and ":" in text:
            kinds |= {known[address] for address in v6_in_bytes(text) if address in known}
    return kinds


class Names:
    """How a path may be shown, and what its own name gives away."""

    def __init__(self, policy, allowlist, omit_labels=frozenset()):
        self.policy, self.allowlist, self.omit_labels = policy, allowlist, omit_labels
        self.seen = {}

    def kinds(self, path):
        if path not in self.seen:
            if UNPRINTABLE.search(path):
                kinds = {"unprintable character"}
            else:
                kinds = line_kinds(path, self.policy, self.omit_labels)
                if kinds and any(file_re.search(path) and line_re.search(path) for file_re, line_re in self.allowlist):
                    kinds = set()
            self.seen[path] = kinds
        return self.seen[path]

    def check(self, name):
        """(the path to show in findings, the findings of the name itself)."""
        parts = name.split("/")
        for index in range(len(parts)):
            kinds = self.kinds("/".join(parts[:index + 1]))
            if kinds:
                clean = "/".join(parts[:index])
                return (f"{clean}/{WITHHELD}" if clean else WITHHELD,
                        [Finding(NAMES, f"{clean or '.'}/", f"{kind} in a file or directory name")
                         for kind in sorted(kinds)])
        return name, []


def scan_items(items, policy, allowlist, approved, *, omit_labels=frozenset()):
    """Findings of (name, content) pairs: text as str, raw bytes, or None for a name alone (a directory).
    A caller may pass the members of a package; `omit_labels` leaves out the named kinds."""
    names = Names(policy, allowlist, omit_labels)
    found = []
    for name, content in items:
        shown, in_name = names.check(name)
        found.extend(in_name)
        if SCAN_IGNORE in name.split("/"):
            found.append(Finding(SECRETS, shown, "secret scan ignore file"))
        if content is None:
            continue
        text = content if isinstance(content, str) else None
        if text is None and not BINARY_CONTROL.search(content):
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                pass
        listed = name in (ALLOWLIST, APPROVALS)
        exemptions = [] if listed else [line_re for file_re, line_re in allowlist if file_re.search(name)]
        if text is None:
            if hashlib.sha256(content).hexdigest() not in approved:
                found.append(Finding(BINARY, shown, "unapproved binary"))
            # Bytes have no lines: an exemption for a chance match names the kind instead.
            kinds = [f"{kind} in binary content" for kind in sorted(binary_kinds(content, policy, omit_labels))]
            found.extend(Finding(BINARY, shown, kind) for kind in kinds
                         if not any(rule.search(kind) for rule in exemptions))
            continue
        for number, line in enumerate(text.splitlines(), 1):
            kinds = line_kinds(line, policy, omit_labels)
            if listed:
                kinds -= NOT_IN_LISTS
            if name == MANIFEST and line.strip().rstrip("/") in ENGINE_PATHS:
                kinds.discard(DENY)  # the generated list of excluded paths
            if kinds and not any(rule.search(line) for rule in exemptions):
                found.extend(Finding(TEXT, f"{shown}:{number}", kind) for kind in sorted(kinds))
    return list(dict.fromkeys(found))


def directory_items(root):
    def visit(directory):
        # iterdir propagates read errors, so a partially unreadable tree fails closed.
        for path in sorted(directory.iterdir()):
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                yield name, os.fsencode(os.readlink(path))
            elif path.is_dir():
                yield name, None
                yield from visit(path)
            elif path.is_file():
                yield name, path.read_bytes()
            else:
                raise GateError("the checked tree holds an unsupported file type")
    yield from visit(root)


def secret_scan(root, names, *, strict=False):
    if strict and "GITLEAKS" in os.environ:
        raise GateError("the GITLEAKS variable is not accepted in strict mode")
    binary = os.environ.get("GITLEAKS") or shutil.which("gitleaks")
    if not binary:
        raise GateError("gitleaks not found")
    # The scanner honours an ignore file in its working directory, at the ignore path and at the top of what it
    # scans. The first two are a new, empty directory; a tree that holds one is scanned as a copy without it.
    # Findings stay in memory; even the scanner's diagnostics may quote private input.
    with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as copy:
        scanned = root
        if os.path.lexists(root / SCAN_IGNORE):
            scanned = Path(copy).resolve() / "tree"
            try:
                shutil.copytree(root, scanned, symlinks=True,
                                ignore=lambda directory, _: [SCAN_IGNORE] if Path(directory) == root else [])
            except OSError:
                raise GateError("the checked tree could not be copied for the secret scan") from None
        done = subprocess.run([binary, "dir", str(scanned), "--no-banner", "--redact", "--exit-code", "23",
                               "--ignore-gitleaks-allow", "--gitleaks-ignore-path", empty,
                               "-c", str(HERE / "gitleaks.toml"), "-r", "-", "-f", "json"],
                              capture_output=True, cwd=empty)
    if done.returncode == 0:
        return []
    if done.returncode != 23:
        raise GateError("the gitleaks scan failed")
    try:
        findings = json.loads(done.stdout)
        hits = [Finding(SECRETS, f"{names.check(Path(item['File']).relative_to(scanned).as_posix())[0]}:{item['StartLine']}",
                        f"gitleaks {item['RuleID']}") for item in findings]
    except (ValueError, TypeError, KeyError):
        hits = []
    if not hits:
        raise GateError("the gitleaks report could not be read")
    return hits


def secret_scan_items(items, policy):
    """Apply the same directory-based gitleaks rules to named text/bytes outside an export."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        for name, content in items:
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise GateError("invalid scan item path")
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(content.encode() if isinstance(content, str) else content)
        return secret_scan(root, Names(policy, []))


def engine_scan(root):
    return [Finding(ENGINE, name, "engine or agent path present") for name in ENGINE_PATHS
            if os.path.lexists(root / name)]


# The lists ----------------------------------------------------------------------------------

def list_lines(path, title):
    try:
        return [line for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")]
    except (OSError, ValueError):
        raise GateError(f"the {title} list could not be read") from None


def load_allowlist(path):
    rules = []
    for line in list_lines(path, "line exemption"):
        try:
            file_re, line_re = line.split("\t")
            if not file_re or not line_re:
                raise ValueError
            rules.append((re.compile(file_re), re.compile(line_re)))
        except (ValueError, re.error):
            raise GateError("invalid line exemption") from None
    return rules


def approved_hashes(path):
    hashes = set()
    for line in list_lines(path, "binary approval"):
        digest = line.split(maxsplit=1)[0]
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise GateError("invalid binary approval")
        hashes.add(digest)
    return hashes


# The command --------------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, "Export gate: usage error\n")


def check(args, system, public):
    root = args.directory.resolve()
    if not root.is_dir():
        raise GateError("the directory to check is missing")
    try:
        profile = deployment_profile.load()
    except FileNotFoundError:
        raise GateError("ANJ_PROFILE names a missing file") from None
    except (OSError, ValueError):
        raise GateError("the deployment profile could not be read") from None
    policy = Policy.from_profile(profile, system, public, test_addresses=test_override(args.strict))
    if args.strict and not policy.real:
        raise GateError("strict mode needs a real deployment profile with a gateway host under a domain")
    allowlist = load_allowlist(HERE / "gate_allowlist.txt")
    names = Names(policy, allowlist)
    found, skipped = [], []
    for path in args.skipped_repository:
        shown, in_name = names.check(path.strip("/"))
        found.extend(in_name)
        skipped.append(shown)
    found.extend(secret_scan(root, names, strict=args.strict))
    found.extend(scan_items(directory_items(root), policy, allowlist, approved_hashes(HERE / "approved_binaries.txt")))
    found.extend(engine_scan(root))
    return policy.notices, skipped, list(dict.fromkeys(found))


def main(argv=None, *, system=system_lookup, public=public_lookup):
    """`system` and `public` are the two lookups of the gateway name; unit tests pass their own."""
    parser = Parser(description="Check a directory before publication. See the module documentation.")
    parser.add_argument("--strict", "--require-profile", dest="strict", action="store_true")
    parser.add_argument("--skipped-repository", action="append", default=[], metavar="PATH",
                        help="a nested git repository the caller left out of the directory (repeatable)")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        notices, skipped, found = check(args, system, public)
    except GateError as error:
        print(f"ERROR  {error}")
        return 1
    except Exception:  # noqa: BLE001 - a traceback may quote the content that was being checked
        print("ERROR  the check failed unexpectedly")
        return 1
    for notice in notices:
        print(f"NOTE  {notice}")
    for path in skipped:
        print(f"SKIP  {path}")
    for section in (SECRETS, NAMES, TEXT, BINARY, ENGINE):
        hits = [finding for finding in found if finding.section == section]
        print(f"FAIL  {section} ({len(hits)})" if hits else f"pass  {section}")
        for finding in hits:
            print(f"    {finding}")
    print(f"Export gate: {len(found)} finding(s)")
    return int(bool(found))


if __name__ == "__main__":
    sys.exit(main())
