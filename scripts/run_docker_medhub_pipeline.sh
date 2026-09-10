#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCK_FILE="/tmp/medhub_pipeline_docker.lock"

cd "$PROJECT_DIR"
mkdir -p logs

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "$(date '+%Y-%m-%d %H:%M:%S') another medhub Docker pipeline run is already active"
  exit 1
fi

if [[ "${USE_SUDO_DOCKER:-0}" == "1" ]]; then
  DOCKER=(sudo docker)
else
  DOCKER=(docker)
fi

if "${DOCKER[@]}" compose version >/dev/null 2>&1; then
  exec "${DOCKER[@]}" compose run --rm medhub-pipeline "$@"
fi

if command -v docker-compose >/dev/null 2>&1; then
  exec docker-compose run --rm medhub-pipeline "$@"
fi

echo "Docker Compose is not available. Install the docker compose plugin or docker-compose." >&2
exit 1
