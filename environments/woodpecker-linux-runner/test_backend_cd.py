"""Offline fixtures for the controller, guest transfer and dispatch boundaries."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import backend_cd as cd
import dispatch as d
from test_dispatch import fixture


class Controller(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "workflows").mkdir()
        (root / "receipts").mkdir()
        self.files = []
        for name in ("checks", "image", "release"):
            (root / "workflows" / (name + ".yaml")).write_text(name)
            self.files.append({"name": name, "data": base64.b64encode(name.encode()).decode()})
        (root / "cosign.pub").write_text("test-public")
        data = dict(VM_HOST="example.invalid", VM_KEY="fixture", VM_KNOWN_HOSTS="fixture",
                    CUTOVER="woodpecker-production-v1")
        file = root / "release.json"
        file.write_text(json.dumps(data))
        file.chmod(0o600)
        self.pl = fixture()[2]
        self.image = self.pl["workflows"][1]
        self.image.update(state="pending")
        self.meta = dict(RepoId="3", Event="push", PipelineNumber="17",
                         RunnerTask="backend-image", QueueTask="2")
        self.sbom = b'{"spdxVersion":"SPDX-2.3"}'
        self.digest = "sha256:" + "b" * 64
        self.receipt = f"17 {'a'*40} {self.digest} {hashlib.sha256(self.sbom).hexdigest()}\n".encode()
        self.ssh = ["ssh", "fixture"]
        for p in [patch.object(cd, "CONFIG", root), patch.object(cd, "STATE", root),
                  patch.object(cd, "current_main"), patch.object(cd, "prepare"),
                  patch.object(cd, "registry_token", return_value="bearer-fixture"),
                  patch.object(cd, "github_token", return_value="ephemeral"), patch.object(cd.subprocess, "run"),
                  patch.object(cd.subprocess, "check_output", side_effect=self.worker)]:
            p.start()
            self.addCleanup(p.stop)

    def api(self, route):
        return {"repos/3/pipelines/17": self.pl, "repos/3/pipelines/17/config": self.files}[route]

    def worker(self, args, **kw):
        self.assertEqual(args[:2], self.ssh)
        self.assertIn("test ! -L", args[-1])
        return self.sbom if args[-1].endswith("sbom.json") else self.receipt

    def launch(self):
        env = cd.provision(self.api, self.meta, self.ssh, 7)
        self.assertIn(cd.SOCKET, env)
        self.assertIn(cd.OUTPUT, env)
        self.assertNotIn("fixture", env)
        bundle = json.loads(cd.subprocess.run.call_args.kwargs["input"])
        self.assertEqual(set(bundle), {"GH_TOKEN", "REGISTRY_TOKEN",
                                      "pipeline", "sha", "role"})
        self.image.update(state="success", agent_id=7)

    def collect(self):
        cd.collect(self.api, self.meta, self.ssh, 7)

    def release(self):
        meta = dict(self.meta, RunnerTask="backend-release", QueueTask="99")
        return cd.provision(self.api, meta, self.ssh, 8)

    def test_roundtrip(self):
        self.launch()
        self.collect()
        self.collect()
        self.assertEqual(cd.subprocess.check_output.call_count, 2)
        self.assertTrue(cd.available("17"))
        self.assertNotIn(cd.SOCKET, self.release())
        calls = cd.subprocess.run.call_args_list
        self.assertEqual(calls[1].args[0], [cd.SIGN, "17", "a" * 40, self.digest])
        self.assertEqual(set(calls[1].kwargs["env"]), {"PATH", "HOME"})
        data = json.loads(calls[2].kwargs["input"])
        self.assertEqual(data["IMAGE_DIGEST"], self.digest)
        self.assertEqual(data["BUILD_PUBLIC_KEY"], "test-public")
        self.assertNotIn("SIGNING_URI", data)

    def test_bad_receipt_or_agent(self):
        self.launch()
        with self.assertRaises(cd.Denied):
            cd.collect(self.api, self.meta, self.ssh, 8)
        self.sbom += b"changed"
        with self.assertRaises(cd.Denied):
            self.collect()
        self.assertFalse(cd.available("17"))
        with self.assertRaises(FileNotFoundError):
            self.release()

    def test_changed_config_or_extra_credentials(self):
        self.files[1]["data"] = "AAAA"
        with self.assertRaises(cd.Denied):
            self.launch()
        self.files[1]["data"] = base64.b64encode(b"image").decode()
        f = cd.CONFIG / "release.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), GH_TOKEN="fixture")))
        with self.assertRaises(cd.Denied):
            self.release()
        cd.subprocess.run.assert_not_called()

    def test_sign_failure(self):
        self.launch()
        self.collect()
        cd.subprocess.run.side_effect = subprocess.CalledProcessError(1, cd.SIGN)
        with self.assertRaises(subprocess.CalledProcessError):
            self.release()
        self.assertEqual(cd.subprocess.run.call_args.args[0][0], cd.SIGN)

    def test_stale_main_after_sign(self):
        self.launch()
        self.collect()
        cd.current_main.side_effect = [None, cd.Denied()]
        with self.assertRaises(cd.Denied):
            self.release()
        self.assertEqual(cd.subprocess.run.call_args.args[0][0], cd.SIGN)

    def test_dispatch_waits_for_authenticated_pickup(self):
        config, task, _ = fixture()
        routes = {"queue/info": {"pending": [task]}, "agents": [], "repos/3/pipelines/17": self.pl}
        with patch.object(d, "request", side_effect=lambda c, t, route: routes[route]), \
                patch.object(d, "instances", return_value=[]), patch.object(d, "launch") as launch:
            self.launch()
            d.reconcile(config, "fixture", cd.STATE)
            launch.assert_not_called()
            self.collect()
            d.reconcile(config, "fixture", cd.STATE)
            launch.assert_called_once()


class GuestPreparation(unittest.TestCase):
    def test_app_token_callback_is_single_line(self):
        with patch.object(cd.subprocess, "check_output", return_value=b"ephemeral-test\n") as call:
            self.assertEqual(cd.github_token(), "ephemeral-test")
            self.assertEqual(call.call_args.args[0], ["/opt/backend-cd/github-token"])
            self.assertEqual(call.call_args.kwargs["stderr"], subprocess.DEVNULL)
            for invalid in (b"", b"token\nsecond", b"access token: example"):
                call.return_value = invalid
                with self.assertRaises(cd.Denied):
                    cd.github_token()

    def test_private_pull_by_digest_and_builder_only_for_image(self):
        with TemporaryDirectory() as tmp, patch.object(cd, "CONFIG", Path(tmp)), \
                patch.object(cd.subprocess, "run") as run:
            root = Path(tmp)
            (root / "workflows").mkdir()
            builder = "moby/buildkit@sha256:" + "a" * 64
            (root / "buildkit-image").write_text(builder)
            for role in ("image", "release"):
                ref = "ghcr.io/arteamis-system/backend-cd-" + role + "@sha256:" + "b" * 64
                workflow = root / "workflows" / (role + ".yaml")
                workflow.write_text(f"    image: {ref}\n")
                with patch.object(cd, "registry_token", return_value="pull-only") as token:
                    cd.prepare(["ssh", "example"], role)
                token.assert_called_once_with("backend-cd-" + role, "pull")
                command = run.call_args.args[0][-1]
                self.assertIn(ref, command)
                self.assertEqual(builder in command, role == "image")
                self.assertNotIn("pull-only", command)
                payload = json.loads(run.call_args.kwargs["input"])
                self.assertEqual(payload["auths"]["ghcr.io"], {"registrytoken": "pull-only"})
                workflow.write_text("    image: unreviewed:latest")
                with self.assertRaises(cd.Denied):
                    cd.prepare(["ssh", "example"], role)
            self.assertEqual(run.call_count, 4)

    def test_registry_grant_scope_and_redirect_denial(self):
        config = {"auths": {"ghcr.io": {"auth": base64.b64encode(b"test:fixture").decode()}}}
        with patch.object(cd, "private_json", return_value=config), \
                patch.object(cd.http.client, "HTTPSConnection") as conn:
            result = conn.return_value.getresponse.return_value
            result.status = 200
            result.read.return_value = b'{"token":"test-token-fixture"}'
            self.assertEqual(cd.registry_token("backend", "pull"), "test-token-fixture")
            self.assertEqual(conn.return_value.request.call_args.args[1],
                             "/token?service=ghcr.io&scope=repository:arteamis-system/backend:pull")
            result.status = 302
            with self.assertRaises(cd.Denied):
                cd.registry_token("backend", "pull")
            with self.assertRaises(cd.Denied):
                cd.registry_token("backend-cd-release", "pull,push")
            self.assertEqual(conn.call_count, 2)


class Bootstrap(unittest.TestCase):
    def test_guest_preloads_one_plugin_and_only_image_starts_builder(self):
        import os
        import socket
        with TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as sock:
            root = Path(tmp)
            builder = "moby/buildkit@sha256:" + "b" * 64
            (root / "buildkit").mkdir()
            sock.bind(str(root / "buildkit/buildkitd.sock"))
            script = Path(__file__).with_name("prepare-backend.sh").read_text()
            script = script.replace("/run/", tmp + "/")
            (root / "stub").write_text("""#!/bin/bash
echo "${0##*/} $*" >>"$TRACE"
case "${0##*/} $*" in
  "findmnt "*) echo tmpfs ;;
  "docker container inspect "*) exit 1 ;;
  "docker image inspect --format "*) echo 1000:1000 ;;
  "docker --config "*) test -f "$2/config.json" ;;
esac
""")
            (root / "stub").chmod(0o700)
            for program in ("findmnt", "docker", "install", "chgrp", "chmod"):
                (root / program).symlink_to(root / "stub")
            for role in ("release", "image"):
                plugin = "ghcr.io/arteamis-system/backend-cd-" + role + "@sha256:" + "a" * 64
                trace = root / role
                args = ["bash", "-c", script, "prepare", plugin]
                if role == "image":
                    args.append(builder)
                subprocess.run(args, input=b"private-fixture", check=True,
                               env={"PATH": tmp + ":" + os.environ["PATH"], "TRACE": str(trace)})
                log = trace.read_text()
                self.assertIn("pull " + plugin, log)
                self.assertNotIn("private-fixture", log)
                self.assertEqual("docker run " in log, role == "image")
                self.assertFalse(list(root.glob("backend-pull.*")))
