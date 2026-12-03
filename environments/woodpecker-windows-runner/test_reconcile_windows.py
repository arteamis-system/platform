import base64
import hashlib
import io
import json
import pathlib
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import reconcile_windows as worker


def task(number=18, identity="66", channel="staging"):
    return {"id": identity, "name": "staging-windows" if channel == "staging" else "release-windows",
            "repo_id": 7, "pipeline_number": number, "labels": {
                "woodpecker-ci.org/repo-full-name": "arteamis-system/desktop",
                "woodpecker-ci.org/commit-branch": "main", "woodpecker-ci.org/event": "manual",
                "platform": "windows/amd64", "backend": "local", "runner_task": "desktop-windows",
                "desktop_channel": channel, "desktop_pipeline": f"{number}-r"}}


class WindowsLifecycleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = pathlib.Path(temporary.name)
        self.state = root / "state"
        self.instance = "i-0123456789abcdef0"
        self.volume = "vol-0123456789abcdef0"
        self.host_public = b"ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + b"a" * 32)
        self.options = {
            "profile": self.local_file(root, "profile.json", json.dumps({
                "region": "us-east-1", "tags": worker.WORKER_TAGS, "ami": "ami-fixture", "instance_type": "m6a.2xlarge",
                "disk_gib": 100, "root_device": "/dev/sda1", "security_group": "sg-fixture", "subnets": ["subnet-fixture"],
            })),
            "cache_env": self.local_file(root, "cache.env", "R2_CACHE_BUCKET=bucket\n"),
            "ssh_key": self.local_file(root, "control.key", "fixture"),
            "ssh_public_key": self.local_file(root, "control.pub", self.host_public.decode()),
            "agent_binary": self.local_file(root, "agent.exe", "fixture binary"),
            "agent_sha256": hashlib.sha256(b"fixture binary").hexdigest(),
        }
        self.config = {"windows_runner": self.options, "agent_endpoint": "pipeline.example.net:443"}
        self.now = 1000
        self.queue = {"pending": [task()]}
        self.cloud = {"Reservations": []}
        self.ec2 = Mock()
        self.ec2.get_caller_identity.return_value = {"Account": "779035457064"}
        self.ec2.get_paginator.return_value.paginate.side_effect = lambda **kwargs: [self.cloud]
        self.ec2.describe_instances.side_effect = lambda **kwargs: self.cloud
        self.ec2.run_instances.return_value = {"Instances": [{"InstanceId": self.instance}]}
        self.r2 = Mock()
        self.r2.get_object.side_effect = lambda **kwargs: {"Body": io.BytesIO(self.host_public)}
        self.calls = []
        self.pipeline = {"branch": "main", "event": "manual", "workflows": []}
        self.start_patch(patch.dict("sys.modules", {
            "boto3": types.SimpleNamespace(Session=lambda: types.SimpleNamespace(client=lambda *a, **kw: self.ec2)),
            "botocore.exceptions": types.SimpleNamespace(ClientError=RuntimeError),
        }))
        self.start_patch(patch.object(worker, "time", types.SimpleNamespace(time=lambda: self.now)))
        self.start_patch(patch.object(worker, "r2_client", return_value=self.r2))
        self.start_patch(patch.object(worker, "host_key_upload", return_value=("host-key", "https://example.net/key")))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def local_file(root, name, contents):
        path = root / name
        path.write_text(contents)
        path.chmod(0o600)
        return str(path)

    def api(self, route, method="GET", body=None):
        self.calls.append((route, method, body))
        if route == "queue/info":
            return self.queue
        if route == "agents" and method == "GET":
            return []
        if route == "agents" and method == "POST":
            return {"id": 42, "token": base64.b32encode(b"a" * 32).decode()}
        if route == "agents/42" and method == "DELETE":
            return None
        if route == "repos/7/pipelines/18" and method == "GET":
            return self.pipeline
        raise AssertionError(route)

    def run_tick(self):
        worker.reconcile_windows(self.config, self.state, self.api)

    def vm(self, state):
        self.cloud = {"Reservations": [{"Instances": [{"InstanceId": self.instance, "State": {"Name": state},
            "PublicIpAddress": "192.0.2.3", "Tags": [{"Key": "QueueTask", "Value": "66"}],
            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeId": self.volume, "DeleteOnTermination": True}}],
        }]}]}

    def test_one_worker_starts_and_retires_with_verified_disk_cleanup(self):
        self.run_tick()
        self.assertTrue(self.ec2.run_instances.call_args.kwargs["UserData"].startswith("<powershell>"))
        self.queue["pending"].append(task(19, "67"))
        # The AWS list can lag behind a successful RunInstances response.
        self.run_tick()
        self.assertEqual(self.ec2.run_instances.call_count, 1)
        self.queue["pending"].pop()
        self.vm("running")
        commands = self.start_patch(patch.object(worker, "powershell", side_effect=["ready", "", "ready", "ready", ""]))
        copied = self.start_patch(patch.object(worker, "transfer"))
        self.start_patch(patch.object(worker, "scheduled_task", return_value=""))
        scheduled = self.start_patch(patch.object(worker, "schedule"))
        self.run_tick()
        self.assertEqual(scheduled.call_args.args[1], "ArteamisCI-Toolchain")
        self.run_tick()
        self.assertEqual(scheduled.call_args.args[1], "ArteamisCI-Woodpecker")
        self.assertTrue(commands.called)
        self.assertTrue((self.state / f"{self.instance}.known_hosts").read_bytes().startswith(b"192.0.2.3 ssh-ed25519 "))
        destinations = {call.args[2] for call in copied.call_args_list}
        self.assertIn("r2-cache/r2-cache.py", destinations)
        self.assertIn("r2-cache/.env", destinations)
        self.assertNotIn("release/windows-signing.ps1", destinations)
        registration = next(body for route, method, body in self.calls if (route, method) == ("agents", "POST"))
        self.assertEqual(registration["filters"]["desktop_pipeline"], "18-r")
        self.queue = {}
        self.run_tick()
        self.ec2.terminate_instances.assert_called_once_with(InstanceIds=[self.instance])
        self.vm("terminated")
        self.ec2.describe_volumes.return_value = {"Volumes": [{"VolumeId": self.volume}]}
        self.run_tick()
        self.assertFalse(json.loads((self.state / "job-66.json").read_text())["cleanup_verified"])
        self.ec2.describe_volumes.return_value = {"Volumes": []}
        self.now += worker.URL_SECONDS
        self.run_tick()
        receipt = json.loads((self.state / "job-66.json").read_text())
        self.assertTrue(receipt["cleanup_verified"] and receipt["agent_revoked"])
        self.r2.delete_object.assert_called_once_with(Bucket="bucket", Key="host-key")
        self.assertIn(("agents/42", "DELETE", None), self.calls)

    def test_ambiguous_launch_retries_exact_request(self):
        self.ec2.run_instances.side_effect = [TimeoutError(), self.ec2.run_instances.return_value]
        with self.assertRaises(TimeoutError):
            self.run_tick()
        self.run_tick()
        self.assertEqual(self.ec2.run_instances.call_args_list[0], self.ec2.run_instances.call_args_list[1])

    def test_production_needs_preflight_and_signing_configuration(self):
        production = task(channel="production")
        production.update(dependencies=["1"], dep_status={"1": "failure"})
        self.queue = {"pending": [production]}
        self.run_tick()
        production["dep_status"]["1"] = "success"
        self.run_tick()
        self.options["signing_script"] = self.local_file(self.state.parent, "signing.ps1", "fixture")
        self.pipeline["workflows"] = [{"id": 1, "name": "unrelated", "state": "success"}]
        self.run_tick()
        self.ec2.run_instances.assert_not_called()
        self.pipeline["workflows"][0]["name"] = "release-preflight"
        self.run_tick()
        self.ec2.run_instances.assert_called_once()


if __name__ == "__main__":
    unittest.main()
