#!/usr/bin/env bash
# Usage: run_get_session_for_month_range.sh <python module> <MM/AAAA start> <MM/AAAA end>
# Runs a *_get_session helper (real Chrome on a virtual display) once for the whole month range: the helper reads
# REPORT_DATE_MONTHS (last day of every month, JJ/MM/AAAA). Both months empty = current month.
set -euo pipefail

module="$1"
START_MONTH="${2:-}"
END_MONTH="${3:-}"

if [[ -n "$START_MONTH" || -n "$END_MONTH" ]]; then
  START_MONTH="${START_MONTH:-$END_MONTH}"
  END_MONTH="${END_MONTH:-$START_MONTH}"
  month_re='^(0[1-9]|1[0-2])/[0-9]{4}$'
  if [[ ! "$START_MONTH" =~ $month_re || ! "$END_MONTH" =~ $month_re ]]; then
    echo "start_month/end_month must be in MM/AAAA format." >&2
    exit 1
  fi
  current="${START_MONTH##*/}-${START_MONTH%%/*}-01"
  end="${END_MONTH##*/}-${END_MONTH%%/*}-01"
  if [[ $(date -d "$current" +%s) -gt $(date -d "$end" +%s) ]]; then
    echo "start_month ($START_MONTH) is after end_month ($END_MONTH)." >&2
    exit 1
  fi
  months=""
  while [[ $(date -d "$current" +%s) -le $(date -d "$end" +%s) ]]; do
    months="${months:+$months,}$(date -d "$current +1 month -1 day" +%d/%m/%Y)"
    current=$(date -d "$current +1 month" +%Y-%m-%d)
  done
  export REPORT_DATE_MONTHS="$months"
  echo "$module: REPORT_DATE_MONTHS=$REPORT_DATE_MONTHS"
fi

xvfb-run -a --server-args="-screen 0 1280x960x24" python -m "$module"
