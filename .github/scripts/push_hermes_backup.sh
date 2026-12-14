#!/usr/bin/env bash
set -euo pipefail
# Build, filter, encrypt, chunk when needed, and push a Hermes state snapshot.
#
# Payload layout: the snapshot files live on a dedicated branch ("snapshots" by
# default) that is force-pushed on every run. Two reasons:
#   1. A force-push can never be rejected as non-fast-forward, which is what
#      silently killed every backup run before.
#   2. The snapshot blobs never accumulate in the default branch's history, so
#      the repository stops growing by ~40 MB per run.
# The default branch keeps only the small manifest for humans.
#
# Every failure mode is logged distinctly and a push failure is fatal.
source_dir="${1:?source directory required}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="${RUNNER_TEMP:-/tmp}/state-out"
work="${RUNNER_TEMP:-/tmp}/state-push"
snap_branch="${HERMES_BACKUP_SNAPSHOT_BRANCH:-snapshots}"
rm -rf "$out" "$work"
mkdir -p "$out" "$work"

prepare_script="$source_dir/prepare_hermes_backup.py"
encrypt_script="$source_dir/encrypt_hermes_backup.py"
raw="$out/hermes-state.raw.zip"
if [ -x "$HOME/.local/bin/hermes" ]; then
  echo "Creating Hermes backup archive"
  if ! "$HOME/.local/bin/hermes" backup -o "$raw" -k 0; then
    echo "::error title=Backup::hermes backup failed - state not saved"
    exit 1
  fi
else
  echo "::error title=Backup::hermes CLI is not installed - state not saved"
  exit 1
fi

echo "Filtering regenerable trees and secret values"
if ! python3 "$prepare_script" "$raw" "$out"; then
  echo "::error title=Backup::could not prepare the reduced Hermes archive - state not saved"
  exit 1
fi

# -x (executable), not -d: the .bin/omniroute path is a symlink to a file, so
# a directory test always failed and the OmniRoute state was never captured.
if [ -x "$HOME/omniroute-app/node_modules/.bin/omniroute" ] && [ -d "$HOME/.omniroute" ]; then
  if ! ( cd "$HOME" && zip -qr "$out/omniroute-state.zip" .omniroute -x '.omniroute/logs/*' ); then
    echo "::error title=Backup::omniroute backup failed - state not saved"
    exit 1
  fi
fi

echo "Encrypting the Hermes archive (the token is the encryption key)"
if ! python3 "$encrypt_script" "$out/hermes-state.zip" "$out" --name hermes-state.zip; then
  echo "::error title=Backup::could not encrypt the Hermes archive - state not saved"
  exit 1
fi
if [ -f "$out/omniroute-state.zip" ]; then
  echo "Encrypting the OmniRoute archive (the token is the encryption key)"
  if ! python3 "$encrypt_script" "$out/omniroute-state.zip" "$out" --name omniroute-state.zip; then
    echo "::error title=Backup::could not encrypt the OmniRoute archive - state not saved"
    exit 1
  fi
fi

existing=()
for file in "$out"/hermes-state.zip.enc "$out"/hermes-state.zip.enc.part* \
            "$out"/omniroute-state.zip.enc "$out"/omniroute-state.zip.enc.part*; do
  [ -f "$file" ] && existing+=("$file")
done
[ "${#existing[@]}" -gt 0 ] || {
  echo "::error title=Backup::no state captured - state not saved"
  exit 1
}

branch="$(curl -fsSL -H "Authorization: Bearer ${HERMES_BACKUP_TOKEN}" \
  "https://api.github.com/repos/${HERMES_BACKUP_REPO}" | jq -r '.default_branch // empty')"
branch="${branch:-main}"

cat > "$work/.git-askpass.sh" <<'SH'
#!/usr/bin/env bash
case "$1" in
  *Username*) printf '%s\n' x-access-token ;;
  *Password*) printf '%s\n' "$HERMES_BACKUP_TOKEN" ;;
  *) exit 1 ;;
esac
SH
chmod 700 "$work/.git-askpass.sh"
export GIT_ASKPASS="$work/.git-askpass.sh"
export GIT_TERMINAL_PROMPT=0

repo_url="https://github.com/${HERMES_BACKUP_REPO}.git"
clone_dir="$work/clone"
push_ok=0
last_error=""
for attempt in 1 2 3; do
  rm -rf "$clone_dir"
  if git ls-remote --exit-code --heads "$repo_url" "$snap_branch" >/dev/null 2>&1; then
    clone_args=(--quiet --no-tags --depth 1 --single-branch --branch "$snap_branch")
  else
    clone_args=(--quiet --no-tags)
  fi
  if ! git clone "${clone_args[@]}" "$repo_url" "$clone_dir"; then
    echo "Backup clone failed (attempt $attempt)"
    last_error="clone failure"
    sleep 2
    continue
  fi
  cd "$clone_dir" || exit 1
  git fetch --quiet origin || true
  if git ls-remote --exit-code --heads origin "$snap_branch" >/dev/null 2>&1; then
    if ! git checkout -q -B "$snap_branch" "origin/$snap_branch"; then
      echo "Backup branch checkout failed (attempt $attempt)"
      last_error="checkout failure"
      cd /
      continue
    fi
  else
    git checkout -q --orphan "$snap_branch"
  fi
  # Replace the previous snapshot wholesale: no stale files may survive.
  git rm -rq --cached . >/dev/null 2>&1 || true
  find . -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} + 2>/dev/null || true
  for file in "${existing[@]}"; do cp -f "$file" ./; done
  {
    echo "created_utc=${stamp}"
    echo "repo=${HERMES_BACKUP_REPO}"
    echo "branch=${snap_branch}"
    echo "files=$(printf '%s ' "${existing[@]##*/}")"
    echo "secrets=encrypted with the repository backup token; values never stored in plaintext"
  } > manifest.txt
  git add -A -- .
  if git diff --cached --quiet; then
    echo "No snapshot changes to commit"
    push_ok=1
    break
  fi
  if ! git -c user.name=github-actions -c user.email=github-actions@github.com \
      commit -q -m "state $stamp"; then
    echo "Backup commit failed (attempt $attempt)"
    last_error="commit failure"
    cd /
    continue
  fi
  push_log="$work/push.log"
  # Force-push: the snapshot branch is a single-slot store, never a history.
  if git push --force origin "HEAD:refs/heads/$snap_branch" >"$push_log" 2>&1; then
    push_ok=1
    echo "state ($stamp) pushed to ${HERMES_BACKUP_REPO} (branch ${snap_branch})"
    break
  fi
  last_error="$(tr '\n' ' ' < "$push_log")"
  if grep -Eqi 'non-fast-forward|fetch first|stale info|rejected' "$push_log"; then
    echo "Backup push rejected (non-fast-forward; attempt $attempt)"
  elif grep -Eqi 'large files|GH001|exceeds 100 MB|100 MB' "$push_log"; then
    echo "Backup push rejected (file size / GH001; attempt $attempt)"
  elif grep -Eqi '403|forbidden|permission denied|authentication failed' "$push_log"; then
    echo "Backup push rejected (authentication or permission; attempt $attempt)"
  else
    echo "Backup push rejected (attempt $attempt)"
  fi
  echo "Push error: $last_error"
  cd /
  sleep 2
done
rm -f "$work/.git-askpass.sh"
if [ "$push_ok" != 1 ]; then
  echo "::error title=Backup::push failed after retries ($last_error) - state not saved"
  exit 1
fi
