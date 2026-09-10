#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"
mkdir -p logs

{
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') medhub cron smoke test ====="
  echo "USER=${USER:-unknown}"
  echo "HOME=${HOME:-unknown}"
  echo "KRB5CCNAME=${KRB5CCNAME:-not-set}"
  "$PROJECT_DIR/scripts/run_daily_medhub_pipeline.sh" --dry-run
} >> "$PROJECT_DIR/logs/cron_smoke_test.log" 2>&1
