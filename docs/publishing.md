# Publishing source and releases

Run these commands from the development repository. Both Check and Publish source need the maintainer's real
deployment profile and refuse to run with the placeholder one, because the household's values are read from
it. Set `ANJ_PROFILE` to select a profile. Install gitleaks and `dig` on the path: the commands use the
gitleaks found there and no other, and the check looks the gateway name up through the system resolver and
the public resolvers.

```sh
python3 tool/publish.py check
python3 tool/publish.py check <development-commit-id>
python3 tool/publish.py source <development-commit-id>
python3 tool/publish.py source <development-commit-id> --tag
python3 tool/publish.py source <development-commit-id> --tag --rc 2
```

Check exports the committed files of HEAD or the given commit into a temporary directory, runs
`tool/export_gate.py` on them, and discards the copy. It pushes nothing. The commands relay the check's own
lines and nothing else:

- `pass  <section>` or `FAIL  <section> (<count>)` for each section: secret scan, file and directory
  names, identifier scan, binary files, engine paths.
- Under a failed section, one line per finding: `<path>:<line>: <kind>` for a line of a text file,
  `<path>: <kind>` for a whole file, a binary file, or a name below the directory `<path>`. A finding names
  the place and the kind of value, never the value.
- `NOTE  <text>` when something was not checked or a test override was used. Read these lines: a Check with
  a NOTE is not the check a publish runs.
- `ERROR  <text>` when the check could not run, for example without gitleaks or when a lookup of the
  gateway name fails.
- `Export gate: <count> finding(s)` as the last line of a completed check.

Fix the content, or merge a reviewed exemption in `tool/gate_allowlist.txt` or a binary digest in
`tool/approved_binaries.txt` through a development pull request. Both lists are read from the running
checkout, so run from a checkout that holds the merged lists. Run Check again on the corrected commit. When
the export stops before the check, the refusal names the step in fixed words, for example a nested
repository or submodule in the commit, files that change on checkout, or an entry that could not be copied.

Publish source requires a clean tracked checkout whose `origin` is the development repository on GitHub
(`<owner>/anj-cloud-private`, with the owner of `[repo] github`). Its HEAD and the requested commit must be
on the freshly fetched development main, and the requested commit must be HEAD or one of its ancestors, so
the export rules, the check and its lists are never older than the files they are applied to. The check
runs strict (`tool/export_public.sh ... --strict`): it needs a real profile whose gateway host is under a
domain, and it accepts no substitute scanner and no test override. The command removes the `GITLEAKS` and
`ANJ_GATE_TEST_ADDRESSES` variables before it starts the check. A passing export becomes
one snapshot on public main, with the UTC publish date and development commit ID in its message. An
identical export reuses the current public commit. The public destination and optional identity and key
settings are under `[repo]` in the profile. The default SSH key is `~/.local/share/anj-cloud/publish-key`.
Configure its public half as the repository's write deploy key and have github.com's SSH host key in
known_hosts. The command uses `gh api` to read the owner's numeric ID unless the profile supplies the public
identity pair.

A requested tag uses the version of the public commit. The tag step reads CI through `gh api`, so `gh` must
be signed in to github.com with access to the public repository. The command waits up to 60 minutes for
that commit's main-branch CI run to succeed. At least one of its checks must have succeeded and none may
have failed, been cancelled or timed out; a skipped or neutral check does not count against it. If CI or
the tag push fails, the command exits with an error and reports the published commit ID. That commit stays
on main. Once CI passes, repeat the same command to add the tag. An existing tag keeps its target.

For a local rehearsal, pass `--stand-in-repo /absolute/path/to/repo.git` to `source` and supply the
public identity pair in the test profile. The stand-in receives the snapshot and any requested tag
directly. The development origin can also be a local repository for this rehearsal. A rehearsal still
refuses the placeholder profile, but its check is not strict: a test profile whose host does not resolve
names the addresses to refuse in `ANJ_GATE_TEST_ADDRESSES="<address>[,<address>...]"`, and the check prints
a NOTE line saying so. Only a rehearsal passes `GITLEAKS` on to the check. Check passes the address
override on as well and relays its NOTE line.

## Promote a reviewed candidate

Use the reviewed public commit SHA and the development commit that produced its source tree.

```sh
python3 tool/publish.py promote-rc <development-commit-id> <public-rc-tag> <public-commit-sha>
```

Run this from a clean checkout at the current private main. The command checks the development export
in strict mode and compares its Git tree to the reviewed candidate. It derives the final version from that
public commit and requires successful main CI and all platform build jobs for the exact candidate tag.
It creates the final tag at the candidate commit, even if public main has since advanced. Rerunning the
command confirms an existing final tag at the reviewed commit.

## Publish a release

Run the release publisher from a clean checkout on development main after the final public tag is on
main and `deploy/release.py assemble` has prepared the four packages and Windows setup.

```sh
python3 tool/publish.py release /absolute/path/to/assembled-release
```

Give the directory as written by `assemble`, with its four manifests, four packages, Windows setup and
checksums. Use the real profile with the publisher key and Android signer, and sign in to `gh` on
github.com with permission to manage releases on the public twin. Install `gitleaks`, `dig`, `openssl`
and the build host's `readelf` from binutils.
The command verifies the final tag on public main, the manifest signatures and version, and every asset
checksum. It takes the optional `release-notes/<version>.md` from that exact tagged tree. The release title
and heading come from the version.

The privacy check covers asset and member names, manifest and checksum text, the release notes, and
the contents of the Linux tar, macOS and Windows ZIPs, and Android APK. It checks text for secrets and
address shapes and checks binary contents for household values and recognizable secret strings. Public
publisher identifiers can appear in the artifacts. The Windows setup is checked by name and checksum.
The setup and Windows ZIP must also match both the size and SHA-256 of the corresponding assets from
the successful Windows workflow for that exact public tag.

After the checks pass, the command uploads to a draft and verifies the names, sizes and SHA-256 digests
reported by GitHub before publishing. Failed uploads or publication roll back the draft. If GitHub cannot
confirm cleanup after a failure, resolve that draft before retrying. The success receipt says
`Published release v<version> with 15 assets.`
