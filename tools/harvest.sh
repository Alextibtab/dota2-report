#!/usr/bin/env bash
# Start, stop or check the week-long OpenDota harvest (a systemd user unit).
# Starting again after a stop resumes: the window, the call budget and
# everything already fetched are kept (see data/progress/harvest.json).
# 15 Nov 2026: extended by 200,000 calls from the 337,216 spent by then, and
# by a fresh week (12 days from the 10 Nov start ends 22 Nov, 23:52 UTC).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$ROOT/data/progress/harvest.log"
case "${1:-status}" in
  start)
    systemd-run --user --unit=dota-harvest --collect \
      -p RuntimeMaxSec=8d -p WorkingDirectory="$ROOT" \
      -p StandardOutput="append:$LOG" -p StandardError="append:$LOG" \
      -p Environment="PATH=/usr/local/bin:/usr/bin:/bin:$HOME/.deno/bin" \
      /usr/bin/python3 scraper.py harvest --days 12 --daily-budget 0 \
      --total-budget 537216 --per-kind 150 --interval 0.3 \
      --workers 4 --match-batch 16000
    ;;
  stop)
    systemctl --user stop dota-harvest
    ;;
  status)
    systemctl --user is-active dota-harvest || true
    cat "$ROOT/data/progress/harvest.json"
    ;;
  *)
    echo "usage: $0 start|stop|status" >&2
    exit 2
    ;;
esac
