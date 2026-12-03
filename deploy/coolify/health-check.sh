#!/usr/bin/env bash
set -euo pipefail
: "${AIW_APPLICATION_UUID:?Set the Coolify application UUID}"
[[ "$AIW_APPLICATION_UUID" =~ ^[a-z0-9]{24}$ ]]
for service in pkb-postgres pkb-gateway; do
    ids=$(podman ps -q --filter "label=com.docker.compose.project=$AIW_APPLICATION_UUID" \
        --filter "label=com.docker.compose.service=$service")
    while IFS= read -r id; do
        [[ -n "$id" ]] || continue
        if podman healthcheck run "$id"; then
            continue
        else
            result=$?
            # 1 is an observed failed application probe, already recorded by Podman.
            [[ "$result" = 1 ]] || exit "$result"
        fi
    done <<< "$ids"
done
