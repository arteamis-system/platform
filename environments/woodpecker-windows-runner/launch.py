#!/usr/bin/env python3
"""Build and qualify the EC2 request for the approved Desktop Windows workflow."""
import argparse
import hashlib
import json
import os
import pathlib
import re
import secrets


DIRECTORY = pathlib.Path(__file__).resolve().parent
WORKFLOWS = {"staging-windows": "staging", "release-windows": "production"}


def workflow_labels(task):
    labels = task.get("labels") or {}
    channel = WORKFLOWS.get(task.get("name"))
    pipeline = labels.get("desktop_pipeline", "")
    number = str(task.get("pipeline_number", ""))
    task_id = str(task.get("id", ""))
    if (
        task.get("repo_id") != 7
        or labels.get("woodpecker-ci.org/repo-full-name") != "arteamis-system/desktop"
        or labels.get("woodpecker-ci.org/commit-branch") != "main"
        or labels.get("woodpecker-ci.org/event") != "manual"
        or labels.get("platform") != "windows/amd64"
        or labels.get("backend") != "local"
        or labels.get("runner_task") != "desktop-windows"
        or not channel or labels.get("desktop_channel") != channel
        or not re.fullmatch(r"[1-9][0-9]*", number)
        or not re.fullmatch(rf"{number}-r[0-9]*", pipeline)
        or not re.fullmatch(r"[1-9][0-9]*", task_id)
    ):
        raise ValueError("The queue entry does not identify a manual Desktop Windows workflow on main")
    return task_id, pipeline, channel


def r2_client(session, env):
    from botocore.config import Config

    endpoint = env["R2_CACHE_ENDPOINT"]
    if not re.fullmatch(r"https://[a-f0-9]{32}(?:\.(?:eu|fedramp))?\.r2\.cloudflarestorage\.com", endpoint):
        raise ValueError("Expected the Cloudflare R2 S3 endpoint")
    return session.client(
        "s3", region_name="auto", endpoint_url=endpoint,
        aws_access_key_id=env["R2_CACHE_ACCESS_KEY_ID"],
        aws_secret_access_key=env["R2_CACHE_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def host_key_upload(client, bucket):
    key = f"desktop-runners/windows/ssh/{secrets.token_hex(20)}.pub"
    signed = client.generate_presigned_url(
        "put_object", Params={"Bucket": bucket, "Key": key, "ContentType": "text/plain", "IfNoneMatch": "*"},
        ExpiresIn=1200,
    )
    return key, signed


def launch_request(profile, task, subnet, public_key, upload_url):
    task_id, pipeline, channel = workflow_labels(task)
    if profile["region"] != "us-east-1" or subnet not in profile["subnets"]:
        raise ValueError("Subnet is outside the Windows Terraform profile")
    key_fields = public_key.split()
    if len(key_fields) < 2 or key_fields[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", key_fields[1]):
        raise ValueError("Use an Ed25519 SSH public key for the controller")
    if not re.fullmatch(r"https://[A-Za-z0-9./_?%&=+:-]+", upload_url):
        raise ValueError("Unexpected R2 upload URL format")
    user_data = (DIRECTORY / "bootstrap.ps1").read_text().replace(
        "__CONTROLLER_SSH_KEY__", " ".join(key_fields[:2]),
    ).replace("__HOST_KEY_UPLOAD__", upload_url)
    tags = {
        **profile["tags"], "Name": "arteamis-woodpecker-desktop-windows",
        "QueueTask": task_id, "DesktopPipeline": pipeline, "DesktopChannel": channel,
    }
    return {
        "ImageId": profile["ami"], "InstanceType": profile["instance_type"],
        "MinCount": 1, "MaxCount": 1,
        "ClientToken": hashlib.sha256(f"desktop-windows/{task_id}/{subnet}".encode()).hexdigest(),
        "NetworkInterfaces": [{"DeviceIndex": 0, "SubnetId": subnet, "Groups": [profile["security_group"]],
                               "AssociatePublicIpAddress": True, "DeleteOnTermination": True}],
        "InstanceInitiatedShutdownBehavior": "terminate",
        "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
        "BlockDeviceMappings": [{"DeviceName": profile["root_device"], "Ebs": {
            "VolumeType": "gp3", "VolumeSize": profile["disk_gib"], "Encrypted": True, "DeleteOnTermination": True,
        }}],
        "TagSpecifications": [{"ResourceType": "instance",
                               "Tags": [{"Key": key, "Value": value} for key, value in tags.items()]}],
        # Botocore encodes EC2 UserData before sending the request.
        "UserData": user_data,
    }


def main():
    import boto3
    from botocore.exceptions import ClientError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=pathlib.Path, help="Terraform windows_runner JSON output")
    parser.add_argument("queue_entry", type=pathlib.Path, help="Woodpecker queue task JSON")
    parser.add_argument("subnet", help="Subnet within the Windows Terraform profile")
    parser.add_argument("public_key", type=pathlib.Path, help="Controller SSH public key")
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text())
    task = json.loads(args.queue_entry.read_text())
    session = boto3.Session()
    storage = r2_client(session, os.environ)
    _, upload_url = host_key_upload(storage, os.environ["R2_CACHE_BUCKET"])
    spec = launch_request(profile, task, args.subnet, args.public_key.read_text(), upload_url)
    try:
        session.client("ec2", region_name=profile["region"]).run_instances(DryRun=True, **spec)
    except ClientError as error:
        if error.response["Error"]["Code"] != "DryRunOperation":
            raise
        print(f"Windows EC2 dry run authorized for {spec['InstanceType']} in {profile['region']}.")
    else:
        raise RuntimeError("Expected EC2 to reject the dry-run request after checking permissions")


if __name__ == "__main__":
    main()
