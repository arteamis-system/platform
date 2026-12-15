"""Offline queue and Woodpecker API fixtures for the Linux dispatcher."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import dispatch as d


def fixture(runner="backend-release", event="push"):
    repo, name, direct, prior = d.RELEASES[runner]
    repo_id, full_name = repo
    config = {"repos": {str(repo_id): {"name": full_name, "classes": [runner],
                                      "class_events": {runner: [event]}}}, "max_workers": 1}
    workflows = [{"id": n, "name": gate, "state": "success"}
                 for n, gate in enumerate(prior + direct, start=1)]
    statuses = {str(row["id"]): "success" for row in workflows if row["name"] in direct}
    workflows.append({"id": 99, "name": name, "state": "pending"})
    pipeline = {"id": 123, "number": 17, "status": "running", "event": event, "branch": "main",
                "ref": "refs/heads/main", "commit": "a" * 40, "workflows": workflows}
    labels = {"runner_task": runner, "qualification": "linux-pilot", "platform": "linux/amd64",
              d.EVENT_LABEL: event, d.REPO_LABEL: str(repo_id), d.BRANCH_LABEL: "main",
              "woodpecker-ci.org/repo-full-name": full_name, "pipeline_number": "17"}
    task = {"id": "99", "repo_id": repo_id, "name": name, "pipeline_id": 123, "pipeline_number": 17,
            "run_on": ["success"], "dep_status": statuses, "dependencies": list(statuses), "labels": labels}
    return config, task, pipeline


class Routing(unittest.TestCase):
    def test_gol_routes_stay_isolated(self):
        for product, architecture in (("website", "amd64"), ("app", "arm64"), ("platform", "arm64")):
            runner = f"gol-{product}-release"
            name = f"Gol-Network/{product}"
            labels = {"runner_task": runner, d.EVENT_LABEL: "push", d.REPO_LABEL: "77",
                      d.BRANCH_LABEL: "main", "qualification": "linux-pilot",
                      "platform": f"linux/{architecture}", "woodpecker-ci.org/repo-full-name": name}
            task = {"id": "15", "repo_id": 77, "name": "release-production", "labels": labels}
            config = dict.fromkeys(("dispatcher", "subnet", "security_group", "key_name", "root_device"), "fixture")
            config.update(ami="amd64", repos={"77": {"name": name, "classes": [runner]}})
            self.assertEqual(d.approved_task(config, task), architecture == "amd64")
            config["release_arm64_ami"] = "arm64"
            self.assertTrue(d.approved_task(config, task))
            for key, value in ((d.BRANCH_LABEL, "dev"), (d.EVENT_LABEL, "manual"),
                               ("platform", "other"), ("woodpecker-ci.org/repo-full-name", "other")):
                with patch.dict(labels, {key: value}):
                    self.assertFalse(d.approved_task(config, task))
            self.assertFalse(d.approved_task(config, dict(task, name="checks")))
            with patch.object(d, "aws", return_value={"Instances": [{"InstanceId": "i-gol"}]}) as aws:
                d.launch(config, task)
                spec = json.loads(aws.call_args.args[-1])
            self.assertEqual(spec["ImageId"], architecture)
            self.assertEqual(spec["IamInstanceProfile"]["Name"], f"GOLWoodpecker{product.title()}Release")
            self.assertEqual(spec["MetadataOptions"]["HttpPutResponseHopLimit"], 2)
            filters = d.agent_filters(d.tags(spec["TagSpecifications"][0]))
            self.assertEqual(filters["!" + d.BRANCH_LABEL], "main")
            self.assertEqual(filters["!runner_task"], runner)
            self.assertNotIn("!pipeline_number", filters)

    def test_release_routes(self):
        for runner, event in [(r, "push") for r in d.RELEASES] + [("web-release", "manual")]:
            config, task, pipeline = fixture(runner, event)
            with patch.object(d, "request", return_value=pipeline) as api:
                self.assertTrue(d.approved_task(config, task, "fixture"))
                api.assert_called_once_with(config, "fixture", f"repos/{task['repo_id']}/pipelines/17")
                config["repos"][str(task["repo_id"])].pop("class_events")
                self.assertFalse(d.approved_task(config, task, "fixture"))

    def test_direct_backend_release_only(self):
        config, task, pipeline = fixture()
        # Do not derive the expected graph from the dispatcher policy.
        pipeline["workflows"] = [
            {"id": 1, "name": "checks", "state": "success"},
            {"id": 2, "name": "image", "state": "success"},
            {"id": 99, "name": "release", "state": "pending"},
        ]
        task.update(dependencies=["2"], dep_status={"2": "success"})
        with patch.object(d, "request", return_value=pipeline):
            self.assertTrue(d.approved_task(config, task, "fixture"))
            pipeline["workflows"][1]["state"] = "skipped"
            self.assertFalse(d.approved_task(config, task, "fixture"))
            pipeline["workflows"][1]["state"] = "success"
            pipeline["workflows"].append({"id": 3, "name": "staging", "state": "success"})
            task.update(dependencies=["3"], dep_status={"3": "success"})
            self.assertFalse(d.approved_task(config, task, "fixture"))
            repo = config["repos"]["3"]
            repo["classes"].append("backend-staging")
            repo["class_events"]["backend-staging"] = ["push"]
            task["labels"]["runner_task"] = "backend-staging"
            self.assertFalse(d.approved_task(config, task, "fixture"))
            self.assertNotIn("backend-staging", d.CAPACITY)

    def test_untrusted_event_even_when_misconfigured(self):
        for event in ("manual", "pull_request", d.METADATA, "tag", "deployment"):
            config, task, _ = fixture(event=event)
            self.assertFalse(d.approved_task(config, task, "fixture"))

    def test_mismatched_queue_or_pipeline(self):
        for target, changes in [
            ("labels", {d.BRANCH_LABEL: "dev", d.REPO_LABEL: "4", "pipeline_number": "18",
                        "qualification": "other", "platform": "linux/arm64",
                        "woodpecker-ci.org/repo-full-name": "other/backend"}),
            ("task", {"id": "77", "name": "checks", "run_on": ["failure"], "dependencies": [],
                      "dep_status": {"3": "failure"}, "pipeline_id": 1}),
            ("pipeline", {"number": 1, "ref": "refs/tags/main", "branch": "dev", "event": "manual",
                          "from_fork": True, "status": "killed", "commit": "", "workflows": []}),
        ]:
            for key, value in changes.items():
                config, task, pipeline = fixture()
                {"labels": task["labels"], "task": task, "pipeline": pipeline}[target][key] = value
                with self.subTest(target=target, key=key), patch.object(d, "request", return_value=pipeline):
                    self.assertFalse(d.approved_task(config, task, "fixture"))

    def test_failed_skipped_or_missing_gate(self):
        for runner in d.RELEASES:
            for state in ("skipped", "failure", "pending", "killed"):
                config, task, pipeline = fixture(runner)
                pipeline["workflows"][0]["state"] = state
                with patch.object(d, "request", return_value=pipeline):
                    self.assertFalse(d.approved_task(config, task, "fixture"))

    def test_metadata_requires_opt_in_and_known_ci_workflow(self):
        for runner, name, rid in [("web-test", "pr", 4), ("web-test", "security", 4),
                                  ("backend-qualification", "checks", 3)]:
            config, task, _ = fixture("web-release" if rid == 4 else "backend-release", "pull_request")
            repo = config["repos"][str(rid)]
            repo["classes"] = [runner]
            task["labels"]["runner_task"] = runner
            task["name"] = name
            self.assertTrue(d.approved_task(config, task))
            task["labels"][d.EVENT_LABEL] = d.METADATA
            self.assertFalse(d.approved_task(config, task))
            repo["class_events"][runner] = [d.METADATA]
            self.assertTrue(d.approved_task(config, task))
            task["name"] = "release"
            self.assertFalse(d.approved_task(config, task))

    def test_launch_and_recheck_before_registration(self):
        config, task, pipeline = fixture()
        config.update(dict.fromkeys(["dispatcher", "ami", "subnet", "security_group", "key_name",
                                     "root_device"], "fixture"))
        with patch.object(d, "aws", return_value={"Instances": [{"InstanceId": "i-fixture"}]}) as aws:
            d.launch(config, task)
            spec = json.loads(aws.call_args.args[-1])
        self.assertNotIn("IamInstanceProfile", spec)
        self.assertEqual(spec["MetadataOptions"]["HttpPutResponseHopLimit"], 1)
        vm = {"Tags": spec["TagSpecifications"][0]["Tags"], "State": {"Name": "running"},
              "LaunchTime": d.datetime.datetime.now(d.datetime.timezone.utc).isoformat(), "InstanceId": "i-test"}
        filters = d.agent_filters(d.tags(vm))
        self.assertEqual(filters, {"!" + key: task["labels"][key] for key in (
            d.EVENT_LABEL, d.BRANCH_LABEL, d.REPO_LABEL, "qualification", "runner_task", "pipeline_number")})
        responses = {"queue/info": {"pending": [task]}, "agents": [], "repos/3/pipelines/17": pipeline}
        with TemporaryDirectory() as state, patch.object(d, "instances", return_value=[vm]), \
                patch.object(d, "request", side_effect=lambda c, t, route: responses[route]), \
                patch.object(d.backend_cd, "available", return_value=True), patch.object(d, "activate") as activate, patch.object(d, "aws") as aws:
            pipeline["status"] = "killed"
            d.reconcile(config, "fixture", Path(state))
            activate.assert_not_called()
            pipeline["status"] = "running"
            d.reconcile(config, "fixture", Path(state))
            activate.assert_called_once()
            aws.assert_not_called()
