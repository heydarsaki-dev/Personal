#!/usr/bin/env bash
set -euo pipefail
# Restore the newest Hermes and OmniRoute backups from the private repo.
#
# The snapshot payload lives on a dedicated branch ("snapshots" by default)
# that is force-pushed on every backup run; the default branch may still hold
# older snapshots, so it is used as a fallback.
# Supports encrypted single files, encrypted chunks, and legacy plain zips.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

if [ -z "${HERMES_BACKUP_TOKEN:-}" ]; then
  echo "HERMES_BACKUP_TOKEN not set - starting from scratch"
  exit 0
fi

cat > "$work/.git-askpass.sh" <<'SH'
#!/usr/bin/env bash
case "$1" in
  *Username*) printf '%s\n' x-access-token ;;
  *Password*) printf '%s\n' "$HERMES_BACKUP_TOKEN" ;;
  *) exit 1 ;;
esac
SH
chmod 700 "$work/.git-askpass.sh"

repo_url="https://github.com/${HERMES_BACKUP_REPO}.git"
snap_branch="${HERMES_BACKUP_SNAPSHOT_BRANCH:-snapshots}"
default_branch="${HERMES_BACKUP_BRANCH:-main}"

clone_repo() {
  local branch="$1" dest="$2"
  # GIT_ASKPASS must be exported here too: `git ls-remote` authenticates too,
  # and an unauthenticated ls-remote makes a readable private repo look absent.
  if GIT_ASKPASS="$work/.git-askpass.sh" GIT_TERMINAL_PROMPT=0 \
      git ls-remote --exit-code --heads "$repo_url" "$branch" >/dev/null 2>&1; then
    GIT_ASKPASS="$work/.git-askpass.sh" GIT_TERMINAL_PROMPT=0 \
      git clone --quiet --depth 1 --branch "$branch" "$repo_url" "$dest"
  else
    return 2
  fi
}

repo=""
for candidate in "$snap_branch" "$default_branch"; do
  rm -rf "$work/clone"
  if clone_repo "$candidate" "$work/clone"; then
    repo="$work/clone"
    echo "Restoring from backup branch: $candidate"
    break
  fi
done
rm -f "$work/.git-askpass.sh"
if [ -z "$repo" ]; then
  echo "No readable backup repo - fresh start"
  exit 0
fi

# restore_encrypted_or_plain <base name> <destination zip>
restore_archive() {
  local base="$1" dest="$2"
  if compgen -G "$repo/$base.enc.part*" > /dev/null; then
    echo "Encrypted chunked $base detected"
    local encrypted="$work/$base.enc"
    : > "$encrypted"
    while IFS= read -r part; do
      cat "$part" >> "$encrypted" || {
        echo "::warning title=Restore::could not read chunk $(basename "$part") - fresh start"
        return 1
      }
    done < <(find "$repo" -maxdepth 1 -type f -name "$base.enc.part*" | sort)
    echo "Reassembled $(find "$repo" -maxdepth 1 -type f -name "$base.enc.part*" | wc -l) encrypted chunk(s)"
    if ! HERMES_BACKUP_ENC_PASS="$HERMES_BACKUP_TOKEN" openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 \
        -in "$encrypted" -out "$dest" -pass env:HERMES_BACKUP_ENC_PASS 2>/dev/null; then
      echo "::warning title=Restore::could not decrypt $base - fresh start"
      rm -f "$dest"
      return 1
    fi
  elif [ -f "$repo/$base.enc" ]; then
    echo "Encrypted single-file $base detected"
    if ! HERMES_BACKUP_ENC_PASS="$HERMES_BACKUP_TOKEN" openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 \
        -in "$repo/$base.enc" -out "$dest" -pass env:HERMES_BACKUP_ENC_PASS 2>/dev/null; then
      echo "::warning title=Restore::could not decrypt $base - fresh start"
      rm -f "$dest"
      return 1
    fi
  elif compgen -G "$repo/$base.part*" > /dev/null; then
    echo "Chunked $base detected"
    : > "$dest"
    while IFS= read -r part; do
      cat "$part" >> "$dest" || {
        echo "::warning title=Restore::could not read chunk $(basename "$part") - fresh start"
        rm -f "$dest"
        return 1
      }
    done < <(find "$repo" -maxdepth 1 -type f -name "$base.part*" | sort)
    echo "Reassembled $(find "$repo" -maxdepth 1 -type f -name "$base.part*" | wc -l) chunk(s)"
  elif [ -f "$repo/$base" ]; then
    echo "Single-file $base detected"
    cp "$repo/$base" "$dest"
  else
    return 2
  fi
  # Validate the central directory and every member CRC before import.
  if ! unzip -tqq "$dest"; then
    echo "::warning title=Restore::$base failed archive validation - skipped"
    rm -f "$dest"
    return 1
  fi
  return 0
}

restore_zip=""
if restore_archive hermes-state.zip "$HOME/hermes-restore.zip"; then
  restore_zip="$HOME/hermes-restore.zip"
  echo "RESTORE_ZIP=$restore_zip" >> "$GITHUB_ENV"
  echo "Hermes backup archive validated"
elif [ $? -eq 2 ]; then
  echo "no backup zip found - starting from scratch"
fi

omniroute_zip="$HOME/omniroute-restore.zip"
if restore_archive omniroute-state.zip "$omniroute_zip"; then
  unzip -oq "$omniroute_zip" -d "$HOME"
  chmod 600 "$HOME/.omniroute/.env" 2>/dev/null || true
  rm -f "$omniroute_zip"
  echo "OmniRoute backup archive validated and extracted"
fi
