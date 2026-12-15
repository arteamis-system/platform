"""Trusted controller hooks for the two dedicated Backend workers.

The caller holds the dispatcher's exclusive reconciliation lock. Never pass a
worker-provided command, path, credential or archive to the controller.
"""
import base64
import hashlib
import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

CONFIG = Path("/etc/backend-cd")
STATE = Path("/var/lib/backend-cd")
SIGN = "/opt/backend-cd/sign.sh"
PATH = "/opt/backend-cd/bin:/usr/local/bin:/usr/bin:/bin"
ROLES = {"backend-image": "image", "backend-release": "release"}
MOUNT = "/run/backend-cd/credentials.json"
SOCKET = "/run/buildkit/buildkitd.sock"
OUTPUT = "/run/backend-cd/output"


class Denied(Exception):
    """No untrusted data in the error message or dispatcher journal."""


def require(condition):
    if not condition:
        raise Denied()


def current_main(sha, gh_token):
    result = subprocess.check_output(
        ["gh", "api", "repos/arteamis-system/backend/git/ref/heads/main", "--jq", ".object.sha"],
        env={"PATH": PATH, "GH_TOKEN": gh_token, "HOME": "/var/empty"},
        timeout=15, stderr=subprocess.DEVNULL,
    )
    require(result.strip() == sha.encode())


def check_config(files):
    expected = {"checks", "image", "release"}
    require(len(files) == 3 and {item["name"] for item in files} == expected)
    for item in files:
        reviewed = CONFIG / "workflows" / (item["name"] + ".yaml")
        require(base64.b64decode(item["data"], validate=True) == reviewed.read_bytes())


def pipeline(api, run):
    require(re.fullmatch("[1-9][0-9]*", run))
    route = f"repos/3/pipelines/{run}"
    pl = api(route)
    require(pl["number"] == int(run) and pl["status"] == "running"
            and pl["event"] == "push" and pl["ref"] == "refs/heads/main"
            and pl["branch"] == "main" and not pl.get("from_fork")
            and re.fullmatch("[a-f0-9]{40}", pl["commit"]))
    rows = {row["name"]: row for row in pl["workflows"]}
    require(len(pl["workflows"]) == 3 and rows.keys() == {"checks", "image", "release"}
            and rows["checks"]["state"] == "success")
    check_config(api(route + "/config"))
    return pl, rows


def private_json(source):
    require(source.is_file() and not source.is_symlink() and not source.stat().st_mode & 0o077)
    return json.loads(source.read_bytes())


def registry_token(package, actions):
    require((package == "backend" and actions in ("pull", "pull,push"))
            or (package in ("backend-cd-image", "backend-cd-release") and actions == "pull"))
    auth = private_json(CONFIG / "docker" / "config.json")["auths"]["ghcr.io"]["auth"]
    require(b":" in base64.b64decode(auth, validate=True))
    connection = http.client.HTTPSConnection("ghcr.io", timeout=15)
    try:
        scope = f"repository:arteamis-system/{package}:{actions}"
        connection.request("GET", "/token?service=ghcr.io&scope=" + scope,
                           headers={"Authorization": "Basic " + auth})
        result = connection.getresponse()
        require(result.status == 200)
        token = json.loads(result.read(8192))["token"]
        require(re.fullmatch(r"[A-Za-z0-9_.~+/-]{16,4096}={0,2}", token))
        return token
    except http.client.HTTPException:
        raise Denied() from None
    finally:
        connection.close()


def credentials(role):
    if role == "image":
        return {}
    data = private_json(CONFIG / "release.json")
    require(data.keys() == {"VM_HOST", "VM_KEY", "VM_KNOWN_HOSTS", "CUTOVER"})
    require(data["CUTOVER"] == "woodpecker-production-v1")
    require(all(isinstance(v, str) and v.strip() for v in data.values()))
    return data


def github_token():
    raw = subprocess.check_output(
        ["/opt/backend-cd/github-token"], env={"PATH": PATH}, timeout=20,
        stderr=subprocess.DEVNULL,
    ).decode("ascii").rstrip("\n")
    require(re.fullmatch(r"[A-Za-z0-9_.-]{8,4096}", raw))
    return raw


def prepare(ssh, role):
    workflow = (CONFIG / "workflows" / (role + ".yaml")).read_text()
    references = re.findall(
        rf"^    image: (ghcr\.io/arteamis-system/backend-cd-{role}@sha256:[a-f0-9]{{64}})$",
        workflow, re.MULTILINE,
    )
    require(len(references) == 1)
    if role == "image":
        builder = (CONFIG / "buildkit-image").read_text().strip()
        require(re.fullmatch("moby/buildkit@sha256:[a-f0-9]{64}", builder))
        references.append(builder)
    token = registry_token("backend-cd-" + role, "pull")
    config = {"auths": {"ghcr.io": {"registrytoken": token}}}
    script = "/opt/woodpecker-agent/prepare-backend.sh"
    subprocess.run(ssh + ["sudo -n install -m 0700 /dev/stdin " + script],
                   input=Path(__file__).with_name("prepare-backend.sh").read_bytes(),
                   check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(ssh + ["sudo -n " + script + " " + " ".join(references)],
                   input=json.dumps(config).encode(), check=True, timeout=120,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def binding(pl, image, agent_id):
    require(isinstance(agent_id, int) and agent_id > 0)
    return {"pipeline_id": pl["id"], "commit": pl["commit"], "workflow": image["id"],
            "agent": agent_id}


def worker_file(ssh, name, limit):
    # Only fixed filenames, no extraction and no file metadata from the worker.
    require(name in ("receipt", "sbom.json"))
    path = OUTPUT + "/" + name
    command = (f"sudo -n test -f {path} && sudo -n test ! -L {path} && "
               f"sudo -n head -c {limit+1} {path}")
    data = subprocess.check_output(ssh + [command], timeout=40, stderr=subprocess.DEVNULL)
    require(0 < len(data) <= limit)
    return data


def collect(api, metadata, ssh, agent_id):
    """Called after image success, before terminating its pinned EC2 instance."""
    run = metadata["PipelineNumber"]
    pl, rows = pipeline(api, run)
    image = rows["image"]
    require(metadata["RunnerTask"] == "backend-image" and metadata["RepoId"] == "3"
            and metadata["Event"] == "push" and str(image["id"]) == metadata["QueueTask"]
            and image["state"] == "success" and image["agent_id"] == agent_id)
    expected = binding(pl, image, agent_id)
    require(json.loads((STATE / f"job-{run}.json").read_bytes()) == expected)
    target = STATE / "receipts" / run
    if target.exists():
        require(json.loads((target / "binding").read_bytes()) == expected)
        return
    receipt = worker_file(ssh, "receipt", 256)
    sbom = worker_file(ssh, "sbom.json", 64 * 1024 * 1024)
    digest = receipt.split()[2].decode("ascii")
    require(re.fullmatch("sha256:[a-f0-9]{64}", digest))
    require(receipt == f"{run} {pl['commit']} {digest} {hashlib.sha256(sbom).hexdigest()}\n".encode())
    stage = Path(tempfile.mkdtemp(dir=target.parent))
    try:
        for name, data in (("receipt", receipt), ("sbom.json", sbom),
                           ("binding", json.dumps(expected).encode())):
            (stage / name).write_bytes(data)
            (stage / name).chmod(0o400)
        stage.rename(target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def provision(api, metadata, ssh, agent_id):
    """Only invoked after dispatch.approved_task and agent filter validation."""
    role = ROLES[metadata["RunnerTask"]]
    run = metadata["PipelineNumber"]
    pl, rows = pipeline(api, run)
    require(metadata["RepoId"] == "3" and metadata["Event"] == "push"
            and rows[role]["state"] == "pending" and str(rows[role]["id"]) == metadata["QueueTask"])
    data = credentials(role)
    prepare(ssh, role)
    # A large first plugin pull can outlive the pending task.
    latest, current = pipeline(api, run)
    require(latest["id"] == pl["id"] and latest["commit"] == pl["commit"]
            and current[role]["state"] == "pending" and current[role]["id"] == rows[role]["id"]
            and current["image"] == rows["image"])
    data["GH_TOKEN"] = github_token()
    current_main(pl["commit"], data["GH_TOKEN"])
    data.update(role=role, pipeline=run, sha=pl["commit"])
    volumes = [f"{MOUNT}:{MOUNT}:ro"]
    setup = "test \"$(findmnt -no FSTYPE /run)\" = tmpfs && install -d -m 0700 /run/backend-cd"
    if role == "image":
        job = STATE / f"job-{run}.json"
        record = json.dumps(binding(pl, rows["image"], agent_id))
        if job.exists():
            require(job.read_text() == record)
        setup += (f" && test -S {SOCKET}"
                  f" && install -d -o 65532 -g 65532 -m 0700 {OUTPUT}")
        volumes.extend((f"{SOCKET}:{SOCKET}", f"{OUTPUT}:{OUTPUT}"))
    else:
        image = rows["image"]
        require(image["state"] == "success")
        target = STATE / "receipts" / run
        require(json.loads((target / "binding").read_bytes()) == binding(pl, image, image["agent_id"]))
        digest = (target / "receipt").read_text().split()[2]
        require(re.fullmatch("sha256:[a-f0-9]{64}", digest))
        subprocess.run([SIGN, run, pl["commit"], digest], env={"PATH": PATH, "HOME": str(STATE)},
                       check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        current_main(pl["commit"], data["GH_TOKEN"])
        latest, workflows = pipeline(api, run)
        require(latest["id"] == pl["id"] and latest["commit"] == pl["commit"]
                and workflows["release"]["state"] == "pending"
                and workflows["release"]["id"] == rows["release"]["id"]
                and workflows["image"] == image)
        data.update(IMAGE_DIGEST=digest, BUILD_PUBLIC_KEY=(CONFIG / "cosign.pub").read_text())
    data["REGISTRY_TOKEN"] = registry_token("backend", "pull,push" if role == "image" else "pull")
    setup += f" && install -o 65532 -g 65532 -m 0400 /dev/stdin {MOUNT}"
    subprocess.run(ssh + ["sudo -n bash -ec '" + setup + "'"], input=json.dumps(data).encode(),
                   check=True, timeout=40, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if role == "image":
        job.write_text(record)
    return "WOODPECKER_BACKEND_DOCKER_VOLUMES=" + ",".join(volumes) + "\n"


def available(run):
    return bool(re.fullmatch("[1-9][0-9]*", run) and (STATE / "receipts" / run / "binding").is_file())
