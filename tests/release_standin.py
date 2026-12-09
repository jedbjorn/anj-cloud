"""A local stand-in for GitHub's release downloads (spec #63), for tests and review stacks.

It answers the two addresses the release fetch asks, the way GitHub does: the `latest` address
redirects to the tagged address on github.com, which redirects to an asset host under
githubusercontent.com, which serves the bytes. It listens on 127.0.0.1 only, over TLS with a
throwaway certificate authority made here (the certificate names github.com and
*.githubusercontent.com), so the fetch's own address and redirect rules run unchanged; the test
only connects the fetch's socket to this port.

    python3 tests/release_standin.py --directory DIR --repository owner/name --release RELEASE_DIR

serves the release directory `deploy/release.py assemble` wrote as the repository's latest
release, prints {"endpoint": "127.0.0.1:<port>", "ca": "<file>"} and runs until it is stopped.
"""

import argparse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import ssl
import sys
import threading
from urllib.parse import unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

GITHUB = "github.com"
ASSET_HOST = "release-assets.githubusercontent.com"


def make_authority(directory):
    """A throwaway CA and a server certificate for the two host families; returns (ca, cert, key)."""
    directory = Path(directory)
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "release stand-in test authority")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
          .not_valid_after(now + timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                       data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                                       encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GITHUB)]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(GITHUB), x509.DNSName("*.githubusercontent.com"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    paths = directory / "standin-ca.pem", directory / "standin-cert.pem", directory / "standin-key.pem"
    paths[0].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths[1].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths[2].write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    paths[2].chmod(0o600)
    return paths


class Standin:
    """`releases` maps a version to {asset name: bytes}; `latest` names the version the `latest`
    address resolves to (None: the repository has no release). `hook(host, path)` may answer a
    request itself with (status, headers, body) to stage a failure; `requests` records every
    request as (host, path, headers)."""

    def __init__(self, directory, repository="owner/anj-cloud"):
        self.repository, self.releases, self.latest, self.hook, self.requests = repository, {}, None, None, []
        self.ca, certificate, key = make_authority(directory)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        standin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                host = (self.headers.get("Host") or "").lower()
                standin.requests.append((host, self.path, dict(self.headers.items())))
                status, headers, body = standin.answer(host, self.path)
                self.send_response(status)
                headers = dict(headers)
                if not any(name.lower() in ("content-length", "transfer-encoding") for name in headers):
                    headers["Content-Length"] = str(len(body))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Connection", "close")
                self.end_headers()
                if headers.get("Transfer-Encoding") == "chunked":
                    for start in range(0, len(body), 65536):
                        chunk = body[start:start + 65536]
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.wfile.write(body)
                self.close_connection = True

        class Server(ThreadingHTTPServer):
            daemon_threads = False      # server_close() waits for every handler: no socket outlives a test

            def handle_error(self, request, client_address):
                pass                    # a client that cuts a refused download is expected

        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.endpoint = f"127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def publish(self, version, assets, latest=True):
        self.releases[version] = dict(assets)
        if latest:
            self.latest = version

    def answer(self, host, path):
        if self.hook is not None:
            staged = self.hook(host, path)
            if staged is not None:
                return staged
        parts = [unquote(part) for part in urlsplit(path).path.split("/")]
        base = ["", *self.repository.split("/"), "releases"]
        if host == GITHUB and parts[:4] == base and parts[4:6] == ["latest", "download"] and len(parts) == 7:
            name = parts[6]
            if self.latest is None or name not in self.releases[self.latest]:
                return 404, {}, b"Not Found"
            return 302, {"Location": f"https://{GITHUB}/{self.repository}/releases/download/v{self.latest}/{name}"}, b""
        if host == GITHUB and parts[:4] == base and parts[4] == "download" and len(parts) == 7 and parts[5].startswith("v"):
            version, name = parts[5][1:], parts[6]
            if name not in self.releases.get(version, {}):
                return 404, {}, b"Not Found"
            return 302, {"Location": f"https://{ASSET_HOST}/stand-in/{version}/{name}?sp=r&sig=stand-in"}, b""
        if host == ASSET_HOST and parts[:2] == ["", "stand-in"] and len(parts) == 4:
            body = self.releases.get(parts[2], {}).get(parts[3])
            if body is not None:
                return 200, {"Content-Type": "application/octet-stream"}, body
        return 404, {}, b"Not Found"


def release_directory(path):
    """(version, {asset name: bytes}) of a release directory written by `release.py assemble`."""
    path = Path(path)
    assets = {entry.name: entry.read_bytes() for entry in sorted(path.iterdir()) if entry.is_file()}
    versions = {json.loads(data)["version"] for name, data in assets.items()
                if name.startswith("release-") and name.endswith(".json")}
    if len(versions) != 1:
        raise SystemExit("the release directory must hold manifests of one version")
    return versions.pop(), assets


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--directory", type=Path, required=True, help="where the throwaway CA and certificate are written")
    parser.add_argument("--repository", default="owner/anj-cloud")
    parser.add_argument("--release", type=Path, action="append", default=[],
                        help="a release directory; the last one given is the latest")
    args = parser.parse_args(argv)
    standin = Standin(args.directory, args.repository)
    for directory in args.release:
        standin.publish(*release_directory(directory))
    print(json.dumps({"endpoint": standin.endpoint, "ca": str(standin.ca), "latest": standin.latest}), flush=True)
    try:
        standin.thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        standin.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
