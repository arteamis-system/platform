#!/usr/bin/env python3
"""Provision short-lived Docker workers for the approved Woodpecker CI queue."""
import argparse
import base64
import datetime
import fcntl
import hashlib
import json
import pathlib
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


def approved_task(config, task):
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
    return (
        repo is not None
        and labels.get("woodpecker-ci.org/repo-full-name") == repo["name"]
        and labels.get(REPO_LABEL) == str(task["repo_id"])
        and labels.get("qualification") == "linux-pilot"
        and labels.get("platform") == platform
        and event in {"pull_request", "push", "manual"}
        and task_class in repo["classes"]
        and task_class in CAPACITY
        and event in repo.get("class_events", {}).get(task_class, ("pull_request", "push", "manual"))
    )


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
        vm_tags = tags(vm)
        filters = {REPO_LABEL: vm_tags["RepoId"], EVENT_LABEL: vm_tags["Event"]}
        if vm_tags["RunnerTask"] in GOL_RELEASES:
            filters[BRANCH_LABEL] = "main"
        agent = request(config, token, "agents", "POST", {"name": agent_name, "filters": filters})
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
        if age >= datetime.timedelta(minutes=100) or (superseded and age >= datetime.timedelta(minutes=3)):
            aws("ec2", "terminate-instances", "--instance-ids", identity)
            print(f"Requested retirement for {identity}", flush=True)
        elif state_name == "running" and not queue.get("paused"):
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
        if available and task["id"] not in consumed and approved_task(config, task):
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
