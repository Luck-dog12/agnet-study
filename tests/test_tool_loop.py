"""用离线模型验证正常进展、重复调用和会话事件的收尾。"""

import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from app.agent import AgentLoopLimitError, CodingAgent
from app.async_tasks import AsyncTaskExecutionResult
from app.config import Settings
from app.observability import Observability
from app.schemas import CodeInterpreterOutput, ToolMessage, ToolResult
from app.workflow import SessionEventWorkflow
from tests.test_agent import FakeClient, reply
from tool.registry import PreparedAsyncToolCall, ToolExecutionMetadata


class ToolLoopTests(unittest.TestCase):
    def agent(self, replies, *, workflow=None, **kwargs):
        client = FakeClient(replies)
        with patch("app.agent.build_skill_catalog_message", return_value=None):
            agent = CodingAgent(
                client, Settings(api_key="offline"), system_prompt="Test agent",
                session_workflow=workflow or SessionEventWorkflow.in_memory(),
                observability=Mock(spec=Observability), **kwargs,
            )
        self.addCleanup(agent.close)
        return agent, client.completions.requests

    def test_twelve_pages_with_identical_text_and_distinct_offsets_can_finish(self):
        pages = [
            reply(calls=[(str(i), "read_session_events", json.dumps({
                "seqs": [4], "offset": i, "max_chars": 1,
            }))])
            for i in range(12)
        ]
        agent, requests = self.agent([reply(content="甲" * 12), *pages, reply(content="读完")])
        self.assertIsNone(agent.max_tool_rounds)
        agent.run("记录")
        self.assertEqual(agent.run("逐页读取"), "读完")
        blocks = [
            json.loads(request["messages"][-1]["content"])["output"]["blocks"][0]
            for request in requests[2:]
        ]
        self.assertEqual([block["offset"] for block in blocks], list(range(12)))
        self.assertEqual("".join(block["content"] for block in blocks), "甲" * 12)

    def test_directory_growth_and_snapshot_numbers_do_not_count_as_progress(self):
        for name, arguments in (
            ("list_session_events", "{}"),
            ("search_session_events", '{"query":"empty"}'),
            ("read_session_events", '{"turn":1}'),
            ("read_session_events", '{"refs":["1:4:4-assistant"]}'),
        ):
            with self.subTest(tool=name):
                agent, requests = self.agent([
                    reply(content="第一轮"),
                    *[reply(calls=[(str(i), name, arguments)]) for i in range(3)],
                    reply(calls=[("next", name, arguments)]),
                    reply(content="下一轮正常"),
                ])
                agent.run("记录")
                with self.assertRaisesRegex(AgentLoopLimitError, "3 次"):
                    agent.run("重复查询")
                self.assertEqual(len(requests), 4)
                self.assertEqual(agent.messages[-1].result.status, "success")
                self.assertEqual(agent.run("新请求"), "下一轮正常")

    def test_third_failure_is_recorded_and_remaining_calls_are_not_started(self):
        def fail(call, **kwargs):
            result = ToolResult(
                status="denied" if call.id == "2" else "error", error=f"PRIVATE-{call.id}",
            )
            return ToolMessage(tool_call_id=call.id, result=result).model_dump_json()

        with tempfile.TemporaryDirectory() as root, patch("app.agent.call_tool", side_effect=fail) as tool:
            directory = Path(root) / "session"
            agent, requests = self.agent([
                reply(calls=[("1", "read_file", '{"path":"a","offset":0}')]),
                reply(calls=[
                    ("2", "read_file", '{"offset":0,"path":"a"}'),
                    ("3", "read_file", '{"path":"a","offset":0}'),
                    ("4", "write_file", '{"path":"b","content":"never"}'),
                    ("5", "list_files", '{}'),
                ]),
            ], workflow=SessionEventWorkflow(storage_directory=directory))
            with self.assertRaises(AgentLoopLimitError) as caught:
                agent.run("重复失败")
            self.assertNotIn("PRIVATE", str(caught.exception))
            self.assertEqual((len(requests), tool.call_count), (2, 3))
            agent.close()
            with SessionEventWorkflow(storage_directory=directory) as reopened:
                events = reopened.events
                results = [e.data for e in events if e.type == "tool/result"]
                self.assertEqual([r.call_id for r in results], ["1", "2", "3", "4", "5"])
                self.assertEqual(
                    [r.recovery_status for r in results], ["recorded"] * 3 + ["not_started"] * 2,
                )
                self.assertIn("PRIVATE-3", results[2].result.result_json)
                self.assertEqual([(e.type, e.data.kind) for e in events[-2:]], [
                    ("step/end", "error"), ("turn/end", "error"),
                ])
                self.assertFalse(reopened.unresolved_external_calls())

    def test_alternating_calls_stop_only_if_the_intermediate_results_repeat(self):
        for changed in (False, True):
            def read(call, **kwargs):
                text = call.id if changed and call.arguments["path"] == "b" else "same"
                return ToolMessage(
                    tool_call_id=call.id, result=ToolResult(status="success", output=text),
                ).model_dump_json()

            with self.subTest(changed=changed), patch("app.agent.call_tool", side_effect=read) as tool:
                agent, _ = self.agent([
                    *[reply(calls=[(str(i), "read_file", json.dumps({"path": path}))])
                      for i, path in enumerate("ab" * 5)],
                    reply(content="完成"),
                ])
                if changed:
                    self.assertEqual(agent.run("交替查询"), "完成")
                    self.assertEqual(tool.call_count, 10)
                else:
                    with self.assertRaises(AgentLoopLimitError):
                        agent.run("交替查询")
                    self.assertEqual(tool.call_count, 5)

    def test_async_placeholders_are_ignored_until_the_actual_command_finishes(self):
        releases = [Event() for _ in range(3)]

        def prepare(call, **kwargs):
            release = releases[int(call.id)]

            def runner(_context):
                if not release.wait(5):
                    raise RuntimeError("test runner timeout")
                output = CodeInterpreterOutput(
                    exit_code=1, stdout="", stderr=f"failure {call.id}", result="", truncated=False,
                )
                return AsyncTaskExecutionResult.from_tool_result(ToolResult(status="success", output=output))

            return PreparedAsyncToolCall(
                call=call, metadata=ToolExecutionMetadata(True, "code_interpreter", True),
                arguments_json='{"code":"1/0"}', runner=runner, cancel_hook=release.set,
            )

        def waiting(index):
            releases[index].set()
            yield from reply(content="等待结果")

        replies = []
        for i in range(3):
            replies.extend([reply(calls=[(str(i), "code_interpreter", '{"code":"1/0"}')]), waiting(i)])
        agent, requests = self.agent(replies)
        with patch("app.agent.prepare_async_tool_call", side_effect=prepare):
            with self.assertRaises(AgentLoopLimitError):
                agent.run("计算")
        self.assertEqual(len(requests), 6)
        types = [e.type for e in agent.session_events]
        self.assertEqual(types.count("async/task/completed"), 3)
        self.assertEqual(types.count("tool/result"), 3)
        self.assertEqual(agent.session_events[-1].data.kind, "error")

    def test_explicit_zero_still_prevents_dispatch(self):
        agent, _ = self.agent([reply(calls=[("a", "list_files", "{}")])], max_tool_rounds=0)
        with patch("app.agent.call_tool") as tool, self.assertRaises(AgentLoopLimitError):
            agent.run("检查")
        tool.assert_not_called()
        self.assertEqual(agent.session_events[-3].data.recovery_status, "not_started")
