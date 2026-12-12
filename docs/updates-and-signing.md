# Updates and release signing

Your gateway serves each client's next release, and clients check it over their own authenticated connection.
Your server takes that release from the published release of a public GitHub repository, checks it, and hands
it to its own gateway; devices never ask GitHub. Nothing is trusted because it came from the network: every
release is checked on the server and again on the device against a key or certificate that you control.

![An update offer on Android: version, size and Download and install](images/android-update-available.png)

## How a device decides

| Platform | What it checks |
|---|---|
| Linux, macOS, Windows (desktop) | An Ed25519 signature over the release manifest, by the key built into the running app (`key_id` is the first 16 hex characters of that key's SHA-256); the manifest's target, version code (must be higher), size and SHA-256 against the downloaded archive |
| Android | The APK must be signed with the same certificate as the installed app (Android enforces this); the app also checks the package's size and SHA-256 and the manifest's signer against the one it carries |

Windows follows the desktop row. It is the newest of the desktop clients: its update path has been run end to
end on one Windows 10 machine with test builds (see [Windows](clients.md#windows)).

A device whose app was built without your key shows no update notices at all. Updates wait for pending uploads
and for files being edited; the person chooses **Update now** or **Later**.

Desktop apps check your gateway when they start (without waiting for the first sync, however large the
library), every 6 hours, and when the person chooses **Check for updates** in the app menu. That menu item
always says what happened: checking, up to date (with the installed version), a newer version downloading
(then **Update available**), could not check (the reason is its tooltip), or **Update could not be verified**;
it also brings back an offer dismissed with **Later**. Android has the same menu item.

## Create your keys (once)

```bash
python3 deploy/release.py keygen
python3 apps/client/tool/android/release_android.py keygen
```

Both print only public facts: the desktop key id and public key line, and the Android certificate SHA-256. Put
them in the `[release]` section of your deployment profile (`public_key`, `key_id`, `android_signer_sha256`).
The private desktop key lives in `~/.local/share/anj-cloud/release-key/` and the Android keystore in
`~/.local/share/anj-cloud/signing/android/`; keep an offline copy of each and never put them in the
repository, the VM or a chat.

Builds read the profile through `apps/client/tool/apply_profile.py`, which writes the public key file and the
default server address into the build tree. Those files are generated and untracked.

## How a release reaches your devices

A client release is published once, as a release of the public repository named in your profile
(`[repo] github`). Every hour, and a few minutes after it starts, your server asks that repository for the
latest release, one target at a time (`deploy/release_fetch.py`):

1. It asks `https://github.com/<owner>/<repo>/releases/latest/download/release-<target>.json`, without sign-in.
   The request carries no cookie, no credential and nothing that names your household, an account, a device or
   the server. Redirects are followed only over `https`, only to `github.com` or a host ending in
   `.githubusercontent.com`, and at most 5 times.
2. No manifest (404) means the latest release has nothing for that target.
3. The manifest must be at most 16 KiB, follow the field rule, name the target, and carry a signature of your
   release key (`[release] public_key` and `key_id`). For Android its `signer_sha256` must also equal your
   certificate (`[release] android_signer_sha256`).
4. A version code that is not higher than the one your gateway serves means nothing to do.
5. A release that needs a newer server is held (see below).
6. The package is downloaded from `https://github.com/<owner>/<repo>/releases/download/v<version>/<asset>` to a
   temporary file on the data disk. The download stops at the manifest's size, and the size and SHA-256 must
   match. A manifest size above 1 GiB is refused.
7. The package and the manifest, without its server-only fields, are published to the gateway with the
   operator's `release-publish`. The gateway repeats its own size and SHA-256 check and keeps two releases per
   target, as before.

Each target stands alone: a failure for one does not stop the others, and it is tried again at the next run.
Only one run works at a time. The job runs in the server VM as the operator account, outside the gateway
container; the gateway keeps its internal network and gets no route to the internet. A server whose settings
name no repository or no release key does not fetch.

```bash
python3 -m deploy.access_operator --project anj-cloud-prod --state-root /srv/anj-cloud/state release-fetch   # run it now
python3 -m deploy.access_operator --project anj-cloud-prod --state-root /srv/anj-cloud/state releases        # served release and last fetch, per target
```

`releases` shows for each target the time and result of the last fetch: `published`, `nothing new`,
`held for a server update`, `could not reach GitHub`, or `refused` with the check that failed. `could not
publish` means the release passed every check and the gateway did not take it (for example it is stopped).
While a backup or a restore runs nothing is published: the run is skipped, and the next one tries again. No
alert is sent; the result is shown on request.

A device that is not paired, or whose gateway cannot be reached, gets no update and is updated by a manual
install. A release that is deleted or made a pre-release after your server fetched it stays served; to withdraw
it, publish a higher one.

### What a public release contains

| Asset | Name |
|---|---|
| Linux package | `anj-cloud-linux-x86_64-<commit>.tar.gz` |
| Windows package | `anj-cloud-<commit>-windows-x86_64.zip`, with the setup program `AnJ-Cloud-Setup.exe` beside it |
| macOS package | `anj-cloud-macos-arm64-<bundle version>-<commit>.zip` |
| Android package | `anj-cloud-<version>.apk` |
| Manifest, one per target | `release-linux-x86_64.json`, `release-windows-x64.json`, `release-macos-arm64.json`, `release-android-arm64.json`; the names never change |
| Checksums | `<package>.sha256` for each package, and `SHA256SUMS` |

The tag is `v<version>`; the release is not a draft and not a pre-release. A manifest holds the fields a
device receives, plus fields for the server only: `asset` (the package's file name in the same release, never a
path or an address) and `requires_server` on every target, and `key_id` and `signature` also on Android. The
release key signs the same lines for all four targets (`anj-cloud release v1`, then target, version, version
code, size, SHA-256 and key id), so a server checks every target by one rule. The server removes the
server-only fields before it publishes, so a device receives exactly the manifest it received before.

### Releases that need a newer server

The server source states one whole number, the server level (`services/access/server_level.py`). A developer
raises it by one in the same change that makes clients depend on something new in the server. The release tool
reads the level from the released commit and writes it into every manifest as `requires_server`. A server
whose running gateway is at a lower level does not publish that release: it records `held for a server update`
and looks again at every run. After the server is upgraded, the next run publishes it; nobody publishes by
hand. `requires_server` is not signed: changing it can delay or hasten an offer, and cannot make a device
install anything your release key did not sign.

## Build the Windows release

The [Windows release workflow](../.github/workflows/windows-release.yml) runs when the public
repository receives a release tag. The tag must name a commit on public `main` and match the release
version calculated from that commit. Both `v<version>` and `v<version>-rc.<n>` build and sign. To test
an unsigned setup, run the workflow manually on the development branch in GitHub Actions.

The workflow uses pinned Flutter and Inno Setup. On release tags the `signing` environment supplies
the Ed25519 release public key and access to Azure Artifact Signing. The workflow signs
`anj_cloud.exe`, `anj-cloud-manager.exe` and `anj_rootfs.dll`, then builds the zip and records their
signed digests in its receipt. It builds `AnJ-Cloud-Setup.exe` around those exact zip bytes and signs the
setup. It checks all four signatures for a valid timestamp and publisher AnJ Arch-Tech LLC. The
run uploads the zip, setup and their two checksum files as `windows-release`.

## Prepare a public release

One command assembles the four clients built for the tag `v<version>`. It checks the three packages
you supply and downloads the Windows zip and setup from the latest Windows release workflow run
for the tag and commit, after it succeeds. Run it with the GitHub CLI and an `innoextract` build that supports Inno Setup
6.4.0 (the [upstream source](https://github.com/dscharrer/innoextract/tree/6e9e34ed0876014fdb46e684103ef8c3605e382e)
supports it). The command writes a local release directory.

```bash
python3 deploy/release.py assemble --version <version> --public-repo <a full clone> \
    --linux <tar.gz> --macos <zip> --android <unsigned apk> \
    --out /absolute/absent/dir
```

The public repository is the one your profile names (`[repo] github`): the tag, `main` and the release numbers
are all read there. The clone only holds the objects; where its own `origin` points does not matter.

It refuses, and writes nothing, unless: the tag exists in the public repository and names a commit on its
`main` (this tool never creates the tag); all four targets name that commit, version and release number;
the Windows zip and setup match the tag run's checksums and extracting the setup yields the same zip;
each desktop package trusts your release key and that key's id equals `key_id` in your
profile; and the release number is above every release of the repository. It signs the Android package, which
is built unsigned in public, with your keystore and confirms the certificate equals `android_signer_sha256`.
The directory then holds the packages, their `.sha256` files, the four signed manifests, the Windows setup with
its checksum, and `SHA256SUMS`. Private keys stay where they are; nothing private is written to the directory.

The publish step of the public repository uploads that directory as a draft, reads it back and publishes it.
Devices and servers see nothing before that last step. After it:

```bash
python3 deploy/release.py confirm --dir /absolute/dir
```

fetches the four manifest addresses without sign-in and compares them with the directory, runs `release-fetch`
on your server, and compares what the gateway now serves.

## Publish to a gateway by hand

`release.py publish` is no longer part of a normal release. It stays for development and review stacks, and as
the manual way into production if GitHub cannot be used.

```bash
# Linux
python3 apps/client/tool/package_linux.py /absolute/absent/dir
python3 deploy/release.py publish --target linux-x86_64 --artifact /absolute/absent/dir/anj-cloud-linux-x86_64-<commit>.tar.gz --dry-run
# macOS: tool/macos/release_macos.sh <commit> <out>   then   release.py publish --target macos-arm64 --artifact <zip>
# Windows (on a Windows build machine; tested on one Windows 10 machine only, see clients.md#windows):
#   tool\windows\package.ps1 -SourceHead <commit> -VersionCode <n> -Version <v>
#   then   release.py publish --target windows-x64 --artifact <zip>
# Android
python3 apps/client/tool/android/release_android.py build /absolute/absent/dir
python3 deploy/release.py publish --target android-arm64 --artifact /absolute/absent/dir/anj-cloud-<version>.apk
```

`publish` refuses unless the release's commit is on `origin/main`, the version code is higher than the served
one, the artifact trusts the key that signs it, and that key's id equals `key_id` in your profile (Android: the
APK's certificate equals `android_signer_sha256`). Use `--dry-run` first.

## Rotation

No command rotates a key and there is no remote revocation: every installed app keeps trusting what it was
built or installed with. Rotate only when a key is lost or may be known to someone else; the steps for the
desktop key and the Android certificate, and what each device must do, are in `services/access/README.md`
("Rotating a release key"). Until you finish them, publish nothing.

## Release numbering

`apps/client/release-version.json` is the committed release number for every platform. Increment it
before each release; all packagers and publishing checks read the exact source commit. Version 167
is the first allocation after the public repository export, so devices already running 166 can update.
Numbers must stay at or below 2100000000 for Android. Rewriting or squashing Git history never changes
a release number. A new build cannot reuse a number already served to clients.

`release.py assemble` checks the number against the destination repository itself (the same check as
`python3 deploy/client_version.py HEAD --check-github owner/anj-cloud`): it reads every published and
draft release page and refuses reused/older numbers or ambiguous metadata. A release is all four
platforms under one tag; an Android-only release marked latest would hide the desktop manifests from
every server, so no tool creates one.
These GitHub metadata checks govern publication; client authenticity still depends on the pinned
signing key/certificate. Serialize release publication; do not have two operators publish concurrently.
