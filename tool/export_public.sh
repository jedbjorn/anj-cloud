#!/usr/bin/env bash
# Build the public source tree: the tracked files of a checkout minus everything that is private
# or specific to one household, copied into a new directory and then checked by the gate.
#
#   tool/export_public.sh <out-dir> [--source <dir>] [--strict]
#   tool/export_public.sh --lint-working-tree
#
# <out-dir> must not exist. The script only copies and scans: it never pushes, never creates a
# repository and never talks to GitHub. Exit 0 means the export passed the gate; any other exit
# means do not publish the directory. Writes <out-dir>/EXPORT-MANIFEST.txt.
#
#   --source <dir>        Export the committed files of the clean checkout <dir> instead of this
#                         one. The exclusion rules below, the gate and its two list files are
#                         always this checkout's; the manifest names the commit of <dir>.
#   --strict              Passed on to the gate (tool/export_gate.py --strict): a real deployment
#                         profile is required and no substitute scanner or test override is
#                         accepted. A real publish runs strict.
#   --lint-working-tree   Check this checkout as it is: tracked files with their uncommitted
#                         changes plus untracked files that git does not ignore. Nothing is kept.
#
# The gate (tool/export_gate.py) needs gitleaks on PATH and reads the household identifiers to
# refuse from your deployment profile, so the public tree itself never contains them. No
# environment variable selects what is exported.
set -euo pipefail
# Only this script's own location, or --source, decides which checkout is exported.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_COMMON_DIR GIT_NAMESPACE
usage() {
  echo "usage: tool/export_public.sh <out-dir> [--source <dir>] [--strict] | --lint-working-tree" >&2
  exit 64
}
# A tool's own error text can quote a path, and a path can hold a household value. Every command
# below that takes a path has its messages dropped; a failure is reported here in fixed words.
fail() {
  echo "export_public: $1" >&2
  exit "${2:-66}"
}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd) || fail "could not find the script's own directory"
repo=$(git -C "$here" rev-parse --show-toplevel 2>/dev/null) || fail "the script is not inside a git checkout"
source_dir=$repo
working_tree=false
gate_options=()
git_files=(--cached)
if [[ ${1-} == --lint-working-tree ]]; then
  (( $# == 1 )) || usage
  working_tree=true
  lint_dir=$(mktemp -d 2>/dev/null) || fail "could not create a temporary directory"
  trap 'rm -rf -- "$lint_dir" 2>/dev/null' EXIT
  out=$lint_dir/tree
  git_files+=(--others --exclude-standard)
else
  out=${1-}
  [[ -n $out && $out != -* ]] || usage
  shift
  while (( $# )); do
    case $1 in
      --source)
        (( $# >= 2 )) || usage
        source_dir=$(git -C "$2" rev-parse --show-toplevel 2>/dev/null) && [[ $source_dir -ef $2 ]] ||
          fail "--source must name the top directory of a git checkout" 64
        shift 2 ;;
      --strict) gate_options+=(--strict); shift ;;
      *) usage ;;
    esac
  done
fi
[[ $out == /* ]] || out=$PWD/$out
[[ ! -e $out && ! -L $out ]] || fail "the output directory already exists; give a new directory" 64
cd "$source_dir" 2>/dev/null || fail "could not enter the checkout"
if ! "$working_tree"; then
  changed=$(git status --porcelain --untracked-files=no 2>/dev/null) || fail "could not read the state of the checkout"
  [[ -z $changed ]] ||
    fail "tracked files have uncommitted changes; commit them so the manifest names the exact source" 64
fi
commit=$(git rev-parse --verify HEAD 2>/dev/null) || fail "the checkout has no commit"

# Paths that never leave the private repository: the engine and agent files, the private
# plan, the release operator tools, and the Android probe spike with its run results.
# A path ending in / is a directory prefix.
exclude=(
  sc CLAUDE.md AGENTS.md opencode.json
  .sc-state/ .subfloor/ .super-coder/ .claude/ .agents/ .opencode/ shared/ specs_sc/ docs_sc/
  docs/implementation-plan.md
  tool/configure_signing.py tests/test_configure_signing.py
  tool/private_release_scan.py tests/test_private_release_scan.py
  apps/android-probe/
)
excluded=()
count=0
position=0
mkdir -p -- "$out" 2>/dev/null || fail "could not create the output directory"
# Keep the counters in this shell and propagate enumeration failures through pipefail.
shopt -s lastpipe
git ls-files -z --deduplicate "${git_files[@]}" 2>/dev/null | while IFS= read -r -d '' file; do
  position=$((position + 1))
  skip=0
  for rule in "${exclude[@]}"; do
    if [[ $rule == */ ]]; then [[ $file == "$rule"* ]] && skip=1; else [[ $file == "$rule" ]] && skip=1; fi
  done
  if (( skip )); then excluded+=("$file"); continue; fi
  if "$working_tree"; then
    [[ -e $file || -L $file ]] || continue  # locally deleted
    parent=$file
    while [[ $parent == */* ]]; do
      parent=${parent%/*}
      [[ ! -L $parent ]] || continue 2  # tracked directory replaced by a symlink
    done
  fi
  if [[ -d $file && ! -L $file ]]; then
    # A git repository inside the tree. git lists it as one entry and does not look inside.
    "$working_tree" || fail "a nested git repository or submodule cannot be exported" 65
    # Lint leaves it out. The gate checks its name and prints the line that names it.
    gate_options+=(--skipped-repository "${file%/}")
    continue
  fi
  # The file is named by its position only: `git ls-files --deduplicate <options>` shows which it is.
  [[ $file != */* ]] || mkdir -p -- "$out/${file%/*}" 2>/dev/null ||
    fail "could not copy entry $position of the listing (git ls-files --deduplicate ${git_files[*]})"
  cp -P -- "$file" "$out/$file" 2>/dev/null ||
    fail "could not copy entry $position of the listing (git ls-files --deduplicate ${git_files[*]})"
  count=$((count + 1))
done || fail "could not list the files of the checkout"

# The engine's managed block of .gitignore is private too.
if [[ -f $out/.gitignore ]]; then
  sed -i '/^# >>> subfloor managed ignores >>>$/,/^# <<< subfloor managed ignores <<<$/d' "$out/.gitignore" 2>/dev/null ||
    fail "could not edit the exported .gitignore"
fi

{
  {
    echo "source commit: $commit"
    echo "files exported: $count"
    echo "tracked paths excluded: ${#excluded[@]}"
    echo "exclusion rules:"
    printf '  %s\n' "${exclude[@]}"
    echo "excluded tracked paths (first 200):"
    printf '  %s\n' "${excluded[@]:0:200}"
  } > "$out/EXPORT-MANIFEST.txt"
} 2>/dev/null || fail "could not write the manifest"

if [[ -f $here/private_release_scan.py ]] && ! python3 "$here/private_release_scan.py" "$out" >/dev/null 2>&1; then
  echo "ERROR  the private source check refused the export"
  exit 1
fi

# The gate prints its result, errors included, on standard output in fixed words.
status=0
python3 "$here/export_gate.py" ${gate_options[@]+"${gate_options[@]}"} "$out" 2>/dev/null || status=$?
(( status <= 1 )) || fail "the check could not be started" "$status"
exit "$status"
