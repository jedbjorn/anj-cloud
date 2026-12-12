"""Apply the export rules to an assembled release and to the contents of its packages."""
import codecs
import gzip
import hashlib
from pathlib import Path, PurePosixPath
import re
import struct
import subprocess
import tarfile
import tempfile
import zipfile

from apps.client.tool import apply_profile
from deploy.release import PUBLIC_HEADER, Refused
from services.access.release_manifest import MAX_PACKAGE
from tool import export_gate as gate

PUBLISHER_LABELS = frozenset({"release public key", "release key id", "android signer"})
BLOCK = 4 * 1024 * 1024
OVERLAP = 4096
MAX_EXPANDED = 8 * 1024 * 1024 * 1024
MAX_MEMBERS = 100_000
MAX_DEPTH = 6
# Long printable strings from binaries are checked for secret formats. Known household values are also
# scanned in the original binary bytes, including UTF-16, by the export gate.
PRINTABLE = re.compile(rb"[\x20-\x7e\t]{4,}")
ZIP_HEADERS = (b"PK\x03\x04", b"PK\x05\x06")
GZIP_HEADER = b"\x1f\x8b"
APK_FOOTER = b"APK Sig Block 42"
ACCOUNT = "household account"
# Android arm64 release libflutter.so from Flutter 3.47.9 engine 89c39edf;
# verified byte-for-byte after the pinned NDK 28.2.13676358 llvm-strip --strip-unneeded step.
# Two isolated 3-byte case variants appear in its machine data. Pin bytes and exact offsets.
FLUTTER_ARM64_SHA256 = "86b660128f3a3b6220c32d4d637f8198b2083f60c36c55ff025d3dba1a64d0f8"
FLUTTER_ACCOUNT_OFFSETS = frozenset({9609728, 10098624})
ELF_TEXT = re.compile(rb"^\s*\[\s*\d+\]\s+\.text\s+PROGBITS\s+[a-fA-F0-9]+\s+"
                      rb"([a-fA-F0-9]+)\s+([a-fA-F0-9]+)\s+[a-fA-F0-9]+\s+AX\s", re.M)


def linux_app_text(stream):
    """The file offsets of the x86-64 ELF executable section, if binutils can identify it."""
    stream.seek(0)
    header = stream.read(20)
    if not header.startswith(b"\x7fELF\x02\x01") or header[18:20] != b"\x3e\x00":
        return None
    fd = stream.fileno()
    try:
        result = subprocess.run(["readelf", "-SW", f"/proc/self/fd/{fd}"], pass_fds=(fd,), capture_output=True,
                                check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    sections = ELF_TEXT.findall(result.stdout)
    if len(sections) != 1:
        return None
    start, size = (int(value, 16) for value in sections[0])
    return start, start + size


def account_literal(data, text_range, accounts, patterns, vendor_offsets=frozenset()):
    """Keep textual account matches and distinguish verified numeric or upstream bytes."""
    for encoding in ("utf-16-le", "utf-16-be"):
        for alignment in (0, 1):
            if any(pattern.search(data[alignment:].decode(encoding, "replace")) for pattern in patterns):
                return True
    text = data.decode("utf-8", "surrogateescape")
    begin, end = text_range or (0, 0)
    if end > len(data):
        return True
    for pattern in patterns:
        for match in pattern.finditer(text):
            name = match[0]
            if name in accounts or len(name) != 3 or not name.isascii():
                return True
            offset = len(text[:match.start()].encode("utf-8", "surrogateescape"))
            if offset in vendor_offsets:
                continue
            # The first three displacement bytes of CALL rel32 can coincide with a short username.
            # Allow only the case variant inside a call to this same executable section. A real
            # account string, a spelling next to printable context, or bytes in data still get checked.
            if (not begin < offset < end - 4 or data[offset - 1] != 0xe8 or data[offset + 3] != 0
                    or not begin <= offset + 4 + int.from_bytes(data[offset:offset + 4], "little") < end):
                return True
    return False


class ReleaseGate:
    def __init__(self, policy, profile, scratch):
        self.policy = policy
        self.allowlist = gate.load_allowlist(gate.HERE / "gate_allowlist.txt")
        self.names = gate.Names(policy, self.allowlist)
        self.accounts = set(profile["household"].get("accounts", ()))
        self.account_patterns = [pattern for label, pattern in policy.patterns if label == ACCOUNT]
        release = profile["release"]
        self.publisher_values = [value.encode() for value in (release["public_key"].split()[-1], release["key_id"],
                                                              release["android_signer_sha256"])]
        # A receipt's digest of the published key file is itself derived from public bytes. The secret
        # scanner otherwise treats the digest beside that key file's name as a generic API key.
        key_line = release["public_key"].strip().encode()
        key_files = (key_line, key_line + b"\n", apply_profile.HEADER.encode() + key_line + b"\n",
                     PUBLIC_HEADER.encode() + key_line + b"\n",
                     (gate.HERE.parent / "apps/client" / (apply_profile.KEY_FILE + ".example")).read_bytes())
        for content in key_files:
            lf = content.replace(b"\r\n", b"\n")
            self.publisher_values.extend(hashlib.sha256(data).hexdigest().encode()
                                         for data in {lf, lf.replace(b"\n", b"\r\n")})
        self.scratch = scratch
        self.scratch.mkdir()
        self.locations = {}
        self.paths = {}
        self.hits = []
        self.remaining = MAX_EXPANDED

    def name(self, path):
        if path not in self.paths:
            if len(self.paths) >= MAX_MEMBERS:
                raise Refused("The release has too many archive entries to check.")
            self.paths[path] = len(self.paths) + 1
            _shown, findings = self.names.check(path)
            self.hits.extend((path, None, finding.kind, True) for finding in findings)
            if gate.SCAN_IGNORE in path.split("/"):
                self.hits.append((path, None, "secret scan ignore file", False))

    def secret_file(self, path, *, binary=False):
        filename = f"entry-{len(self.locations) + 1}.txt"
        self.locations[filename] = (path, binary)
        return (self.scratch / filename).open("wb")

    def for_secret_scan(self, data, publisher):
        if publisher:
            for value in self.publisher_values:
                data = data.replace(value, b" " * len(value))
        return data

    def text(self, path, text, publisher=True):
        self.name(path)
        omitted = PUBLISHER_LABELS if publisher else frozenset()
        exemptions = [line_re for file_re, line_re in self.allowlist if file_re.search(path)]
        for number, line in enumerate(text.splitlines(), 1):
            kinds = gate.line_kinds(line, self.policy, omitted)
            if kinds and not any(rule.search(line) for rule in exemptions):
                self.hits.extend((path, number, kind, False) for kind in sorted(kinds))
        if text:
            with self.secret_file(path) as output:
                output.write(self.for_secret_scan(text.encode(), publisher))

    def binary(self, path, stream):
        self.name(path)
        exemptions = [line_re for file_re, line_re in self.allowlist if file_re.search(path)]
        kinds, previous = set(), b""
        with self.secret_file(path, binary=True) as output:
            while data := stream.read(BLOCK):
                content = previous + data
                kinds.update(gate.binary_kinds(content, self.policy, PUBLISHER_LABELS))
                for match in PRINTABLE.finditer(content):
                    output.write(self.for_secret_scan(match[0], True) + b"\n")
                # Preserve strings and encoded values that straddle a block boundary.
                previous = content[-OVERLAP:]
        if ACCOUNT in kinds and path.endswith("/lib/libapp.so") and stream.tell() <= 64 * 1024 * 1024:
            text_range = linux_app_text(stream)
            if text_range is not None:
                stream.seek(0)
                if not account_literal(stream.read(), text_range, self.accounts, self.account_patterns):
                    kinds.remove(ACCOUNT)
        root, _, member = path.partition("/")
        if ACCOUNT in kinds and root.endswith(".apk") and member == "lib/arm64-v8a/libflutter.so":
            stream.seek(0)
            # The pinned file is just under 12 MiB. Keep a bound even on a larger replacement.
            data = stream.read(12 * 1024 * 1024 + 1)
            if (hashlib.sha256(data).hexdigest() == FLUTTER_ARM64_SHA256
                    and not account_literal(data, None, self.accounts, self.account_patterns,
                                            vendor_offsets=FLUTTER_ACCOUNT_OFFSETS)):
                kinds.remove(ACCOUNT)
        self.hits.extend((path, None, kind, False) for kind in sorted(f"{k} in binary content" for k in kinds)
                         if not any(rule.search(kind) for rule in exemptions))

    def data(self, path, stream, depth=0, required=None):
        """Read a package or a member without extracting its path into the filesystem."""
        self.name(path)
        if depth > MAX_DEPTH:
            raise Refused("The release contains an archive nested too deeply to check.")
        stream.seek(0)
        header = stream.read(512)
        stream.seek(0)
        suffix = path.lower()
        if required in ("zip", "apk") or suffix.endswith((".zip", ".apk", ".jar")) or header.startswith(ZIP_HEADERS):
            self.zip(path, stream, depth, apk=required == "apk" or suffix.endswith(".apk"))
        elif required == "tar" or suffix.endswith((".tar", ".tar.gz", ".tgz")) or header[257:262] == b"ustar":
            # Inspect the gzip header of compressed tar files as well as their tar records.
            if header.startswith(GZIP_HEADER):
                self.gzip_metadata(path, stream)
            self.tar(path, stream, depth)
        elif suffix.endswith((".gz", ".z")) or header.startswith(GZIP_HEADER):
            self.gzip_metadata(path, stream)
            with gzip.GzipFile(fileobj=stream, mode="rb") as compressed:
                self.child(f"{path}/[gzip data]", compressed, depth)
        else:
            stream.seek(0)
            decoder = codecs.getincrementaldecoder("utf-8")()
            try:
                while data := stream.read(BLOCK):
                    if gate.BINARY_CONTROL.search(data):
                        break
                    decoder.decode(data)
                else:
                    decoder.decode(b"", final=True)
                    stream.seek(0)
                    self.text(path, stream.read().decode("utf-8"))
                    return
            except UnicodeDecodeError:
                pass
            stream.seek(0)
            self.binary(path, stream)

    def child(self, path, stream, depth):
        size = 0
        with tempfile.SpooledTemporaryFile(max_size=BLOCK, dir=self.scratch.parent) as member:
            while data := stream.read(BLOCK):
                size += len(data)
                self.remaining -= len(data)
                if self.remaining < 0 or size > MAX_PACKAGE:
                    raise Refused("The release exceeds the archive size that can be checked.")
                member.write(data)
            self.data(path, member, depth + 1)

    def archive_name(self, archive, name, seen):
        member = PurePosixPath(name)
        if (member.is_absolute() or ".." in member.parts or "\\" in name or "\0" in name
                or str(member) in seen):
            raise Refused("A release archive contains an invalid or repeated member path.")
        seen.add(str(member))
        path = f"{archive}/{member}"
        self.name(path)
        return path

    def metadata(self, path, label, content):
        if content:
            with tempfile.SpooledTemporaryFile(max_size=BLOCK, dir=self.scratch.parent) as stream:
                stream.write(content)
                stream.seek(0)
                self.binary(f"{path}/[{label}]", stream)

    def zip(self, path, stream, depth, *, apk):
        seen = set()
        with zipfile.ZipFile(stream) as archive:
            self.metadata(path, "ZIP comment", archive.comment)
            for info in archive.infolist():
                member = self.archive_name(path, info.orig_filename, seen)
                self.metadata(member, "ZIP metadata", info.extra + info.comment)
                if not info.is_dir():
                    if info.file_size > MAX_PACKAGE:
                        raise Refused("The release exceeds the archive size that can be checked.")
                    with archive.open(info) as content:
                        self.child(member, content, depth)
            if apk and archive.start_dir >= 24:
                # A signed APK stores its certificate and signing attributes before the central directory.
                stream.seek(archive.start_dir - 24)
                footer = stream.read(24)
                if footer[8:] == APK_FOOTER:
                    size, = struct.unpack("<Q", footer[:8])
                    if not 24 <= size < min(MAX_PACKAGE, archive.start_dir):
                        raise Refused("The Android signing block could not be checked.")
                    stream.seek(archive.start_dir - size - 8)
                    header, = struct.unpack("<Q", stream.read(8))
                    if header != size:
                        raise Refused("The Android signing block could not be checked.")
                    self.metadata(path, "APK signing block", stream.read(size - 24))

    def gzip_metadata(self, path, stream):
        stream.seek(0)
        header = stream.read(10)
        if len(header) != 10 or not header.startswith(GZIP_HEADER):
            raise Refused("A gzip member could not be checked.")
        flags = header[3]
        if flags & 4:
            length, = struct.unpack("<H", stream.read(2))
            self.metadata(path, "gzip extra fields", stream.read(length))
        for flag, label in ((8, "gzip file name"), (16, "gzip comment")):
            if flags & flag:
                data = stream.read(65536)
                value, sep, rest = data.partition(b"\0")
                if not sep:
                    raise Refused("A gzip header could not be checked.")
                stream.seek(-len(rest), 1)
                self.text(f"{path}/[{label}]", value.decode("latin-1"), publisher=True)
        stream.seek(0)

    def tar(self, path, stream, depth):
        seen = set()
        with tarfile.open(fileobj=stream, mode="r:*") as archive:
            for info in archive:
                member = self.archive_name(path, info.name, seen)
                metadata = [info.uname, info.gname, info.linkname]
                metadata.extend(f"{key}={value}" for key, value in info.pax_headers.items())
                self.text(f"{member}/[tar metadata]", "\n".join(metadata))
                if info.isfile():
                    if info.size > MAX_PACKAGE:
                        raise Refused("The release exceeds the archive size that can be checked.")
                    with archive.extractfile(info) as content:
                        self.child(member, content, depth)
                elif not (info.isdir() or info.issym() or info.islnk()):
                    raise Refused("A release archive has an unsupported entry type.")

    def findings(self):
        # The scan files have fixed numeric names. Do not expose a path that itself contained a secret,
        # even when another finding in that file would otherwise print the path.
        with (self.scratch / "paths.txt").open("w", encoding="utf-8") as output:
            for path in self.paths:
                output.write(gate.UNPRINTABLE.sub(" ", path) + "\n")
        paths = list(self.paths)
        secret_paths = set()
        for hit in gate.secret_scan(self.scratch, gate.Names(self.policy, []), strict=True):
            location, number = hit.where.rsplit(":", 1)
            if location == "paths.txt":
                path = paths[int(number) - 1]
                secret_paths.add(path)
                self.hits.append((path, None, f"{hit.kind} in a name", True))
            else:
                path, binary = self.locations[location]
                self.hits.append((path, None if binary else int(number), hit.kind, False))
        for path, number, kind, in_name in dict.fromkeys(self.hits):
            shown, _ = self.names.check(path)
            containers = [path]
            containers.extend(path[:index] for index, character in enumerate(path) if character == "/")
            if any(parent in secret_paths for parent in containers):
                shown = "[name withheld]"
            if shown == "[name withheld]" or (in_name and gate.WITHHELD in shown):
                shown = f"{shown} (entry {self.paths[path]})"
            suffix = f":{number}" if number is not None else ""
            yield f"{shown}{suffix}: {kind}"
