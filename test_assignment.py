import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fleet
import intent
from dev_chat import owner_turn
from web_orchestration import make_status


class AssignmentTests(unittest.TestCase):
    def test_discussion(self):
        with patch("intent.urlopen") as call:
            for text in ["example: investigate OPNsense", "> Fix the bug", "Do not queue this"]:
                self.assertEqual(intent.classify(text, "m", "http://localhost"), "CHAT")
            call.assert_not_called()
            call.side_effect = TimeoutError()
            self.assertEqual(intent.classify("Investigate", "m", "http://localhost"), "UNKNOWN")

    def test_routing(self):
        for text, expected in [("Fix the router", "TASK"), ("Fix smaniktahla/ralf-web", "ENGINEERING")]:
            response = io.BytesIO(b'{"choices":[{"message":{"content":"ENGINEERING"}}]}')
            with patch("intent.urlopen", return_value=response):
                self.assertEqual(intent.classify(text, "m", "http://localhost"), expected)

    def test_repo_free_admission_and_lookup(self):
        entries = []
        def api(path, method="GET", data=None):
            if method == "POST":
                entries.append(dict(data, id="1234abcd"))
                return entries[-1]
            return {"tasks": entries if "status=pending" in path else []}

        with TemporaryDirectory() as root, patch("fleet.collect", return_value="health evidence"):
            lane = SimpleNamespace(PROFILE=Path(root), ASSIGNEE="human", api=api,
                                   settings=lambda: {"authorized_tasks": []}, valid_repo=lambda _: True)
            read, work = Mock(return_value="analysis"), Mock()
            turn = owner_turn(read, work, classify=lambda _: "TASK", lane=lane)
            for _ in range(2):
                self.assertIn("1234abcd", turn("Investigate OPNsense", []))
            self.assertEqual(len(entries), 1)
            self.assertNotIn("repo", entries[0]["context"])
            self.assertIn("health evidence", read.call_args.args[0])
            work.assert_not_called()
            status = make_status(lane, include_operations=True)
            self.assertEqual(json.loads(status({"atq_id": "1234abcd"}))["task"]["status"], "pending")

    def test_bounded_checks(self):
        self.assertEqual(fleet.scope("Investigate OPNsense"), ("vep1",))
        self.assertEqual(fleet.scope("Check AI2 without SSH"), ())
        self.assertEqual(len(fleet.scope("all hosts")), 13)
        with patch("fleet.subprocess.run") as run:
            with self.assertRaises(ValueError):
                fleet.diagnose("ai1;anything", "health")
            with self.assertRaises(ValueError):
                fleet.diagnose("ai1", "shell")
            run.assert_not_called()

    def test_retry_only_adjacent_owner_brief(self):
        brief = "# ATQ — Connectivity\n\n**Assigned to:** Ralf\\\n**Status:** Ready"
        retry = "Ok please try again. "
        history = [{"role": "user", "content": brief}, {"role": "assistant", "content": "No ID"}]
        self.assertEqual(intent.retry_brief(retry, history), brief)
        self.assertIsNone(intent.retry_brief(retry, history[1:]))
        self.assertIsNone(intent.retry_brief("Any news?", history))
        with patch("operations.admit", return_value=("1013de45", "done")) as admit:
            turn = owner_turn(Mock(), Mock(), classify=lambda text: "TASK" if text == brief else "CHAT")
            self.assertIn("1013de45", turn(retry, history))
            admit.assert_called_once_with(None, brief, retry=True)
        history.append({"role": "user", "content": "Discuss the router"})
        self.assertIsNone(intent.retry_brief(retry, history))

    def test_direct_investigation(self):
        existing = {"id":"1013de45", "instructions":"AIRD-11", "status":"pending"}
        agent = Mock(return_value="Findings")
        with patch("operations.lookup", return_value=existing), patch("operations.admit") as admit, \
                patch("operations.save_report") as save:
            turn = owner_turn(Mock(), Mock(), classify=lambda _: "ENGINEERING", investigate=agent)
            self.assertIn("Findings", turn("Investigate 1013de45", []))
            self.assertIn("AIRD-11", agent.call_args.args[0])
            save.assert_called_once_with(None,"1013de45","Findings")
            admit.assert_not_called()
