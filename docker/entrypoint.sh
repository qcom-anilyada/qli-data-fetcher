#!/bin/sh
set -eu

# Default is one verified run then exit, not a silent cron loop. Flip
# CRON_ENABLED=true only after that one run has been checked by hand.
if [ "${CRON_ENABLED:-false}" = "true" ]; then
    exec supercronic /app/docker/crontab
fi

exec /app/docker/run-ingest.sh
