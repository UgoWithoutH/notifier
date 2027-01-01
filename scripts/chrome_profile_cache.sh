#!/usr/bin/env bash
# Keeps the Chrome profile of a *_get_session.py login between GitHub Actions runs, so the site sees the same
# browser again. The archive handled by actions/cache is encrypted: the repository is public and the profile
# holds session cookies.
#
# Usage: chrome_profile_cache.sh restore|save <platform>
# Needs CHROME_PROFILE_KEY; "save" also reads LOGIN_OUTCOME (outcome of the login itself, not of what follows it).
set -euo pipefail

action="$1"
platform="$2"
archive="chrome-profile-$platform.tar.gz.gpg"
profile=".${platform}_get_session_chrome_profile"

if [[ -z "${CHROME_PROFILE_KEY:-}" ]]; then
  echo "::warning::CHROME_PROFILE_KEY secret missing: the Chrome profile is not kept between runs."
  exit 0
fi

run_gpg() {
  gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-fd 3 "$@" 3<<<"$CHROME_PROFILE_KEY"
}

case "$action" in
  restore)
    if [[ ! -s "$archive" ]]; then
      echo "No saved Chrome profile: starting with an empty one."
    elif run_gpg --decrypt "$archive" | tar -xzf - -C "$HOME"; then
      echo "Chrome profile restored."
    else
      echo "::warning::The saved Chrome profile could not be restored: starting with an empty one."
      rm -rf "${HOME:?}/$profile"
    fi
    ;;
  save)
    if [[ "${LOGIN_OUTCOME:-}" == "unreachable" ]]; then
      echo "The login page was never reached: the saved Chrome profile is kept as it is."
      exit 0
    fi
    if [[ "${LOGIN_OUTCOME:-}" != "success" ]]; then
      # An empty archive replaces the profile, in case it is what the site refused.
      : > "$archive"
      echo "The login failed: the next run starts with an empty Chrome profile."
      exit 0
    fi
    # Caches and downloaded components are rebuilt by Chrome; Singleton* are the locks of this machine.
    tar -czf - -C "$HOME" \
      --exclude='*Cache*' --exclude='*_cache' --exclude='Singleton*' --exclude='Crashpad' \
      --exclude='optimization_guide*' --exclude='OptGuide*' --exclude='Safe Browsing*' --exclude='WidevineCdm' \
      "$profile" | run_gpg --symmetric --cipher-algo AES256 --output "$archive"
    echo "Chrome profile saved ($(du -h "$archive" | cut -f1), encrypted)."
    ;;
  *)
    echo "Unknown action: $action" >&2
    exit 1
    ;;
esac
