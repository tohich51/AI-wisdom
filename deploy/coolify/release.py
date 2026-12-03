"""Release accepted main revisions using the configured Xorek build and Coolify app."""

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen


REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
UUID = re.compile(r"[a-z0-9-]{8,64}")
SOURCE = "https://github.com/tohich51/AI-wisdom.git"
BUILD_INPUTS = (
    "src", "migrations", "containers/Containerfile", "containers/.containerignore",
    "requirements-runtime.lock", "pyproject.toml", "README.md", "LICENSE",
    "deploy/coolify/build-image.sh",
)
CUTOVER_INPUTS = ("migrations", "deploy", "containers/openviking-vectors-only.Containerfile",
                  "containers/openviking-vectors-only.patch.json")


def command(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def write_state(path, state):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(state, f, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def remote_head():
    output = command("git", "ls-remote", "--exit-code", SOURCE, "refs/heads/main")
    revision, ref = output.split()
    if ref != "refs/heads/main" or not REVISION.fullmatch(revision):
        raise ValueError("unexpected main revision")
    return revision


def changed(repo, old, new, paths):
    return bool(command("git", "diff", "--name-only", old, new, "--", *paths, cwd=repo))


class Coolify:
    def __init__(self, cfg, token):
        self.url = cfg["coolify_api"].rstrip("/")
        parsed = urlparse(self.url)
        if parsed.scheme != "https" or parsed.username or not parsed.hostname:
            raise ValueError("Coolify API must be a credential-free HTTPS URL")
        self.token = token
        self.uuid = cfg["application_uuid"]
        if not UUID.fullmatch(self.uuid):
            raise ValueError("invalid Coolify application UUID")

    def request(self, method, resource, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = Request(
            self.url + resource, method=method, data=data,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=30) as response:
            return json.load(response)

    def prepare(self, artifact):
        resource = "/applications/" + self.uuid
        self.request("PATCH", resource, {
            "git_commit_sha": artifact["sha"],
            "is_auto_deploy_enabled": False,
        })
        self.request("PATCH", resource + "/envs", {"key": "AIW_IMAGE", "value": artifact["image"]})
        self.request("PATCH", resource + "/envs", {"key": "AIW_RELEASE_SHA", "value": artifact["sha"]})
        app = self.request("GET", resource)
        if app.get("git_commit_sha") != artifact["sha"]:
            raise RuntimeError("Coolify did not persist the exact revision")
        auto_deploy = app.get(
            "is_auto_deploy_enabled", (app.get("settings") or {}).get("is_auto_deploy_enabled")
        )
        if auto_deploy is True:
            raise RuntimeError("the application still has a competing Git trigger")

    def enqueue(self):
        response = self.request("POST", "/deploy", {"uuid": self.uuid})
        matches = [d["deployment_uuid"] for d in response["deployments"]
                   if d["resource_uuid"] == self.uuid]
        if len(matches) != 1 or not UUID.fullmatch(matches[0]):
            raise RuntimeError("Coolify did not return one known deployment")
        return matches[0]

    def wait(self, deployment_id):
        for _ in range(120):
            status = self.request("GET", "/deployments/" + deployment_id)["status"]
            if status in ("finished", "failed", "cancelled", "canceled"):
                return status == "finished"
            time.sleep(5)
        raise TimeoutError("deployment is still unresolved")


def enqueue(api, state_path, state, stage, artifact):
    api.prepare(artifact)
    # If enqueue times out, retain requesting and reconcile manually by application
    # queue. A request without an ID is never automatically submitted twice.
    state["pending"] = {"stage": stage, "phase": "requesting", "artifact": artifact}
    write_state(state_path, state)
    deployment = api.enqueue()
    state["pending"].update(phase="queued", deployment=deployment)
    write_state(state_path, state)


def check_health(cfg, artifact, deployment):
    verifier = Path(__file__).with_name("verify-release.py")
    try:
        return subprocess.run(
            [sys.executable, str(verifier), cfg["public_url"], cfg["application_uuid"],
             artifact["sha"], artifact["image"], deployment],
            check=False, timeout=180,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def reconcile(api, cfg, path, state):
    pending = state["pending"]
    if pending["phase"] != "queued":
        raise RuntimeError("unknown enqueue result: reconcile the Coolify queue before retrying")
    artifact = pending["artifact"]
    deployed = api.wait(pending["deployment"])
    healthy = deployed and check_health(cfg, artifact, pending["deployment"])
    if pending["stage"] == "rollback":
        if not healthy:
            raise RuntimeError("rollback failed verification; production operator required")
        state["rollback"] = pending
    elif healthy:
        state["accepted"] = {**artifact, "deployment": pending["deployment"]}
    else:
        state["rejected_sha"] = artifact["sha"]
        enqueue(api, path, state, "rollback", state["accepted"])
        reconcile(api, cfg, path, state)
        return
    del state["pending"]
    write_state(path, state)


def build_and_push(repo, path, cfg, revision):
    receipt = path.parent / ("build-" + revision + ".json")
    script = Path(__file__).with_name("build-image.sh")
    subprocess.run(["bash", str(script), revision, str(receipt)], cwd=repo, check=True)
    build = json.loads(receipt.read_text())
    if build["source_sha"] != revision or build["platform"] != "linux/amd64":
        raise RuntimeError("build receipt does not match the candidate")
    registry = cfg["registry_repository"]
    if not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?/(?:[a-z0-9._-]+/)*ai-wisdom", registry):
        raise ValueError("expected a dedicated AI Wisdom registry repository")
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        digest_path = Path(temp) / "digest"
        subprocess.run(
            ["podman", "push", "--digestfile", str(digest_path), build["image"],
             "docker://" + registry + ":" + revision],
            check=True,
        )
        digest = digest_path.read_text().strip()
    if not DIGEST.fullmatch(digest):
        raise RuntimeError("registry did not return a manifest digest")
    return {"sha": revision, "image": registry + "@" + digest, "image_source_sha": revision}


def run(cfg):
    public_url = urlparse(cfg["public_url"])
    if public_url.scheme != "https" or not public_url.hostname or public_url.username:
        raise ValueError("the public service URL must use HTTPS")
    path = Path(cfg["state"])
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(path.read_text())
        accepted = state["accepted"]
        if not REVISION.fullmatch(accepted["sha"]) or not DIGEST.fullmatch(
            accepted["image"].rsplit("@", 1)[-1]
        ) or not UUID.fullmatch(accepted["deployment"]):
            raise ValueError("seed this runner only with an independently accepted cutover")
        token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "coolify-token").read_text().strip()
        api = Coolify(cfg, token)
        if "pending" in state:
            reconcile(api, cfg, path, state)
            return
        revision = remote_head()
        if revision in (accepted["sha"], state.get("rejected_sha")):
            return
        repo = Path(cfg["source"])
        command("git", "fetch", "--no-tags", SOURCE, "refs/heads/main", cwd=repo)
        if command("git", "rev-parse", "FETCH_HEAD", cwd=repo) != revision:
            return
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", accepted["sha"], revision],
            cwd=repo, check=True,
        )
        if changed(repo, accepted["sha"], revision, CUTOVER_INPUTS):
            raise RuntimeError("deployment, database or index infrastructure changed: use cutover")
        artifact = (
            build_and_push(repo, path, cfg, revision)
            if changed(repo, accepted["sha"], revision, BUILD_INPUTS)
            else {**accepted, "sha": revision}
        )
        if remote_head() != revision:
            return
        enqueue(api, path, state, "release", artifact)
        reconcile(api, cfg, path, state)


if __name__ == "__main__":
    try:
        run(json.loads(Path(sys.argv[1]).read_text()))
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError) as exc:
        # Provider bodies and config may contain credentials; keep the error bounded.
        if isinstance(exc, RuntimeError) and not isinstance(exc, subprocess.SubprocessError):
            print(str(exc), file=sys.stderr)
        else:
            print(f"Release failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
