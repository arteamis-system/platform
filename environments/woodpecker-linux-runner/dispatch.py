#!/usr/bin/env python3
"""Provision short-lived Docker workers for the approved Woodpecker CI queue."""
import backend_cd
import argparse
import base64
import datetime
import fcntl
import hashlib
import json
import pathlib
import re
import subprocess
import urllib.error
import urllib.request


DIRECTORY = pathlib.Path(__file__).resolve().parent
CAPACITY = json.loads((DIRECTORY / "capacity.json").read_text())
REGION = "ap-southeast-1"
ACCOUNT = "779035457064"
COMPONENT = "woodpecker-queue"
REPO_LABEL = "woodpecker-ci.org/repo-id"
EVENT_LABEL = "woodpecker-ci.org/event"
BRANCH_LABEL = "woodpecker-ci.org/commit-branch"
DEFAULT_EVENTS = ("pull_request", "push", "manual")
METADATA = "pull_request_metadata"
BACKEND = (3, "arteamis-system/backend")
WEB = (4, "arteamis-system/web")
# Bind each step to its direct dependencies and check transitive gates again.
RELEASES = {
    "backend-image": (BACKEND, "image", ("checks",), ()),
    "backend-release": (BACKEND, "release", ("image",), ("checks",)),
    "web-release": (WEB, "release", ("pr", "security"), ()),
}
GOL_RELEASES = {
    "gol-website-release": ("Gol-Network/website", "GOLWoodpeckerWebsiteRelease", "linux/amd64"),
    "gol-app-release": ("Gol-Network/app", "GOLWoodpeckerAppRelease", "linux/arm64"),
    "gol-platform-release": ("Gol-Network/platform", "GOLWoodpeckerPlatformRelease", "linux/arm64"),
}


def request(config, token, route, method="GET", payload=None):
    query = urllib.request.Request(
        f"{config['server']}/api/{route}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(query, timeout=15) as reply:
        body = reply.read()
        return json.loads(body) if body.strip() else None


def aws(service, command, *options):
    result = subprocess.check_output(
        ["aws", "--region", REGION, "--output", "json", service, command, *options],
        timeout=75,
    )
    return json.loads(result) if result.strip() else None


def instances(config):
    dispatchers = [config["dispatcher"], *config.get("previous_dispatchers", [])]
    result = aws(
        "ec2", "describe-instances", "--filters",
        f"Name=tag:Component,Values={COMPONENT}",
        f"Name=tag:Dispatcher,Values={','.join(dispatchers)}",
        f"Name=vpc-id,Values={config['vpc']}",
    )
    return [vm for reservation in result["Reservations"] for vm in reservation["Instances"]]


def tags(vm):
    return {tag["Key"]: tag["Value"] for tag in vm.get("Tags", ())}


def approved_release(config, token, task, identity):
    labels = task["labels"]
    repo, name, dependencies, previous = RELEASES[labels["runner_task"]]
    event = labels[EVENT_LABEL]
    number = task.get("pipeline_number")
    if (
        identity != repo or task.get("name") != name
        or event not in (("push", "manual") if repo == WEB else ("push",))
        or labels.get(BRANCH_LABEL) != "main"
        or not isinstance(number, int) or number <= 0
        or labels.get("pipeline_number") != str(number)
        or task.get("run_on") != ["success"]
        or not task.get("dep_status")
        or set(task["dep_status"].values()) != {"success"}
        or not token
    ):
        return False
    pipeline = request(config, token, f"repos/{repo[0]}/pipelines/{number}")
    if (
        pipeline.get("number") != number or pipeline.get("id") != task.get("pipeline_id")
        or not pipeline.get("id") or pipeline.get("status") != "running"
        or pipeline.get("event") != event or pipeline.get("from_fork")
        or pipeline.get("branch") != "main" or pipeline.get("ref") != "refs/heads/main"
        or not re.fullmatch("[0-9a-f]{40}", pipeline.get("commit") or "")
    ):
        return False
    rows = pipeline.get("workflows") or []
    workflows = {row["name"]: row for row in rows}
    current = workflows.get(name, {})
    gates = dependencies + previous
    if (
        len(workflows) != len(rows) or current.get("state") != "pending"
        or str(current.get("id")) != task["id"]
        or any(workflows.get(gate, {}).get("state") != "success" for gate in gates)
    ):
        return False
    expected = {str(workflows[gate]["id"]): "success" for gate in dependencies}
    return task["dep_status"] == expected and set(task.get("dependencies") or ()) == expected.keys()


def approved_task(config, task, token=None):
    labels = task.get("labels", {})
    repo = config["repos"].get(str(task["repo_id"]))
    task_class = labels.get("runner_task")
    event = labels.get(EVENT_LABEL)
    release = GOL_RELEASES.get(task_class)
    platform = release[2] if release else "linux/amd64"
    if release and (
        (platform == "linux/arm64" and not config.get("release_arm64_ami"))
        or repo is None
        or repo["name"] != release[0]
        or event != "push"
        or labels.get(BRANCH_LABEL) != "main"
        or task.get("name") != "release-production"
    ):
        return False
    if not (
        repo is not None
        and labels.get("woodpecker-ci.org/repo-full-name") == repo["name"]
        and labels.get(REPO_LABEL) == str(task["repo_id"])
        and labels.get("qualification") == "linux-pilot"
        and labels.get("platform") == platform
        and task_class in repo["classes"] and task_class in CAPACITY
    ):
        return False
    events = repo.get("class_events", {}).get(task_class, list(DEFAULT_EVENTS))
    if not isinstance(events, list) or event not in events:
        return False
    identity = (task["repo_id"], repo["name"])
    if event == METADATA:
        return (
            labels.get(BRANCH_LABEL) in {"main", "dev", "next"}
            and (
                (identity == WEB and task_class == "web-test" and task.get("name") in {"pr", "security"})
                or (identity == BACKEND and task_class == "backend-qualification" and task.get("name") == "checks")
            )
        )
    if event not in DEFAULT_EVENTS:
        return False
    if task_class in RELEASES:
        return task_class in repo.get("class_events", {}) and approved_release(config, token, task, identity)
    return True


def agent_filters(metadata):
    # Woodpecker v3.21 drops internal labels after processing mandatory (!) matches.
    filters = {"!" + REPO_LABEL: metadata["RepoId"], "!" + EVENT_LABEL: metadata["Event"],
               "!runner_task": metadata["RunnerTask"], "!qualification": "linux-pilot"}
    if metadata["RunnerTask"] in RELEASES:
        filters["!" + BRANCH_LABEL] = "main"
        filters["!pipeline_number"] = metadata["PipelineNumber"]
    if metadata["RunnerTask"] in GOL_RELEASES:
        filters["!" + BRANCH_LABEL] = "main"
    if metadata["Event"] == METADATA:
        filters["!" + BRANCH_LABEL] = metadata["TargetBranch"]
    return filters


def finish_blocked_desktop_release(config, token, task):
    if task.get("name") != "release-windows":
        return
    labels = task.get("labels") or {}
    dependency_status = task.get("dep_status") or {}
    repo_id = task["repo_id"]
    desktop = "arteamis-system/desktop"
    if (
        config["repos"].get(str(repo_id), {}).get("name") != desktop
        or labels.get("woodpecker-ci.org/repo-full-name") != desktop
        or task.get("run_on") != ["success"]
        or list(dependency_status.values()) != ["failure"]
    ):
        return

    route = f"repos/{repo_id}/pipelines/{task['pipeline_number']}"
    pipeline = request(config, token, route)
    workflows = {workflow["name"]: workflow for workflow in pipeline["workflows"]}
    preflight = workflows.get("release-preflight", {})
    dependents = {"release-macos", "release-windows", "release-production"}
    if (
        pipeline["status"] != "running"
        or pipeline["event"] != "manual"
        or pipeline["branch"] != "main"
        or pipeline.get("selected_workflow") != "release-production"
        or workflows.keys() != dependents | {"release-preflight"}
        or preflight.get("state") != "failure"
        or dependency_status.get(str(preflight["id"])) != "failure"
        or any(workflows[name].get("started") for name in dependents)
    ):
        return

    request(config, token, f"{route}/cancel", "POST")
    print(f"Desktop pipeline {pipeline['number']} stopped after release preflight failed", flush=True)


def launch(config, task):
    task_class = task["labels"]["runner_task"]
    capacity = CAPACITY[task_class]
    release = GOL_RELEASES.get(task_class)
    architecture = release[2] if release else "linux/amd64"
    userdata = (DIRECTORY / "bootstrap.sh").read_text().replace("$" + "{runner_task}", task_class)
    launch_id = hashlib.sha256(f"{config['dispatcher']}/{task['id']}".encode()).hexdigest()
    metadata = {
        "Name": f"arteamis-woodpecker-{task_class}",
        "Project": "arteamis-ci",
        "Component": COMPONENT,
        "Dispatcher": config["dispatcher"],
        "QueueTask": task["id"],
        "RunnerTask": task_class,
        "RepoId": str(task["repo_id"]),
        "Event": task["labels"][EVENT_LABEL],
    }
    if task_class in RELEASES:
        metadata["PipelineNumber"] = str(task["pipeline_number"])
    if metadata["Event"] == METADATA:
        metadata["TargetBranch"] = task["labels"][BRANCH_LABEL]
    spec = {
        "ImageId": config["release_arm64_ami"] if architecture == "linux/arm64" else config["ami"],
        "InstanceType": capacity["instance_type"],
        "MinCount": 1,
        "MaxCount": 1,
        "NetworkInterfaces": [{
            "DeviceIndex": 0, "SubnetId": config["subnet"],
            "Groups": [config["security_group"]],
            "AssociatePublicIpAddress": config.get("public_ip", True),
            "DeleteOnTermination": True,
        }],
        "KeyName": config["key_name"],
        "InstanceInitiatedShutdownBehavior": "terminate",
        "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 2 if release else 1},
        "BlockDeviceMappings": [{
            "DeviceName": config["root_device"],
            "Ebs": {"VolumeSize": capacity["disk_gib"], "VolumeType": "gp3",
                    "Encrypted": True, "DeleteOnTermination": True},
        }],
        "TagSpecifications": [{
            "ResourceType": "instance",
            "Tags": [{"Key": key, "Value": value} for key, value in metadata.items()],
        }],
        "UserData": base64.b64encode(userdata.encode()).decode(),
        "ClientToken": launch_id,
    }
    if release:
        spec["IamInstanceProfile"] = {"Name": release[1]}
    if capacity["instance_type"].startswith("t3."):
        spec["CreditSpecification"] = {"CpuCredits": "standard"}
    vm = aws("ec2", "run-instances", "--cli-input-json", json.dumps(spec))["Instances"][0]
    print(f"Task {task['id']} ({task_class}) provisioned {vm['InstanceId']}", flush=True)


def worker_ssh(config, state, vm):
    """Pin the guest's SSH key against the fingerprint printed through EC2."""
    host_field = "PrivateIpAddress" if config.get("ssh_private_ip") else "PublicIpAddress"
    ip = vm.get(host_field)
    if not ip:
        return None
    known_hosts = state / (vm["InstanceId"] + ".known_hosts")
    if not known_hosts.exists():
        scan = subprocess.run(["ssh-keyscan", "-T", "4", "-t", "ed25519", ip],
                              capture_output=True, timeout=12, check=False)
        if not scan.stdout:
            return None
        fingerprint = subprocess.check_output(
            ["ssh-keygen", "-E", "sha256", "-lf", "-"], input=scan.stdout, timeout=10
        ).decode().split()[1]
        console = aws("ec2", "get-console-output", "--latest", "--instance-id", vm["InstanceId"])
        output = console.get("Output") or ""
        try:
            decoded = base64.b64decode(output, validate=True).decode()
        except (ValueError, UnicodeError):
            decoded = ""
        if fingerprint not in output and fingerprint not in decoded:
            return None
        known_hosts.write_bytes(scan.stdout)
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o",
            "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "IdentitiesOnly=yes", "-i", config["ssh_key"], f"ec2-user@{ip}"]


def activate(config, token, state, vm, agents):
    identity = vm["InstanceId"]
    if tags(vm).get("AgentStarted") == "yes":
        return
    ssh = worker_ssh(config, state, vm)
    if ssh is None:
        return
    probe = subprocess.run(ssh + ["sudo -n test -d /opt/woodpecker-agent && "
                                  "sudo -n systemctl is-active --quiet docker && "
                                  "sudo -n systemctl is-active --quiet woodpecker-expire.timer"],
                           timeout=12, check=False)
    if probe.returncode:
        return
    agent_name = f"{COMPONENT}-{identity}"
    existing = next((agent for agent in agents if agent["name"] == agent_name), None)
    ready = subprocess.run(ssh + ["sudo -n systemctl is-active --quiet woodpecker-pilot-job"],
                           timeout=12, check=False).returncode == 0
    if not ready:
        if existing is not None:
            request(config, token, f"agents/{existing['id']}", "DELETE")
        agent = request(config, token, "agents", "POST", {
            "name": agent_name,
            "filters": agent_filters(tags(vm)),
        })
        credential = agent["token"]
        if len(base64.b32decode(credential)) != 32:
            raise ValueError("Unexpected agent token format")
        subprocess.run(
            ssh + ["sudo -n install -m 0700 /dev/stdin /opt/woodpecker-agent/run-agent.sh"],
            input=(DIRECTORY / "run-agent.sh").read_bytes(), timeout=20, check=True,
        )
        config_data = (f"WOODPECKER_AGENT_SECRET={credential}\n"
                       f"WOODPECKER_SERVER={config['agent_endpoint']}\n"
                       f"WOODPECKER_HOSTNAME={agent_name}\n")
        metadata = tags(vm)
        if metadata.get("RunnerTask") in backend_cd.ROLES:
            try:
                config_data += backend_cd.provision(
                    lambda route: request(config, token, route), metadata, ssh, agent["id"])
            except (backend_cd.Denied, OSError, ValueError, LookupError, TypeError,
                    subprocess.SubprocessError):
                print(f"Backend admission denied for {identity}", flush=True)
                request(config, token, f"agents/{agent['id']}", "DELETE")
                return
        subprocess.run(
            ssh + ["sudo -n install -m 0600 /dev/stdin /opt/woodpecker-agent/agent.env"],
            input=config_data.encode(), timeout=20, check=True,
        )
        subprocess.run(ssh + ["sudo -n systemd-run --unit=woodpecker-pilot-job "
                              "/opt/woodpecker-agent/run-agent.sh"], timeout=20, check=True)
    aws("ec2", "create-tags", "--resources", identity, "--tags", "Key=AgentStarted,Value=yes")
    print(f"Agent activated on {identity}", flush=True)


def record_storage(state, vm):
    identity = vm["InstanceId"]
    receipt = state / (identity + ".json")
    if not receipt.exists():
        disk = next((item["Ebs"] for item in vm.get("BlockDeviceMappings", ())
                     if item["DeviceName"] == vm.get("RootDeviceName") and item.get("Ebs")), None)
        if disk and disk.get("VolumeId") and disk.get("DeleteOnTermination"):
            information = {"instance": identity, "volume": disk["VolumeId"],
                           "queue_task": tags(vm)["QueueTask"], "cleanup_verified": False}
            temporary = receipt.with_suffix(".part")
            temporary.write_text(json.dumps(information) + "\n")
            temporary.replace(receipt)
            print(f"Worker {identity} root disk {disk['VolumeId']} configured for deletion", flush=True)


def confirm_storage_cleanup(receipt):
    if not receipt.exists():
        return
    information = json.loads(receipt.read_text())
    if information["cleanup_verified"]:
        return
    volume = information["volume"]
    result = aws("ec2", "describe-volumes", "--filters", f"Name=volume-id,Values={volume}")
    if not result["Volumes"]:
        information["cleanup_verified"] = True
        temporary = receipt.with_suffix(".part")
        temporary.write_text(json.dumps(information) + "\n")
        temporary.replace(receipt)
        print(f"Worker {information['instance']} terminated and root disk {volume} deleted", flush=True)


def reconcile(config, token, state):
    queue = request(config, token, "queue/info")
    managed = instances(config)
    agents = request(config, token, "agents") or []
    now = datetime.datetime.now(datetime.timezone.utc)
    pending = {job["id"]: job for job in queue.get("pending") or ()}
    queued_ids = {job["id"] for group in ("pending", "waiting_on_deps", "running")
                  for job in queue.get(group) or ()}
    working_agents = {job["agent_id"] for job in queue.get("running") or ()}
    live = []
    consumed = set()
    for vm in managed:
        state_name = vm["State"]["Name"]
        identity = vm["InstanceId"]
        consumed.add(tags(vm).get("QueueTask"))
        if state_name in {"stopped", "stopping", "terminated", "shutting-down"}:
            if tags(vm)["Dispatcher"] == config["dispatcher"] and state_name == "stopped":
                aws("ec2", "terminate-instances", "--instance-ids", identity)
            continue
        live.append(vm)
        if tags(vm)["Dispatcher"] != config["dispatcher"]:
            continue
        record_storage(state, vm)
        age = now - datetime.datetime.fromisoformat(vm["LaunchTime"].replace("Z", "+00:00"))
        assigned = any(agent["name"] == f"{COMPONENT}-{identity}" and agent["id"] in working_agents
                       for agent in agents)
        superseded = tags(vm)["QueueTask"] not in queued_ids and not assigned
        # The image guest stays up briefly after its one workflow, so collect before retirement.
        if (state_name == "running" and superseded and tags(vm).get("RunnerTask") == "backend-image"
                and tags(vm).get("AgentStarted") == "yes" and age < datetime.timedelta(minutes=90)):
            try:
                agent, = [a for a in agents if a["name"] == f"{COMPONENT}-{identity}"]
                ssh = worker_ssh(config, state, vm)
                if not ssh:
                    continue
                backend_cd.collect(lambda route: request(config, token, route),
                                   tags(vm), ssh, agent["id"])
            except (backend_cd.Denied, OSError, ValueError, LookupError, TypeError,
                    subprocess.SubprocessError):
                print(f"Backend receipt unavailable for {identity}", flush=True)
                continue
            aws("ec2", "terminate-instances", "--instance-ids", identity)
            continue
        if age >= datetime.timedelta(minutes=100) or (superseded and age >= datetime.timedelta(minutes=3)):
            aws("ec2", "terminate-instances", "--instance-ids", identity)
            print(f"Requested retirement for {identity}", flush=True)
        elif state_name == "running" and not queue.get("paused"):
            metadata = tags(vm)
            if metadata.get("RunnerTask") in RELEASES and metadata.get("AgentStarted") != "yes":
                # A pipeline can be canceled or superseded while the guest boots.
                task = pending.get(metadata["QueueTask"])
                if not metadata.get("PipelineNumber") or not task or not approved_task(config, task, token):
                    continue
                if not all(
                    task["labels"].get(key[1:]) == value for key, value in agent_filters(metadata).items()
                ):
                    continue
            if metadata.get("RunnerTask") == "backend-release":
                if not backend_cd.available(metadata["PipelineNumber"]):
                    continue
            activate(config, token, state, vm, agents)
    terminating_ids = {vm["InstanceId"] for vm in managed if vm["State"]["Name"] != "terminated"}
    for receipt in state.glob("i-*.json"):
        identity = receipt.stem
        if identity in terminating_ids:
            continue
        agent_name = f"{COMPONENT}-{identity}"
        worker_agents = [agent for agent in agents if agent["name"] == agent_name]
        if not worker_agents and json.loads(receipt.read_text())["cleanup_verified"]:
            continue
        result = aws("ec2", "describe-instances", "--filters", f"Name=instance-id,Values={identity}")
        if any(vm["State"]["Name"] != "terminated"
               for reservation in result["Reservations"] for vm in reservation["Instances"]):
            continue
        confirm_storage_cleanup(receipt)
        for agent in worker_agents:
            request(config, token, f"agents/{agent['id']}", "DELETE")

    if queue.get("paused"):
        return
    available = max(0, config["max_workers"] - len(live))
    for task in queue.get("pending") or ():
        finish_blocked_desktop_release(config, token, task)
        if task.get("labels", {}).get("runner_task") == "backend-release":
            if not backend_cd.available(str(task.get("pipeline_number"))):
                continue
        if available and task["id"] not in consumed and approved_task(config, task, token):
            launch(config, task)
            consumed.add(task["id"])
            available -= 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=pathlib.Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    token_path = pathlib.Path(config["token_file"])
    if token_path.stat().st_mode & 0o077:
        raise SystemExit("Keep the Woodpecker API token readable only by the dispatcher")
    if not config["server"].startswith("https://") or not 1 <= config["max_workers"] <= 8:
        raise SystemExit("Require HTTPS and a bounded worker pool")
    if aws("sts", "get-caller-identity")["Account"] != ACCOUNT:
        raise SystemExit("AWS caller is outside the approved account")
    state = pathlib.Path(config["state_dir"])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "dispatch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reconcile(config, token_path.read_text().strip(), state)


if __name__ == "__main__":
    main()
