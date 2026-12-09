#!/bin/sh
# Entrypoint wrapper of the LangFlow service in task2/docker-compose.yml (mounted read-only at /foliochain/langflow).
#
#   entrypoint.sh start     (the service command) waits for the secrets, exports them into this process and execs
#                           LangFlow, so that they live only in the LangFlow process environment;
#   entrypoint.sh handover  (task2/stack.ps1 up and the smoke check run it with docker compose exec -T) copies its
#                           stdin to the waiting start process.
#
# The hand-over is exactly two lines, ANTHROPIC_API_KEY=<key> and PGPASSWORD=<read-only password>, through a FIFO
# on a tmpfs: no secret is in the compose file, the container configuration (docker inspect), a process argument,
# a file or the log. A recreated container waits again until the next task2/stack.ps1 up hands the secrets over.
set -eu

fifo=/run/foliochain/secrets

case "${1:-start}" in
start)
    rm -f "$fifo"
    mkfifo -m 600 "$fifo"
    trap 'rm -f "$fifo"' EXIT
    echo 'foliochain: waiting for the secrets from task2/stack.ps1 up (docker exec stdin).' >&2
    ANTHROPIC_API_KEY=
    PGPASSWORD=
    while IFS= read -r line; do
        case $line in
        'ANTHROPIC_API_KEY='?*) ANTHROPIC_API_KEY=${line#*=} ;;
        'PGPASSWORD='?*) PGPASSWORD=${line#*=} ;;
        *)
            echo 'foliochain: unexpected hand-over line; run task2/stack.ps1 up again.' >&2
            exit 1
            ;;
        esac
    done <"$fifo"
    rm -f "$fifo"
    if [ -z "$ANTHROPIC_API_KEY" ] || [ -z "$PGPASSWORD" ]; then
        echo 'foliochain: the hand-over lacked ANTHROPIC_API_KEY or PGPASSWORD; run task2/stack.ps1 up again.' >&2
        exit 1
    fi
    export ANTHROPIC_API_KEY PGPASSWORD
    echo 'foliochain: secrets received; starting LangFlow.' >&2
    exec langflow run
    ;;
handover)
    # The start process creates the FIFO right after the container starts; wait up to 120 s for it.
    tries=0
    while [ ! -p "$fifo" ]; do
        tries=$((tries + 1))
        if [ "$tries" -gt 1200 ]; then
            echo 'foliochain: LangFlow is not waiting for the secrets (no hand-over FIFO).' >&2
            exit 3
        fi
        sleep 0.1
    done
    exec cat >"$fifo"
    ;;
*)
    echo "foliochain: unknown action; use start or handover." >&2
    exit 2
    ;;
esac
