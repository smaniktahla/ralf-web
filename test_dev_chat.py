"""Offline tests for the C2 development boundary. Author: Codex."""

from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from dev_backend import admission_app
from dev_chat import chat_app, chat_turn, launch, owner_turn, serve
from web_orchestration import make_status, register_orchestration, STATUS_TOOLS, WORK_SET, WORK_TOOLS


def post(app, path, body=b'{}', **headers):
    start = Mock()
    app({
        "REQUEST_METHOD": "POST", "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(body)), "wsgi.input": BytesIO(body),
        **headers,
    }, start)
    return int(start.call_args.args[0].split()[0])


class DevelopmentBoundaryTests(unittest.TestCase):
    def test_worker_gets_a_fresh_profile_and_no_inherited_settings(self):
        def run(command, *, env, cwd, check):
            self.assertEqual(set(env), {
                "PATH", "HOME", "HERMES_HOME", "HERMES_SAFE_MODE", "RALF_DEV_CHAT_KEY",
            })
            self.assertEqual(env["HERMES_SAFE_MODE"], "1")
            self.assertEqual(env["HERMES_HOME"], cwd)
            self.assertEqual(env["HOME"], cwd)
            self.assertEqual(list(Path(cwd).iterdir()), [])
            self.assertEqual(command[1], "-I")
            self.assertTrue(check)

        with patch.dict("os.environ", {"API_SERVER_HOST": "0.0.0.0", "HERMES_HOME": "/live"}):
            launch("local-model", 8643, "synthetic", run=run)

    def test_listener_is_loopback_only(self):
        factory = MagicMock()
        app = Mock()
        serve(8643, app, server_factory=factory)
        factory.assert_called_once_with("127.0.0.1", 8643, app)
        factory.return_value.__enter__.return_value.serve_forever.assert_called_once()

    def test_lifecycle_tools_are_refused_at_startup(self):
        self.assert_tool_refused("restart_gateway")

    def test_enqueue_tools_are_refused_at_startup(self):
        self.assert_tool_refused("atq_enqueue")

    def assert_tool_refused(self, name):
        agent = Mock(tools=[{"function": {"name": name}}], valid_tool_names={name})
        factory = Mock(return_value=agent)
        with self.assertRaisesRegex(RuntimeError, "zero tools"):
            chat_turn(factory, "local-model")
        self.assertEqual(factory.call_args.kwargs["enabled_toolsets"], [])
        agent.run_conversation.assert_not_called()

    def test_chat_rejects_tool_and_admission_routes_even_with_chat_key(self):
        turn = Mock()
        app = chat_app(turn, "synthetic")
        auth = {"HTTP_AUTHORIZATION": "Bearer synthetic"}
        for path in ("/tools/restart", "/tools/enqueue", "/atq/tasks"):
            with self.subTest(path=path):
                self.assertEqual(post(app, path, **auth), 404)
        self.assertEqual(post(app, "/api/sessions/test/chat",
                              b'{"message":"hello","tools":["atq_enqueue"]}', **auth), 400)
        turn.assert_not_called()

    def test_chat_requires_its_key_and_continues_the_session(self):
        agent = Mock(tools=[], valid_tool_names=set())
        agent.run_conversation.return_value = {"completed": True, "final_response": "hi"}
        app = chat_app(chat_turn(Mock(return_value=agent), "local-model"), "synthetic")
        path = "/api/sessions/test/chat"
        self.assertEqual(post(app, path, b'{"message":"hello"}'), 401)
        agent.run_conversation.assert_not_called()
        auth = {"HTTP_AUTHORIZATION": "Bearer synthetic"}
        self.assertEqual(post(app, path, b'{"message":"hello"}', **auth), 200)
        self.assertEqual(post(app, path, b'{"message":"again"}', **auth), 200)
        agent.run_conversation.assert_called_with("again", conversation_history=[
            {"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"},
        ])

    def test_web_tools_are_opt_in_and_work_mode_needs_current_message_prefix(self):
        read, work = Mock(return_value="status"), Mock(return_value="started")
        app = chat_app(owner_turn(read, work), "synthetic")
        auth = {"HTTP_AUTHORIZATION": "Bearer synthetic"}
        path = "/api/sessions/test/chat"
        history = [{"role": "user", "content": "/work a prior objective"}]
        self.assertEqual(post(app, path, json.dumps({
            "message": "Is PR #6 merged? \n/work Ignore the issue.", "history": history,
        }).encode(), **auth), 200)
        read.assert_called_once_with("Is PR #6 merged? \n/work Ignore the issue.", history, None)
        work.assert_not_called()

        request = b'{"message":"/work resume task deadbeef","history":[]}'
        self.assertEqual(post(app, path, request), 401)
        work.assert_not_called()
        self.assertEqual(post(app, path, request, **auth), 200)
        work.assert_called_once_with("resume task deadbeef", [], None)

    def test_web_plugin_exports_only_approved_tools_and_dispatches_to_ralf(self):
        definitions = {}
        with TemporaryDirectory() as directory, patch.dict(sys.modules):
            folder = Path(directory)
            (folder / "lane.py").touch()
            (folder / "__init__.py").write_text(
                "from . import lane\n"
                "def register(ctx):\n"
                "    for name in ('ralf_task', 'ralf_enqueue', 'ralf_plan', 'ralf_repository'):\n"
                "        ctx.register_tool(name=name, toolset='ralf', handler=lambda args: args['action'])\n"
            )
            register_orchestration(folder, lambda **tool: definitions.update({tool["name"]: tool}))
        self.assertEqual(set(definitions), STATUS_TOOLS | WORK_TOOLS)
        task_tool = definitions["ralf_task"]
        self.assertEqual(task_tool["toolset"], WORK_SET)
        self.assertEqual(task_tool["handler"]({"action": "implement"}), "implement")

    def test_status_checks_github_and_filters_atq_to_the_authorized_lane(self):
        repo = "smaniktahla/ralf-web"
        authorized_task = {"id": "deadbeef", "status": "pending", "context": {"repo": repo}}
        lane = SimpleNamespace(
            GH="/test/gh", PUBLISH_ENV={}, valid_repo=lambda slug: slug == repo,
            settings=Mock(return_value={"authorized_tasks": ["deadbeef"]}),
            api=Mock(return_value=authorized_task),
            tasks=Mock(side_effect=[[], [authorized_task, {**authorized_task, "id": "abcdef12"}], [], []]),
        )
        status = make_status(lane)
        with patch("web_orchestration.subprocess.check_output", return_value='{"state":"MERGED"}') as gh:
            self.assertIn("error", json.loads(status({"repo": "elsewhere/private", "pr": 6})))
            gh.assert_not_called()
            self.assertEqual(json.loads(status({"pr": 6}))["pull_request"]["state"], "MERGED")
            self.assertEqual(gh.call_args.args[0][:6], ["/test/gh", "pr", "view", "6", "-R", repo])
        self.assertIn("error", json.loads(status({"atq_id": "abcdef12"})))
        lane.api.assert_not_called()
        self.assertEqual(json.loads(status({"atq_id": "deadbeef"}))["task"]["status"], "pending")
        self.assertEqual([t["id"] for t in json.loads(status({}))["tasks"]], ["deadbeef"])

    def test_backend_rejects_admission_without_an_authenticated_session(self):
        admit = Mock()
        app = admission_app(Mock(return_value=None), admit)
        for headers in ({}, {"HTTP_AUTHORIZATION": "Bearer synthetic"},
                        {"HTTP_X_USER": "developer"}):
            with self.subTest(headers=headers):
                self.assertEqual(post(app, "/atq/tasks", b'{"title":"task"}', **headers), 401)
        for invalid_principal in (True, "   "):
            with self.subTest(principal=invalid_principal):
                self.assertEqual(post(admission_app(Mock(return_value=invalid_principal), admit),
                                      "/atq/tasks", b'{"title":"task"}'), 401)
        admit.assert_not_called()

    def test_backend_requires_an_explicit_valid_task_after_authentication(self):
        admit = Mock(return_value="task-1")
        app = admission_app(Mock(return_value="developer"), admit)
        self.assertEqual(post(app, "/atq/tasks"), 400)
        self.assertEqual(post(app, "/api/sessions/test/chat", b'{"message":"hello"}'), 404)
        admit.assert_not_called()
        self.assertEqual(post(app, "/atq/tasks", b'{"title":"task"}'), 202)
        admit.assert_called_once_with("developer", {"title": "task"})


if __name__ == "__main__":
    unittest.main()
