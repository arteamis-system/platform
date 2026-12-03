import unittest

from dispatch import EVENT_LABEL, REPO_LABEL, approved_task


class ApprovedTaskTest(unittest.TestCase):
    def setUp(self):
        self.config = {"repos": {"4": {"name": "arteamis-system/web", "classes": ["web-test", "checks"]}}}
        self.task = {
            "repo_id": 4,
            "labels": {
                REPO_LABEL: "4",
                EVENT_LABEL: "pull_request_metadata",
                "woodpecker-ci.org/repo-full-name": "arteamis-system/web",
                "qualification": "linux-pilot",
                "platform": "linux/amd64",
                "runner_task": "web-test",
            },
        }

    def test_pull_request_metadata_requires_an_explicit_class_opt_in(self):
        self.assertFalse(approved_task(self.config, self.task))
        self.config["repos"]["4"]["class_events"] = {"web-test": ["pull_request_metadata"]}
        self.assertTrue(approved_task(self.config, self.task))
        self.task["labels"]["runner_task"] = "checks"
        self.assertFalse(approved_task(self.config, self.task))
        self.task["labels"][EVENT_LABEL] = "pull_request"
        self.assertTrue(approved_task(self.config, self.task))
