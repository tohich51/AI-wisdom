#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! $1 =~ ^[a-f0-9]{40}$ ]]; then
    printf 'Usage: bash deploy/coolify/build-image.sh <commit-sha> <build-receipt>\n' >&2
    exit 2
fi

revision=$1
receipt=$2
python_image='docker.io/library/python@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e'
image="localhost/ai-wisdom-cloud-build:$revision"
source=$(git rev-parse --show-toplevel)
resolved=$(git -C "$source" rev-parse --verify "$revision^{commit}")
if [[ "$resolved" != "$revision" ]]; then
    printf 'Requested commit did not resolve exactly\n' >&2
    exit 1
fi

context=$(mktemp -d)
trap 'rm -rf -- "$context"' EXIT
git -C "$source" archive "$revision" | tar -x -C "$context"
mkdir "$context/dist"

podman run --rm --platform linux/amd64 \
    --volume "$context:/src:ro" --volume "$context/dist:/out:rw" \
    --workdir /src \
    "$python_image" \
    python -m pip wheel --no-deps --wheel-dir /out .
podman build --platform linux/amd64 \
    --ignorefile "$context/containers/.containerignore" \
    --build-arg "PYTHON_IMAGE=$python_image" \
    --label "org.opencontainers.image.revision=$revision" \
    --file "$context/containers/Containerfile" --tag "$image" "$context"

actual=$(podman image inspect \
    --format '{{.Os}}/{{.Architecture}} {{index .Labels "org.opencontainers.image.revision"}}' \
    "$image")
if [[ "$actual" != "linux/amd64 $revision" ]]; then
    printf 'Built image does not match the requested platform and commit\n' >&2
    exit 1
fi
image_id=$(podman image inspect --format '{{.Id}}' "$image")
python3 - "$receipt" "$revision" "$image" "$image_id" "$python_image" <<'PYTHON'
import json
import os
from pathlib import Path
import sys
import tempfile

path, revision, image, image_id, base_image = sys.argv[1:]
target = Path(path)
with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as file:
    json.dump(
        {
            "source_sha": revision,
            "platform": "linux/amd64",
            "image": image,
            "image_id": image_id,
            "base_image": base_image,
            "status": "built",
        },
        file,
    )
    file.write("\n")
os.replace(file.name, target)
PYTHON
