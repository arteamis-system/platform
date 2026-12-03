"""Manage one ephemeral Windows worker from admission through disk cleanup."""
import base64
import hashlib
import ipaddress
import json
import pathlib
import subprocess
import tempfile
import time
import urllib.error

from launch import host_key_upload, launch_request, r2_client, workflow_labels


TOOLS = pathlib.Path(__file__).resolve().parent.parent / "woodpecker-linux-runner"
RETIRED = {"shutting-down", "terminated"}
BOOT_SECONDS = 50 * 60
MAX_SECONDS = 170 * 60
URL_SECONDS = 1200
WORKER_TAGS = {"Project": "arteamis-ci", "Component": "woodpecker-windows", "Dispatcher": "arteamis-aws",
               "RunnerTask": "desktop-windows", "RepoId": "7", "Event": "manual"}


def private_file(filename):
    path = pathlib.Path(filename)
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError(f"Windows controller file must be private: {path.name}")
    return path


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temporary = pathlib.Path(file.name)
        json.dump(data, file)
    temporary.replace(path)


def eligible(task):
    try:
        _, _, channel = workflow_labels(task)
    except ValueError:
        return False
    dependencies = task.get("dependencies") or []
    states = task.get("dep_status") or {}
    if channel == "staging":
        return not dependencies
    return len(dependencies) == 1 and states.get(str(dependencies[0])) == "success"


def production_preflight(api, task):
    pipeline = api(f"repos/7/pipelines/{task['pipeline_number']}")
    dependency = str(task["dependencies"][0])
    return (pipeline["branch"] == "main" and pipeline["event"] == "manual" and
            any(str(workflow["id"]) == dependency and workflow["name"] == "release-preflight" and
                workflow["state"] == "success" for workflow in pipeline["workflows"]))


def cancel_pending(api, receipt, queued):
    if receipt["task"] in queued:
        route = f"repos/7/pipelines/{receipt['number']}"
        pipeline = api(route)
        if pipeline["status"] in {"pending", "running", "blocked"} and any(
                str(workflow["id"]) == receipt["task"] and workflow["state"] in {"pending", "running", "blocked"}
                for workflow in pipeline["workflows"]):
            api(f"{route}/cancel", "POST")


def powershell(ssh, script):
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    return subprocess.run(
        ["ssh", *ssh, "powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, check=True, timeout=25,
    ).stdout.strip()


def transfer(ssh, source, destination):
    subprocess.run(["scp", "-q", *ssh[:-1], str(source), f"{ssh[-1]}:C:/ArteamisCI/{destination}"],
                   capture_output=True, check=True, timeout=90)


def guest_connection(config, r2, bucket, state, receipt, vm):
    if not vm.get("PublicIpAddress"):
        return None
    ip = str(ipaddress.IPv4Address(vm["PublicIpAddress"]))
    known_hosts = state / (receipt["instance"] + ".known_hosts")
    if not known_hosts.exists():
        from botocore.exceptions import ClientError

        try:
            stream = r2.get_object(Bucket=bucket, Key=receipt["host_key"])["Body"]
        except ClientError as error:
            if error.response["Error"]["Code"] not in {"404", "NoSuchKey", "NotFound"}:
                raise
            return None
        with stream:
            fields = stream.read(1025).decode("ascii").split()
        if len(fields) < 2 or fields[0] != "ssh-ed25519":
            raise ValueError("Unexpected Windows SSH host public key")
        decoded = base64.b64decode(fields[1], validate=True)
        if len(decoded) != 51 or not decoded.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
            raise ValueError("Malformed Windows Ed25519 host public key")
        with known_hosts.open("x") as file:
            file.write(f"{ip} {fields[0]} {fields[1]}\n")
        known_hosts.chmod(0o600)
    return ["-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=7",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
            "-i", str(private_file(config["ssh_key"])), f"Administrator@{ip}"]


def schedule(ssh, name, script, minutes):
    powershell(ssh, rf"""
$ErrorActionPreference = 'Stop'
$exec = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$action = New-ScheduledTaskAction -Execute $exec -Argument '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\ArteamisCI\{script}'
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes {minutes})
Register-ScheduledTask -TaskName '{name}' -Action $action -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName '{name}'
""")


def scheduled_task(ssh, name):
    return powershell(ssh, f"""
$task = Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue
if ($task) {{
  if ((Get-ScheduledTaskInfo -TaskName '{name}').LastRunTime.Year -gt 2000) {{ 'started' }}
  else {{ 'registered' }}
}}
# A missing Windows task is a normal first-boot observation.
exit 0
""")


def activate(config, api, ec2, path, receipt, ssh, agents):
    if powershell(ssh, r"Get-Content -Raw -ErrorAction SilentlyContinue C:\ArteamisCI\bootstrap.status") != "ready":
        return
    status = powershell(ssh, r"Get-Content -Raw -ErrorAction SilentlyContinue C:\ArteamisCI\toolchain.status; exit 0")
    if not status:
        toolchain_task = scheduled_task(ssh, "ArteamisCI-Toolchain")
        if not toolchain_task:
            transfer(ssh, TOOLS / "install-windows-toolchain.ps1", "install-windows-toolchain.ps1")
            schedule(ssh, "ArteamisCI-Toolchain", "install-windows-toolchain.ps1", 45)
        elif toolchain_task == "registered":
            powershell(ssh, "Start-ScheduledTask -TaskName ArteamisCI-Toolchain -ErrorAction Stop")
        return
    if status != "ready":
        raise ValueError("The native Windows toolchain reported a bootstrap failure")

    identity = receipt["instance"]
    name = f"woodpecker-windows-{identity}"
    agent_task = scheduled_task(ssh, "ArteamisCI-Woodpecker")
    if not agent_task:
        for previously_registered in agents:
            if previously_registered["name"] == name:
                api(f"agents/{previously_registered['id']}", "DELETE")
        powershell(ssh, r"New-Item -Type Directory -Force C:\ArteamisCI\woodpecker-agent,C:\ArteamisCI\r2-cache,C:\ArteamisCI\release | Out-Null")
        transfer(ssh, pathlib.Path(config["agent_binary"]), "woodpecker-agent/woodpecker-agent.exe")
        transfer(ssh, TOOLS / "run-windows-agent.ps1", "woodpecker-agent/run-windows-agent.ps1")
        transfer(ssh, TOOLS / "r2-cache.py", "r2-cache/r2-cache.py")
        transfer(ssh, private_file(config["cache_env"]), "r2-cache/.env")
        if receipt["channel"] == "production":
            transfer(ssh, private_file(config["signing_script"]), "release/windows-signing.ps1")
        agent = api("agents", "POST", {"name": name, "filters": {
            "woodpecker-ci.org/repo-id": "7", "woodpecker-ci.org/event": "manual",
            "woodpecker-ci.org/commit-branch": "main", "desktop_channel": receipt["channel"],
            "desktop_pipeline": receipt["pipeline"],
        }})
        token = agent["token"]
        if len(base64.b32decode(token)) != 32:
            raise ValueError("Unexpected Windows agent token format")
        receipt["agent_id"] = agent["id"]
        save(path, receipt)
        with tempfile.NamedTemporaryFile(mode="w") as credentials:
            credentials.write(f"WOODPECKER_AGENT_SECRET={token}\nWOODPECKER_HOSTNAME={name}\n"
                              f"WOODPECKER_SERVER={config['agent_endpoint']}\n"
                              f"ARTEAMIS_WINDOWS_RUNNER_CHANNEL={receipt['channel']}\n"
                              f"ARTEAMIS_WINDOWS_RUNNER_PIPELINE={receipt['pipeline']}\n")
            credentials.flush()
            transfer(ssh, pathlib.Path(credentials.name), "woodpecker-agent/agent.env")
        schedule(ssh, "ArteamisCI-Woodpecker", r"woodpecker-agent\run-windows-agent.ps1", 145)
    elif agent_task == "registered":
        powershell(ssh, "Start-ScheduledTask -TaskName ArteamisCI-Woodpecker -ErrorAction Stop")
    ec2.create_tags(Resources=[identity], Tags=[{"Key": "AgentStarted", "Value": "yes"}])
    receipt["activated"] = True
    save(path, receipt)


def reconcile_windows(config, state, api):
    import boto3

    options = {**config["windows_runner"], "agent_endpoint": config["agent_endpoint"]}
    profile = json.loads(private_file(options["profile"]).read_text())
    if profile["region"] != "us-east-1" or profile["tags"] != WORKER_TAGS:
        raise ValueError("Unexpected Windows runner profile")
    cache = dict(line.split("=", 1) for line in private_file(options["cache_env"]).read_text().splitlines() if line.strip())
    bucket = cache["R2_CACHE_BUCKET"]
    session = boto3.Session()
    if session.client("sts", region_name=profile["region"]).get_caller_identity()["Account"] != "779035457064":
        raise ValueError("The Windows controller AWS identity is outside the approved account")
    ec2 = session.client("ec2", region_name=profile["region"])
    r2 = r2_client(session, cache)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    queue = api("queue/info")
    pending = {str(job["id"]): job for job in queue.get("pending") or [] if eligible(job)}
    queued = {str(job["id"]) for key in ("pending", "waiting_on_deps", "running") for job in queue.get(key) or []}
    agents = api("agents") or []
    pages = ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": f"tag:{key}", "Values": [value]} for key, value in profile["tags"].items()],
    )
    instances = {vm["InstanceId"]: vm for page in pages for group in page["Reservations"] for vm in group["Instances"]}
    by_task = {next(tag["Value"] for tag in vm["Tags"] if tag["Key"] == "QueueTask"): vm
               for vm in instances.values() if any(tag["Key"] == "QueueTask" for tag in vm.get("Tags", []))}
    occupied = any(vm["State"]["Name"] not in RETIRED for vm in instances.values())
    now = int(time.time())
    queue_paths = list(state.glob("job-*.json"))
    for path in queue_paths:
        receipt = json.loads(path.read_text())
        task_id = receipt["task"]
        current_task = pending.pop(task_id, None)
        age = now - receipt["created"]
        vm = instances.get(receipt.get("instance")) or by_task.get(task_id)
        if vm:
            receipt.setdefault("instance", vm["InstanceId"])
            receipt["observed"] = True
            if vm["InstanceId"] != receipt["instance"]:
                raise ValueError("Unexpected duplicate Windows worker for a queue task")
            receipt.pop("request", None)
            root = next((disk["Ebs"] for disk in vm.get("BlockDeviceMappings", [])
                         if disk["DeviceName"] == profile["root_device"] and disk.get("Ebs")), None)
            if root:
                if not root.get("DeleteOnTermination"):
                    raise ValueError("Windows worker root volume is missing DeleteOnTermination")
                receipt["volume"] = root["VolumeId"]
            save(path, receipt)
            name = vm["State"]["Name"]
            if name not in RETIRED and (task_id not in queued or age >= MAX_SECONDS or
                                       (not receipt.get("activated") and age >= BOOT_SECONDS) or name == "stopped"):
                ec2.terminate_instances(InstanceIds=[receipt["instance"]])
                cancel_pending(api, receipt, queued)
                continue
            if name == "shutting-down":
                continue
            if name != "terminated":
                if name == "running" and receipt.get("volume") and not receipt.get("activated") and not queue.get("paused"):
                    try:
                        ssh = guest_connection(options, r2, bucket, state, receipt, vm)
                        if ssh:
                            activate(options, api, ec2, path, receipt, ssh, agents)
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                        print(f"Waiting for Windows worker {receipt['instance']} to finish bootstrap", flush=True)
                continue

        if receipt.get("request") and not receipt.get("instance") and age < URL_SECONDS:
            can_launch = not occupied and not queue.get("paused")
            occupied = True
            if current_task and can_launch:
                reply = ec2.run_instances(**receipt["request"])
                receipt["instance"] = reply["Instances"][0]["InstanceId"]
                save(path, receipt)
            continue
        if receipt.get("instance"):
            if not vm and not receipt.get("cleanup_verified"):
                # Absence from a filtered listing alone is insufficient to confirm termination.
                direct = ec2.describe_instances(Filters=[{"Name": "instance-id", "Values": [receipt["instance"]]}])
                if (not receipt.get("observed") and age < BOOT_SECONDS) or any(
                        item["State"]["Name"] != "terminated" for group in direct["Reservations"] for item in group["Instances"]):
                    occupied = True
                    continue
            if not receipt.get("agent_revoked"):
                agent_ids = {agent["id"] for agent in agents if agent["name"] == f"woodpecker-windows-{receipt['instance']}"}
                if receipt.get("agent_id"):
                    agent_ids.add(receipt["agent_id"])
                for agent_id in agent_ids:
                    try:
                        api(f"agents/{agent_id}", "DELETE")
                    except urllib.error.HTTPError as error:
                        if error.code != 404:
                            raise
                receipt["agent_revoked"] = True
            if receipt.get("volume") and not receipt.get("cleanup_verified"):
                found = ec2.describe_volumes(Filters=[{"Name": "volume-id", "Values": [receipt["volume"]]}])
                receipt["cleanup_verified"] = not found["Volumes"]
                if receipt["cleanup_verified"]:
                    print(f"Windows worker {receipt['instance']} and volume {receipt['volume']} removed", flush=True)
        cancel_pending(api, receipt, queued)
        if age >= URL_SECONDS and receipt.get("host_key"):
            r2.delete_object(Bucket=bucket, Key=receipt.pop("host_key"))
        receipt.pop("request", None)
        save(path, receipt)

    if queue.get("paused") or occupied or not pending:
        return
    for task in pending.values():
        task_id, pipeline, channel = workflow_labels(task)
        if channel == "production":
            if not options.get("signing_script") or not production_preflight(api, task):
                continue
            private_file(options["signing_script"])
        with pathlib.Path(options["agent_binary"]).open("rb") as stream:
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            if digest.hexdigest() != options["agent_sha256"]:
                raise ValueError("Unexpected native Windows agent checksum")
        public_key = pathlib.Path(options["ssh_public_key"]).read_text()
        host_key, upload = host_key_upload(r2, bucket)
        subnet = profile["subnets"][int(task_id) % len(profile["subnets"])]
        spec = launch_request(profile, task, subnet, public_key, upload)
        path = state / f"job-{task_id}.json"
        receipt = {"task": task_id, "number": task["pipeline_number"], "pipeline": pipeline, "channel": channel,
                   "created": now, "host_key": host_key, "request": spec}
        save(path, receipt)
        reply = ec2.run_instances(**spec)
        receipt["instance"] = reply["Instances"][0]["InstanceId"]
        save(path, receipt)
        print(f"Windows worker {receipt['instance']} provisioned for queue task {task_id}", flush=True)
        return
