"""Independently verify the public revision and the running Compose image."""

import json
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


PRODUCT_SERVICES = {
    "pkb-gateway", "pkb-worker", "pkb-model-runner",
    "pkb-provision-index", "pkb-gadalnya-index-hook",
}
INFRASTRUCTURE = {"pkb-postgres", "pkb-keycloak", "pkb-openviking"}


def podman(*args):
    return subprocess.check_output(["podman", *args], text=True, timeout=15).strip()


def verify_product_image(container, image, expected_id):
    # Podman can retain both the local and registry manifest digest for
    # one image, especially when it is pushed and pulled by the same engine.
    running_id, image_name = podman(
        "inspect", "--format", "{{.Image}} {{.ImageName}}", container,
    ).split()
    if running_id != expected_id or image_name != image:
        raise ValueError("running container does not use the accepted registry image")


def main(url, app, revision, image, deployment):
    url = url.rstrip("/")
    with urlopen(Request(url + "/readyz", headers={"Cache-Control": "no-cache"}), timeout=15) as res:
        status = json.load(res)
    if status.get("status") != "ready" or status.get("release") != revision:
        raise ValueError("public readiness did not report the expected revision")

    request = Request(
        url + "/mcp",
        data=json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "ai-wisdom-release-probe", "version": "1"},
            },
        }).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    try:
        with urlopen(request, timeout=15):
            raise ValueError("unauthenticated MCP request succeeded")
    except HTTPError as exc:
        if exc.code != 401:
            raise

    found = {}
    for line in podman(
        "ps", "--filter", "label=com.docker.compose.project=" + app,
        "--format", '{{.ID}} {{.Label "com.docker.compose.service"}}',
    ).splitlines():
        container_id, service = line.split()
        if service in found:
            raise ValueError("multiple running containers for one service")
        found[service] = container_id
    if set(found) != PRODUCT_SERVICES | INFRASTRUCTURE:
        raise ValueError("production service set does not match the approved topology")
    expected_id = podman("image", "inspect", "--format", "{{.Id}}", image)
    for service in sorted(PRODUCT_SERVICES):
        verify_product_image(found[service], image, expected_id)
    print(json.dumps({"deployment": deployment, "sha": revision, "image": image,
                      "public_ready": True, "mcp_anonymous": 401}))


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Verification failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
