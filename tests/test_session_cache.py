"""从已提交的事件验收目录增量、整轮淘汰、可见性和持久化重建。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.agent import CodingAgent
from app.config import Settings
from app.observability import Observability
from app.schemas import (
    AsyncTaskCompletedEventData, AsyncTaskStartedEventData, NormalHostEventData, StepEndEventData,
    ToolCall, ToolMessage, ToolResult, TurnEndEventData, TurnStartEventData,
)
from app.workflow import SessionEventError, SessionEventWorkflow, tool_result_snapshot
from tests.test_agent import FakeClient, final_plan_json, reply
from tests.test_async_workflow import TASK, TURN, append_until_accepted
from tests.test_session_hardening import completed
from tool.registry import call_tool


def query(context, name, **arguments):
    raw = call_tool(
        ToolCall(id="query", name=name, arguments=arguments),
        session_context=context, session_id=context.session_id,
    )
    return ToolMessage.model_validate_json(raw).result


def notice(workflow):
    workflow.append("host/normal", NormalHostEventData(source="cli", message="通知"))


class SessionCacheTests(unittest.TestCase):
    def agent(self, responses, *, workflow=None, budget=8192):
        client = FakeClient(responses)
        if workflow is None:
            workflow = SessionEventWorkflow.in_memory(history_cache_tokens=budget)
        with patch("app.agent.build_skill_catalog_message", return_value=None):
            agent = CodingAgent(
                client, Settings(api_key="offline"), system_prompt="系统",
                session_workflow=workflow, observability=Mock(spec=Observability),
            )
        self.addCleanup(agent.close)
        return workflow, agent, client.completions.requests

    def test_directory_reuses_sealed_parents_and_preserves_previous_snapshots(self):
        with SessionEventWorkflow.in_memory() as workflow:
            self.assertFalse(workflow.project_context("系统").directory.parents)
            completed(workflow)
            first = workflow.project_context("系统")
            notice(workflow)
            completed(workflow)
            second = workflow.project_context("系统")
            self.assertIs(first.directory.parents[0], second.directory.parents[0])
            self.assertIs(first.directory.cached[0], second.directory.cached[0])
            self.assertEqual([(p.turn, p.start, p.end) for p in second.directory.parents],
                             [(1, 1, 6), (2, 8, 13)])
            self.assertEqual(first.directory.cached_turns, (1,))
            self.assertEqual(second.directory.cached_turns, (1, 2))
            self.assertEqual(query(first, "list_session_events").output.turn_count, 1)
            self.assertTrue(query(second, "list_session_events", seq=7).output.events[0].ref.startswith("0:7:7-"))
            prefix = query(second, "list_session_events", turn=2, through_seq=9).output
            self.assertEqual([row.seq for row in prefix.events], [8, 9])
            self.assertEqual(second.directory.prefix(second.events[:9]).parents[1].status, "open")
            self.assertEqual(second.directory.parents[1].status, "completed")
            self.assertEqual(query(first, "read_session_events", turn=2).status, "error")

    def test_rejected_batch_and_open_turn_do_not_publish_new_cached_history(self):
        with SessionEventWorkflow.in_memory() as workflow:
            completed(workflow)
            ready = workflow.project_context("系统")
            start = ("turn/start", TurnStartEventData(turn_id="f" * 32))
            with self.assertRaises(SessionEventError):
                workflow.append_batch([start, start])
            self.assertEqual(workflow.project_context("系统").directory, ready.directory)
            workflow.append(*start)
            tail = workflow.project_context("系统")
            notice(workflow)
            current = workflow.project_context("系统")
            self.assertEqual((tail.directory.parents[-1].end, current.directory.parents[-1].end), (7, 8))
            self.assertEqual(current.directory.parents[-1].status, "open")
            self.assertEqual(current.directory.cached_turns, (1,))
            self.assertIs(ready.directory.cached[0], current.directory.cached[0])

    def test_exact_budget_fifo_eviction_and_cold_read_do_not_reorder_cache(self):
        responses = [reply(content=f"ANSWER_{i}") for i in range(3)]
        probe, agent, _ = self.agent(responses)
        for i in range(3):
            agent.run(f"PROMPT_{i}")
        measured = probe.project_context("系统").directory
        # 恰好容纳最后两轮，包括历史提示、编号和 JSON 包装文字。
        budget = measured.cached_tokens - measured.cached[0].tokens
        workflow, agent, requests = self.agent([*responses, reply(content="好")], budget=budget)
        for i in range(3):
            agent.run(f"PROMPT_{i}")
        context = workflow.project_context("系统")
        self.assertEqual(context.directory.cached_turns, (2, 3))
        self.assertEqual(context.directory.cached_tokens, budget)
        self.assertEqual(len(context.directory.parents), 3)
        self.assertNotIn("ANSWER_0", context.directory.cache_text)
        found = query(context, "search_session_events", query="ANSWER_0").output
        self.assertEqual([(hit.seq, hit.turn) for hit in found.hits], [(4, 1)])
        self.assertEqual(found.hits[0].ref, "1:4:4-assistant")
        cold = query(context, "read_session_events", refs=[found.hits[0].ref]).output
        self.assertEqual(cold.blocks[0].content, "ANSWER_0")
        self.assertEqual(query(context, "read_session_events", seqs=[4]).output.blocks[0].content, "ANSWER_0")
        self.assertEqual(query(context, "read_session_events", turn=1).output.blocks[-1].content, "ANSWER_0")
        self.assertEqual(workflow.project_context("系统").directory, context.directory)
        agent.run("继续")
        self.assertEqual(requests[-1]["messages"][1]["content"], context.directory.cache_text)
        self.assertEqual(requests[-1]["messages"][-1]["content"], "继续")
        self.assertEqual(len(requests), 4)
        self.assertFalse(any(e.type == "tool/call" for e in workflow.events))

    def test_oversized_parent_and_zero_budget_never_send_a_partial_turn(self):
        for budget in (0, 1, 256):
            with self.subTest(budget=budget):
                workflow, agent, requests = self.agent([
                    reply(content="较早的回答"), reply(content="大" * 5000), reply(content="继续回答"),
                ], budget=budget)
                agent.run("第一个问题")
                agent.run("需要长答案的问题")
                context = workflow.project_context("系统")
                self.assertEqual(context.directory.cached_turns, ())
                self.assertEqual(context.directory.cached_tokens, 0)
                self.assertEqual(len(context.directory.parents), 2)
                self.assertEqual(query(context, "read_session_events", turn=2).status, "success")
                agent.run("当前问题")
                self.assertEqual([m["content"] for m in requests[-1]["messages"]], ["系统", "当前问题"])
                expected = (3,) if budget == 256 else ()
                self.assertEqual(workflow.project_context("系统").directory.cached_turns, expected)

    def test_summary_replaces_at_original_position_and_reopens_from_events_only(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / "session"
        workflow, agent, requests = self.agent([
            reply(content="旧结论甲"), reply(content="旧结论乙"), reply(content="较新结论"),
            reply(content="下一轮"), reply(content=final_plan_json()),
        ], workflow=SessionEventWorkflow(storage_directory=directory))
        for i in range(3):
            agent.run(f"问题{i}")
        before = workflow.project_context("系统")
        agent.compact_history(summary="前两轮摘要", replace_start_seq=1, replace_end_seq=12)
        updated = workflow.project_context("系统")
        self.assertIs(before.directory.parents[0], updated.directory.parents[0])
        self.assertIn("旧结论甲", before.directory.cache_text)
        self.assertNotIn("旧结论", updated.directory.cache_text)
        self.assertEqual(updated.directory.cache_text.count("前两轮摘要"), 1)
        self.assertLess(
            updated.directory.cache_text.index("前两轮摘要"), updated.directory.cache_text.index("较新结论")
        )
        self.assertEqual(query(updated, "read_session_events", turn=2).output.blocks[0].seq, 19)
        self.assertEqual(query(updated, "read_session_events", seqs=[4]).status, "error")
        agent.run("检查摘要")
        self.assertIn("前两轮摘要", str(requests[-1]["messages"]))
        self.assertNotIn("旧结论", str(requests[-1]["messages"]))
        agent.plan("独立规划")
        self.assertNotIn("前两轮摘要", str(requests[-1]))
        self.assertNotIn("较新结论", str(requests[-1]))
        final = workflow.project_context("系统")
        agent.close()
        with SessionEventWorkflow(storage_directory=directory) as reopened:
            restored = reopened.project_context("不同的系统提示")
            self.assertEqual(restored.events, final.events)
            self.assertEqual(restored.directory, final.directory)
            self.assertEqual(restored.history, final.history)
            self.assertEqual(restored.projected_seqs, final.projected_seqs)
            self.assertEqual(restored.request_messages[0].content, "不同的系统提示")
            self.assertEqual(restored.request_messages[1:], final.request_messages[1:])

    def test_tool_cache_uses_visible_results_only_and_never_reparses_the_sealed_prefix(self):
        workflow, agent, requests = self.agent([
            reply(calls=[("PRIVATE_ID", "read_file", '{"path":"PRIVATE_PATH"}')], reasoning="PRIVATE_REASON"),
            reply(content="已完成"), reply(calls=[("lookup", "read_session_events", '{"turn":1}')]),
            reply(content="已核对"), reply(content="无需重复查找"),
        ])
        result = ToolMessage(
            tool_call_id="PRIVATE_ID", result=ToolResult(status="success", output="UNIQUE_VALUE"),
        )
        with patch("app.agent.call_tool", return_value=result.model_dump_json()):
            agent.run("查看文件")
        agent.run("核对旧结果")
        agent.run("继续")
        context = workflow.project_context("系统")
        self.assertNotIn("PRIVATE", str(requests[-1]))
        self.assertEqual(str(requests[-1]).count("UNIQUE_VALUE"), 1)
        first = json.loads(context.directory.cached[0].text)
        self.assertEqual(first["turn"], 1)
        self.assertEqual([b["seq"] for b in first["blocks"]], [2, 6, 9])
        self.assertEqual([b["ref"] for b in first["blocks"]], [
            "1:2:2-user", "1:6:6-toolresult", "1:9:9-assistant",
        ])
        self.assertEqual(first["blocks"][1]["content"], "UNIQUE_VALUE")
        # 修改宿主拿到的消息不应影响以后按日志推导的目录、冷读取或模型请求。
        context.messages[1].content = "伪造的问题"
        context.request_messages[1].content = "伪造的缓存"
        with patch.object(ToolResult, "model_validate_json", wraps=ToolResult.model_validate_json) as parse:
            notice(workflow)
            later = workflow.project_context("新系统")
            self.assertIs(context.directory.cached[0], later.directory.cached[0])
            parse.assert_not_called()
        self.assertNotIn("伪造", str(later.request_messages))
        self.assertEqual(later.messages[1].content, "查看文件")
        self.assertEqual(later.request_messages[-1].content.count("通知"), 1)

    def test_cache_survives_more_than_five_turns_and_is_isolated_across_sessions(self):
        with SessionEventWorkflow.in_memory() as first, SessionEventWorkflow.in_memory() as second:
            for _ in range(8):
                completed(first)
                first.project_context("系统")
            context = first.project_context("系统")
            self.assertEqual(context.directory.cached_turns, tuple(range(1, 9)))
            self.assertEqual(context.directory.token_budget, 8192)
            self.assertFalse(second.project_context("系统").directory.parents)
            for name, arguments in (
                ("list_session_events", {}), ("read_session_events", {"turn": 1}),
                ("search_session_events", {"query": "回答"}),
            ):
                raw = call_tool(
                    ToolCall(id="query", name=name, arguments=arguments),
                    session_context=context, session_id=second.session_id,
                )
                self.assertEqual(ToolMessage.model_validate_json(raw).result.status, "denied")

    def test_mixed_prefix_replay_matches_incremental_projection_at_every_event(self):
        with SessionEventWorkflow.in_memory() as source:
            completed(source)
            notice(source)
            append_until_accepted(source)
            source.append("async/task/started", AsyncTaskStartedEventData(task_id=TASK))
            source.append("step/end", StepEndEventData(turn_id=TURN, step=0, kind="interrupted"))
            source.append("turn/end", TurnEndEventData(turn_id=TURN, kind="interrupted"))
            source.append_compaction_summary(summary="旧轮摘要", replace_start_seq=1, replace_end_seq=6)
            source.append("async/task/completed", AsyncTaskCompletedEventData(
                task_id=TASK, result=tool_result_snapshot(ToolResult(status="success", output="后台结果")),
            ))
            completed(source)
            notice(source)
            events = source.events

        with SessionEventWorkflow.in_memory(history_cache_tokens=180) as incremental:
            for event in events:
                with self.subTest(seq=event.seq), SessionEventWorkflow.in_memory(history_cache_tokens=180) as replay:
                    incremental.append(event.type, event.data)
                    replay.append_batch((e.type, e.data) for e in events[:event.seq])
                    actual = incremental.project_context("系统", allow_incomplete_tool_tail=True)
                    expected = replay.project_context("系统", allow_incomplete_tool_tail=True)
                    self.assertEqual(actual.directory, expected.directory)
                    self.assertEqual(actual.request_messages, expected.request_messages)
                    self.assertEqual(actual.plan_messages, expected.plan_messages)
                    self.assertEqual(actual.history, expected.history)
                    self.assertEqual(actual.projected_seqs, expected.projected_seqs)
