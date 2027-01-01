"""会话工具的离线请求、标记编号、稳定翻页与历史兼容性。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.agent import CodingAgent, message_to_sdk
from app.config import Settings
from app.observability import Observability
from app.schemas import (
    AsyncTaskCompletedEventData, AsyncTaskStartedEventData, NormalHostEventData,
    SessionEventReference, ToolCall, ToolCallEventData, ToolMessage, ToolResult, TurnStartEventData,
)
from app.workflow import (
    SessionEventError, SessionEventWorkflow, tool_call_snapshot, tool_result_snapshot,
    tool_retry_safety,
)
from tests.test_agent import FakeClient, reply
from tests.test_async_workflow import TASK, append_until_accepted
from tests.test_session_hardening import begin, completed
from tool.registry import TOOLSCHEMAS, call_tool, tool_schemas_for_session


class SessionCatalogTests(unittest.TestCase):
    def setUp(self):
        self.workflow = SessionEventWorkflow.in_memory()
        self.addCleanup(self.workflow.close)

    def query(self, **arguments):
        before = self.workflow.events
        raw = call_tool(
            ToolCall(id="query", name="list_session_events", arguments=arguments),
            session_id=self.workflow.session_id, session_events=before,
        )
        self.assertEqual(self.workflow.events, before)
        return ToolMessage.model_validate_json(raw).result

    def test_sdk_bound_snapshot_excludes_own_call_and_keeps_message_order(self):
        static_tools = json.dumps(TOOLSCHEMAS, ensure_ascii=False)
        client = FakeClient([
            reply(content="SECRET_ANSWER", reasoning="SECRET_REASONING"),
            reply(calls=[("SECRET_ID", "list_session_events", "{}")]),
            reply(calls=[("second", "list_session_events", '{"turn":2}')]),
            reply(content="完成"),
        ])
        with patch("app.agent.build_skill_catalog_message", return_value=None):
            agent = CodingAgent(
                client, Settings(api_key="offline"), session_workflow=self.workflow,
                system_prompt="系统", observability=Mock(spec=Observability),
            )
        self.addCleanup(agent.close)
        agent.run("SECRET_USER")
        agent.run("列举以上事件")
        requests = client.completions.requests
        for request in requests:
            self.assertEqual(json.dumps(request["tools"], ensure_ascii=False), static_tools)
        self.assertNotIn("through_seq=", static_tools)
        self.assertNotIn("1:2:2-user", static_tools)
        self.assertNotIn("SECRET", static_tools)
        self.assertEqual(requests[2]["messages"][:3], requests[1]["messages"])
        self.assertEqual(requests[3]["messages"][:5], requests[2]["messages"])
        messages = requests[2]["messages"]
        self.assertEqual(
            [item["role"] for item in messages],
            ["system", "user", "user", "assistant", "tool"],
        )
        self.assertIn("SECRET_ANSWER", messages[1]["content"])
        self.assertIn("1:2:2-user", messages[1]["content"])
        self.assertIn("1:4:4-assistant", messages[1]["content"])
        self.assertNotIn("SECRET_REASONING", str(messages))
        self.assertEqual(messages[2]["content"], "列举以上事件")
        first = ToolResult.model_validate_json(messages[-1]["content"]).output
        self.assertEqual((first.through_seq, first.turn_count), (9, 2))
        self.assertGreater(first.cached_tokens, 0)
        self.assertEqual(first.cache_budget_tokens, self.workflow.history_cache_tokens)
        self.assertNotIn("groups", first.model_dump())
        self.assertEqual([block.seq for block in first.events], list(range(1, 10)))
        self.assertEqual([row.ref for row in first.events if row.access == "text"],
                         ["1:2:2-user", "1:4:4-assistant"])
        self.assertEqual(first.open_turn, 2)
        self.assertEqual(first.events[7].access, "hidden")
        self.assertNotIn("2:8:8-user", messages[-1]["content"])
        entries = json.loads(messages[-1]["content"])["output"]["events"]
        for row in entries:
            if row["access"] == "hidden":
                self.assertNotIn("ref", row)
        second = ToolResult.model_validate_json(requests[3]["messages"][-1]["content"]).output
        self.assertNotIn("SECRET", first.model_dump_json() + second.model_dump_json())
        self.assertNotIn("through_seq", str(second.events))
        blocks = {block.seq: block for block in second.events}
        self.assertEqual(blocks[11].details["tool_name"], "list_session_events")
        self.assertEqual(blocks[12].details["call_seq"], 11)
        self.assertEqual(blocks[14].details["step"], 1)
        finished = self.workflow.project_context("系统").directory.parents[1]
        self.assertEqual((finished.status, finished.tool_call_count), ("completed", 2))
        agent.compact_history(summary="已完成", replace_start_seq=1, replace_end_seq=6)
        self.assertNotIn("SECRET_USER", str(agent.to_sdk_messages()))
        self.assertNotIn("SECRET_ANSWER", str(agent.to_sdk_messages()))

    def test_sdk_omits_replaced_refs_without_modifying_the_host_result_or_summary(self):
        completed(self.workflow)
        self.workflow.append_compaction_summary(summary="摘要", replace_start_seq=1, replace_end_seq=6)
        context = self.workflow.project_context("系统")
        for args, summary in (({"seq": 2}, "0:7:7-summary"), ({"seq": 2, "through_seq": 3}, None)):
            with self.subTest(args=args):
                raw = call_tool(
                    ToolCall(id="list", name="list_session_events", arguments=args),
                    session_id=context.session_id, session_context=context,
                )
                host = ToolMessage.model_validate_json(raw)
                sdk = message_to_sdk(host)
                page = ToolResult.model_validate_json(sdk["content"]).output
                self.assertEqual(page.summary_ref, summary)
                self.assertEqual(page.events[0].access, "hidden")
                self.assertIsNone(page.events[0].ref)
                self.assertEqual(host.result.output.events[0].ref, "1:2:2-user")
                self.assertEqual(host.model_dump_json(), raw)

    def test_only_hidden_entries_may_omit_their_ref(self):
        entry = {"turn": 1, "seq": 2, "type": "user/message", "details": {}}
        for access in ("text", "metadata"):
            with self.subTest(access=access), self.assertRaises(ValueError):
                SessionEventReference(**entry, access=access)
        with self.assertRaises(ValueError):
            SessionEventReference(**entry, access="hidden", ref="1:3:3-user")

    def test_tool_definitions_are_independent_of_snapshot_and_caller_mutation(self):
        first = tool_schemas_for_session(())
        completed(self.workflow)
        second = tool_schemas_for_session(self.workflow.project_context("系统"))
        self.assertEqual(first, second)
        first[-1]["function"]["parameters"]["properties"].clear()
        self.assertNotEqual(first, second)
        self.assertEqual(second, TOOLSCHEMAS)
        self.assertEqual(tool_schemas_for_session(self.workflow.events), second)

    def test_append_after_projection_does_not_advance_the_lookup_watermark(self):
        client = FakeClient([
            reply(calls=[("first", "list_session_events", "{}")]),
            reply(content="完成"),
        ])
        agent = CodingAgent(
            client, Settings(api_key="offline"), session_workflow=self.workflow,
            system_prompt="系统", observability=Mock(spec=Observability),
        )
        self.addCleanup(agent.close)
        refresh = agent._refresh_messages

        def append_after_first_step_projection():
            refresh()
            if len(self.workflow.events) == 3:
                self.workflow.append(
                    "host/normal", NormalHostEventData(source="cli", message="LATE_NOTICE")
                )

        with patch.object(agent, "_refresh_messages", append_after_first_step_projection):
            agent.run("列目录")
        first, second = client.completions.requests
        self.assertEqual(first["tools"], TOOLSCHEMAS)
        self.assertNotIn("LATE_NOTICE", str(first["messages"]))
        self.assertEqual(second["tools"], first["tools"])
        self.assertIn("LATE_NOTICE", str(second["messages"]))
        result = ToolResult.model_validate_json(second["messages"][-1]["content"])
        self.assertEqual(result.output.through_seq, 3)

    def test_flat_pages_keep_stable_prefix_after_new_turn_and_summary(self):
        for _ in range(30):
            completed(self.workflow)
        summary = self.workflow.append_compaction_summary(
            summary="SECRET_SUMMARY", replace_start_seq=1, replace_end_seq=6,
        )
        first = self.query().output
        self.assertEqual(len(first.events), 24)
        self.assertEqual(first.next_start_seq, 25)
        self.assertEqual(first.events[6].seq, 7)
        completed(self.workflow)
        seen = [row.seq for row in first.events]
        page = first
        while page.next_start_seq is not None:
            page = self.query(start_seq=page.next_start_seq, through_seq=first.through_seq).output
            self.assertEqual(page.turn_count, 30)
            self.assertNotIn("SECRET", page.model_dump_json())
            self.assertEqual(page.events[0].seq, seen[-1] + 1)
            seen.extend(row.seq for row in page.events)
        self.assertEqual(seen, list(range(1, summary.seq + 1)))
        last = page.events[-1]
        self.assertEqual(last.ref, f"0:{summary.seq}:{summary.seq}-summary")
        self.assertEqual(last.details, {"replace_start_seq": 1, "replace_end_seq": 6})
        exact = self.query(seq=8).output
        self.assertEqual(exact.events[0].ref, "2:8:8-user")
        self.assertEqual([(block.seq, block.type) for block in exact.events], [(8, "user/message")])
        self.assertEqual(first.through_seq, summary.seq)
        self.assertNotIn("cached_tokens", first.model_dump())
        self.assertNotIn("cache_budget_tokens", first.model_dump())
        self.assertEqual(tool_schemas_for_session(self.workflow.events), TOOLSCHEMAS)

    def test_open_long_turn_pages_cover_every_seq_once(self):
        self.workflow.append("turn/start", TurnStartEventData(turn_id="a" * 32))
        self.workflow.append_batch(
            ("host/normal", NormalHostEventData(source="cli", message="SECRET_HOST"))
            for _ in range(74)
        )
        parent = self.workflow.project_context("系统").directory.parents[0]
        self.assertEqual((parent.status, parent.count), ("open", 75))
        start = 1
        seen = []
        while start is not None:
            page = self.query(turn=1, start_seq=start, through_seq=75).output
            self.assertNotIn("SECRET", page.model_dump_json())
            self.assertLessEqual(len(page.events), 24)
            seen.extend(block.seq for block in page.events)
            if page.next_start_seq is not None:
                self.assertGreater(page.next_start_seq, start)
            start = page.next_start_seq
        self.assertEqual(seen, list(range(1, 76)))

    def test_async_links_omit_task_ids_requests_and_results(self):
        append_until_accepted(self.workflow)
        self.workflow.append("async/task/started", AsyncTaskStartedEventData(task_id=TASK))
        self.workflow.append("async/task/completed", AsyncTaskCompletedEventData(
            task_id=TASK, result=tool_result_snapshot(ToolResult(status="success", output="SECRET")),
        ))
        output = self.query().output
        blocks = output.events
        self.assertEqual(blocks[5].details["call_seq"], 5)
        self.assertEqual(blocks[-1].details["accepted_seq"], 6)
        for value in ("1+1", TASK, "SECRET"):
            self.assertNotIn(value, output.model_dump_json())
        self.workflow.append_batch(
            ("host/normal", NormalHostEventData(source="cli", message="notice"))
            for _ in range(24)
        )
        parent = self.workflow.project_context("系统").directory.parents[0]
        self.assertEqual(parent.tool_call_count, 1)
        self.assertEqual(self.query(turn=1).output.events[4].ref, "1:5:5-tooluse")

    def test_binding_invalid_ranges_and_empty_session(self):
        empty = self.query().output
        self.assertEqual((empty.events, empty.turn_count, empty.through_seq), ([], 0, 0))
        completed(self.workflow)
        call = ToolCall(id="q", name="list_session_events", arguments={})
        self.assertEqual(tool_retry_safety(call), "safe")
        for kwargs in (
            {},
            {"session_id": "0" * 32, "session_events": self.workflow.events},
            {"session_id": self.workflow.session_id, "session_events": self.workflow.events[1:]},
        ):
            result = ToolMessage.model_validate_json(call_tool(call, **kwargs)).result
            self.assertEqual(result.status, "denied")
        for arguments in (
            {"session_id": self.workflow.session_id}, {"path": "x"}, {"turn": 0},
            {"seq": True}, {"turn": 1, "seq": 3}, {"limit": 33}, {"through_seq": 7},
            {"start_seq": 7}, {"turn": 2}, {"seq": 7}, {"turn": 1, "start_seq": 7},
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.query(**arguments).status, "error")

    def test_legacy_unknown_catalog_call_replays_but_new_calls_require_safe(self):
        call = ToolCall(id="old", name="list_session_events", arguments={})
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "session"
            with SessionEventWorkflow(storage_directory=directory) as old:
                turn, _ = begin(old, [call])
                event = ToolCallEventData(
                    turn_id=turn, step=0, call=tool_call_snapshot(call), retry_safety="inspect_external",
                )
                with self.assertRaises(SessionEventError):
                    old.append("tool/call", event)
                with patch("app.workflow.tool_retry_safety", return_value="inspect_external"):
                    old.append("tool/call", event)
            with SessionEventWorkflow(storage_directory=directory) as restored:
                self.assertEqual(restored.unresolved_external_calls(), (event,))
                restored.resolve_tool_outcome(call.id, applied=False, evidence="旧版本没有此工具")
                completed(restored)
            with SessionEventWorkflow(storage_directory=directory) as reopened:
                self.assertFalse(reopened.unresolved_external_calls())
