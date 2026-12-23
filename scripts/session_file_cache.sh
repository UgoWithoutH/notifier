#!/usr/bin/env bash
# Keeps a session file (cookies) encrypted while it goes through actions/cache: the repository is public.
#
# Usage: session_file_cache.sh restore|save <file>
# Needs CHROME_PROFILE_KEY. "restore" decrypts <file>.gpg into <file>. "save" replaces <file> with <file>.gpg and writes
# changed=true to GITHUB_OUTPUT when the session differs from the restored one, i.e. there is something new to cache.
set -euo pipefail

action="$1"
file="$2"
archive="$file.gpg"

if [[ -z "${CHROME_PROFILE_KEY:-}" ]]; then
  echo "::warning::CHROME_PROFILE_KEY secret missing: the session is not kept between runs."
  if [[ "$action" == "save" ]]; then
    rm -f "$file"
  fi
  exit 0
fi

run_gpg() {
  gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-fd 3 "$@" 3<<<"$CHROME_PROFILE_KEY"
}

case "$action" in
  restore)
    if [[ ! -s "$archive" ]]; then
      echo "No saved session."
    elif run_gpg --decrypt "$archive" > "$file.tmp"; then
      mv "$file.tmp" "$file"
      echo "Session restored."
    else
      echo "::warning::The saved session could not be decrypted."
      rm -f "$file.tmp"
    fi
    ;;
  save)
    # Whatever happens, the plain file must not end up in a cache.
    trap 'rm -f "$file"' EXIT
    if [[ ! -s "$file" ]]; then
      echo "No session to save."
      exit 0
    fi
    if [[ -s "$archive" ]] && run_gpg --decrypt "$archive" 2>/dev/null | cmp -s - "$file"; then
      echo "Session unchanged."
    else
      run_gpg --symmetric --cipher-algo AES256 --output "$archive" "$file"
      echo "changed=true" >> "${GITHUB_OUTPUT:-/dev/null}"
      echo "Session saved (encrypted)."
    fi
    ;;
  *)
    echo "Unknown action: $action" >&2
    exit 1
    ;;
esac
