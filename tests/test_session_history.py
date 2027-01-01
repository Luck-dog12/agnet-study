"""长期历史按投影缓存和检索，普通请求保留当前任务的完整工具协议。"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.agent import AgentRequestError, CodingAgent
from app.config import Settings
from app.observability import Observability
from app.schemas import (
    AsyncTaskCompletedEventData, AsyncTaskStartedEventData, AsyncTaskStatusOutput,
    LoadSkillOutput, NormalHostEventData, StepEndEventData,
    ToolCall, ToolMessage, ToolResult, ToolResultEventData, TurnEndEventData,
)
from app.workflow import SessionEventWorkflow, tool_result_snapshot, tool_retry_safety
from tests.test_agent import FakeClient, chunk, final_plan_json, reply
from tests.test_async_workflow import TASK, TURN, append_until_accepted
from tests.test_session_hardening import begin, completed, dispatch
from tool.registry import call_tool


class SessionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.workflow = SessionEventWorkflow.in_memory()
        self.addCleanup(self.workflow.close)

    def agent(self, responses):
        client = FakeClient(responses)
        with patch("app.agent.build_skill_catalog_message", return_value=None):
            agent = CodingAgent(
                client, Settings(api_key="offline"), system_prompt="SYSTEM_PRIVATE",
                session_workflow=self.workflow, observability=Mock(spec=Observability),
            )
        self.addCleanup(agent.close)
        return agent, client.completions.requests

    def invoke(self, name, **arguments):
        before = self.workflow.events
        call = ToolCall(id="history", name=name, arguments=arguments)
        self.assertEqual(tool_retry_safety(call), "safe")
        raw = call_tool(
            call, session_id=self.workflow.session_id,
            session_context=self.workflow.project_context("SYSTEM_PRIVATE"),
        )
        self.assertEqual(before, self.workflow.events)
        return ToolMessage.model_validate_json(raw).result

    def test_zero_budget_on_reopen_preserves_search_and_read_without_automatic_history(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "session"
            self.workflow = SessionEventWorkflow(storage_directory=directory)
            writer, _ = self.agent([
                reply(content="旧版设置 A+B=1", reasoning="HIDDEN_REASONING"),
                reply(content="修改设置 a+b=2"),
            ])
            writer.run("第一次修改")
            writer.run("第二次修改")
            writer.close()
            self.workflow = SessionEventWorkflow(storage_directory=directory, history_cache_tokens=0)
            agent, requests = self.agent([
                reply(calls=[("find", "search_session_events", '{"query":"A+B 设置"}')]),
                reply(calls=[("read", "read_session_events", '{"seqs":[10,4]}')]),
                reply(content="已核对最新版本"),
                reply(content=final_plan_json()),
            ])
            agent.run("查找设置")
            self.assertEqual([m["content"] for m in requests[0]["messages"]], ["SYSTEM_PRIVATE", "查找设置"])
            hits = ToolResult.model_validate_json(requests[1]["messages"][-1]["content"]).output.hits
            self.assertEqual([(h.seq, h.turn) for h in hits], [(10, 2), (4, 1)])
            self.assertEqual(hits[0].snippet, "修改设置 a+b=2")
            loaded = ToolResult.model_validate_json(requests[2]["messages"][-1]["content"]).output
            self.assertEqual([b.content for b in loaded.blocks], ["修改设置 a+b=2", "旧版设置 A+B=1"])
            self.assertNotIn("HIDDEN_REASONING", str(requests))
            self.assertEqual(
                [m["role"] for m in requests[2]["messages"]],
                ["system", "user", "assistant", "tool", "assistant", "tool"],
            )
            agent.plan("新计划")
            self.assertNotIn("tools", requests[3])
            self.assertNotIn("旧版设置", str(requests[3]))
            self.assertNotIn("已核对最新版本", str(requests[3]))
            agent.compact_history(summary="早期设置 A+B 已弃用", replace_start_seq=1, replace_end_seq=6)
            agent.close()
            with SessionEventWorkflow(storage_directory=directory) as reopened:
                self.workflow = reopened
                hits = self.invoke("search_session_events", query="设置 a+b").output.hits
                self.assertEqual([h.type for h in hits], ["assistant/message", "compaction/summary"])
                self.assertEqual((hits[1].turn, hits[1].replace_start_seq, hits[1].replace_end_seq), (1, 1, 6))
                self.assertEqual(hits[1].seq, reopened.events[-1].seq)
                self.assertFalse(self.invoke("search_session_events", query="旧版设置").output.hits)
                for seq in (2, 4, 18, 23):
                    self.assertEqual(self.invoke("read_session_events", seqs=[seq]).status, "error")
                summary = self.invoke("read_session_events", seqs=[hits[1].seq]).output.blocks[0]
                self.assertEqual(summary.content, "早期设置 A+B 已弃用")

    def test_keyword_limit_unicode_offsets_and_read_bounds(self):
        text = "🙂" * 500 + "Key.a[b] 多词" + "尾" * 4500
        agent, _ = self.agent([reply(content=text), reply(content=text)])
        agent.run("测试一")
        agent.run("测试二")
        hits = self.invoke("search_session_events", query="key.A[b] 多词", limit=1).output.hits
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].seq, 10)
        self.assertIn("Key.a[b]", hits[0].snippet)
        self.assertEqual(hits[0].snippet, text[hits[0].offset:hits[0].offset + 240])
        self.assertFalse(self.invoke("search_session_events", query="Key.a[b] 不存在").output.hits)
        first = self.invoke("read_session_events", seqs=[4], max_chars=4096).output.blocks[0]
        self.assertEqual(first.next_offset, 4096)
        last = self.invoke("read_session_events", seqs=[4], offset=first.next_offset).output.blocks[0]
        self.assertIsNone(last.next_offset)
        self.assertEqual(first.content + last.content, text)

    def test_internal_results_arguments_and_raw_data_are_never_searchable(self):
        outputs = [
            "ALLOWED_RESULT",
            LoadSkillOutput(name="sample", description="PRIVATE", content="PRIVATE", resources=[], skill_token="a"*64),
            AsyncTaskStatusOutput(
                task_id="b"*32, state="completed", tool_name="sample", cancellable=False,
                result_json='{"skill_token":"PRIVATE"}',
            ),
        ]
        calls = [
            ToolCall(id=str(index), name="read_file", arguments={"path": "PRIVATE"})
            for index in range(len(outputs))
        ]
        turn, _ = begin(self.workflow, calls)
        for call, output in zip(calls, outputs):
            dispatch(self.workflow, turn, call)
            self.workflow.append("tool/result", ToolResultEventData(
                turn_id=turn, step=0, call_id=call.id,
                result=tool_result_snapshot(ToolResult(status="success", output=output)),
            ))
        self.workflow.append("step/end", StepEndEventData(turn_id=turn, step=0, kind="error"))
        self.workflow.append("turn/end", TurnEndEventData(turn_id=turn, kind="error"))
        self.workflow.append("host/normal", NormalHostEventData(source="host", message="PRIVATE"))
        completed(self.workflow)
        self.assertFalse(self.invoke("search_session_events", query="PRIVATE").output.hits)
        self.assertEqual(self.invoke("read_session_events", seqs=[6]).output.blocks[0].content, "ALLOWED_RESULT")
        for seq in (1, 4, 5, 8, 10, 13):
            self.assertEqual(self.invoke("read_session_events", seqs=[seq]).status, "error")

    def test_failed_request_and_revoked_summary_remain_inaccessible(self):
        def interrupted():
            yield chunk(content="PRIVATE_PARTIAL")
            raise RuntimeError("offline")

        agent, _ = self.agent([interrupted()])
        with self.assertRaises(AgentRequestError):
            agent.run("PRIVATE_FAILED")
        agent.compact_history(summary="PRIVATE_FAILED", replace_start_seq=1, replace_end_seq=6)
        self.assertFalse(self.invoke("search_session_events", query="PRIVATE").output.hits)
        for seq in (2, 4, 7):
            self.assertEqual(self.invoke("read_session_events", seqs=[seq]).status, "error")

    def test_pending_notice_survives_history_cut_and_summary(self):
        call = ToolCall(id="unknown", name="write_file", arguments={"path": "HIDDEN_PATH"})
        turn, _ = begin(self.workflow, [call])
        dispatch(self.workflow, turn, call)
        self.workflow.recover_incomplete()
        self.workflow.append_compaction_summary(
            summary="此前的任务", replace_start_seq=1, replace_end_seq=len(self.workflow.events),
        )
        completed(self.workflow)
        agent, requests = self.agent([reply(content="先核验")])
        agent.run("新任务")
        sent = str(requests[0]["messages"])
        self.assertIn(f"turn_id={turn} step=0 call_id=unknown", sent)
        self.assertNotIn("HIDDEN_PATH", sent)
        self.assertNotIn("此前的任务", sent)

    def test_compaction_invalidates_read_and_search_results_in_interrupted_task(self):
        completed(self.workflow)
        read = ToolCall(id="read", name="read_session_events", arguments={"seqs": [4]})
        result = self.invoke(read.name, **read.arguments)
        turn, _ = begin(self.workflow, [read])
        dispatch(self.workflow, turn, read)
        self.workflow.append("tool/result", ToolResultEventData(
            turn_id=turn, step=0, call_id=read.id, result=tool_result_snapshot(result),
        ))
        self.workflow.recover_incomplete()
        self.workflow.append_compaction_summary(
            summary="旧摘要 HISTORICAL_TEXT", replace_start_seq=1, replace_end_seq=6,
        )
        search = ToolCall(id="search", name="search_session_events", arguments={"query": "旧摘要"})
        result = self.invoke(search.name, **search.arguments)
        turn, _ = begin(self.workflow, [search])
        dispatch(self.workflow, turn, search)
        self.workflow.append("tool/result", ToolResultEventData(
            turn_id=turn, step=0, call_id=search.id, result=tool_result_snapshot(result),
        ))
        self.workflow.recover_incomplete()
        self.workflow.append_compaction_summary(summary="更新摘要", replace_start_seq=1, replace_end_seq=6)
        context = self.workflow.project_context("系统")
        tools = [message for message in context.request_messages if isinstance(message, ToolMessage)]
        self.assertEqual([tool.tool_call_id for tool in tools], ["read", "search"])
        self.assertTrue(all(tool.result.status == "error" for tool in tools))
        self.assertNotIn("HISTORICAL_TEXT", str(context.request_messages))
        self.assertIn("HISTORICAL_TEXT", str(context.messages))

    def test_unbound_cross_session_and_snapshot_rewind_are_rejected(self):
        completed(self.workflow)
        for name, arguments in (
            ("search_session_events", {"query": "回答"}),
            ("read_session_events", {"seqs": [4]}),
        ):
            call = ToolCall(id="query", name=name, arguments=arguments)
            for kwargs in (
                {},
                {"session_id": "0"*32, "session_context": self.workflow.project_context("system")},
            ):
                raw = call_tool(call, **kwargs)
                self.assertEqual(ToolMessage.model_validate_json(raw).result.status, "denied")
            self.assertEqual(self.invoke(name, **arguments, through_seq=4).status, "error")
        mixed = self.invoke("read_session_events", seqs=[4, 1]).output
        self.assertEqual([block.seq for block in mixed.blocks], [4])
        self.assertEqual([(s.index, s.turn, s.reason) for s in mixed.skipped], [(1, 1, "hidden")])
        for arguments in (
            {"seqs": [4, 4]}, {"seqs": [True]}, {"seqs": [2, 4], "offset": 1},
            {"seqs": [2], "offset": 4096}, {"seqs": [4], "max_chars": 4097},
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.invoke("read_session_events", **arguments).status, "error")
        for query in (" ", "词 " * 13, "a" * 257):
            self.assertEqual(self.invoke("search_session_events", query=query).status, "error")

    def test_user_turns_via_sdk_keep_visible_text_and_explain_an_open_turn(self):
        agent, requests = self.agent([
            reply(content="收到"),
            reply(calls=[("access", "list_session_events", '{"turns":[2,1,12]}')]),
            reply(calls=[("read", "read_session_events", '{"user_turns":[2,1,12]}')]),
            reply(content="完成"),
        ])
        agent.run("CLOSED_CODE")
        agent.run("OPEN_CODE")
        tools = requests[1]["tools"]
        directory = next(t["function"]["description"] for t in tools if t["function"]["name"] == "list_session_events")
        self.assertNotIn("2=open", directory)
        self.assertEqual(tools, requests[0]["tools"])
        self.assertNotIn("_CODE", directory)
        preview = ToolResult.model_validate_json(requests[2]["messages"][-1]["content"]).output
        self.assertEqual(preview.events, [])
        self.assertEqual(preview.open_turn, 2)
        self.assertGreater(preview.cached_tokens, 0)
        self.assertEqual([(t.turn, t.user_access) for t in preview.turn_access], [
            (2, "open"), (1, "readable"), (12, "unknown_turn"),
        ])
        self.assertNotIn("_CODE", preview.model_dump_json())
        result = ToolResult.model_validate_json(requests[3]["messages"][-1]["content"])
        self.assertEqual(result.status, "success")
        self.assertEqual([(b.turn, b.content) for b in result.output.blocks], [(1, "CLOSED_CODE")])
        self.assertEqual([(s.index, s.turn, s.reason) for s in result.output.skipped], [
            (0, 2, "open"), (2, 12, "unknown_turn"),
        ])
        self.assertNotIn("OPEN_CODE", result.model_dump_json())
        self.assertEqual(self.invoke("read_session_events", user_turns=[2]).output.blocks[0].content, "OPEN_CODE")

    def test_cache_plus_explicit_lookup_keeps_the_sdk_prefix_and_avoids_nested_history(self):
        self.workflow = self.enterContext(SessionEventWorkflow.in_memory(history_cache_tokens=240))
        agent, requests = self.agent([
            reply(content="ok"), reply(content="ok"),
            reply(calls=[("lookup", "read_session_events", '{"user_turns":[1],"max_chars":12}')]),
            reply(content="found"), reply(content="ok"),
        ])
        for prompt in ("COLD_ID_7350" + "x" * 1024, "WARM_ID_8361", "compare both", "next"):
            agent.run(prompt)
        self.assertEqual(len(requests), 5)
        self.assertTrue(all(request["tools"] == requests[0]["tools"] for request in requests))
        before, after, later = [request["messages"] for request in requests[2:]]
        self.assertEqual([m["role"] for m in before], ["system", "user", "user"])
        self.assertEqual(after[:len(before)], before)
        self.assertNotIn("COLD_ID", str(before))
        self.assertNotIn("through_seq", str(before))
        self.assertEqual(str(after).count("WARM_ID_8361"), 1)
        self.assertEqual(str(after).count("COLD_ID_7350"), 1)
        item, = ToolResult.model_validate_json(after[-1]["content"]).output.blocks
        self.assertEqual((item.turn, item.content, item.next_offset), (1, "COLD_ID_7350", 12))
        self.assertNotIn("COLD_ID", str(later))
        self.assertNotIn("through_seq", str(later))

    def test_turn_read_via_sdk_reopens_without_recursive_results(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "session"
            self.workflow = SessionEventWorkflow(storage_directory=directory)
            agent, requests = self.agent([
                reply(calls=[("HIDDEN_ID", "read_file", '{"path":"HIDDEN_ARGUMENT"}')],
                      reasoning="HIDDEN_THOUGHT"),
                reply(content="第一轮结论"),
                reply(calls=[("query", "read_session_events", '{"turn":1}')]),
                reply(content="第二轮结论"),
            ])
            returned = ToolMessage(
                tool_call_id="HIDDEN_ID", result=ToolResult(status="success", output="读取结果"),
            )
            with patch("app.agent.call_tool", return_value=returned.model_dump_json()):
                agent.run("第一轮请求")
            agent.run("查阅第一轮")
            output = ToolResult.model_validate_json(requests[-1]["messages"][-1]["content"]).output
            self.assertEqual((output.turn, output.start_seq, output.end_seq), (1, 1, 11))
            self.assertIsNone(output.next_cursor)
            self.assertEqual([(b.seq, b.type, b.content) for b in output.blocks], [
                (2, "user/message", "第一轮请求"),
                (4, "assistant/message", ""),
                (5, "tool/call", ""),
                (6, "tool/result", "读取结果"),
                (9, "assistant/message", "第一轮结论"),
            ])
            self.assertEqual(output.blocks[1].details["tool_calls"], 1)
            self.assertEqual([b.ref for b in output.blocks], [
                "1:2:2-user", None, "1:5:5-tooluse", "1:6:6-toolresult", "1:9:9-assistant",
            ])
            self.assertEqual(self.invoke("read_session_events", turn=1).output.blocks[1].ref, "1:4:4-assistant")
            self.assertEqual(output.blocks[2].details["tool_name"], "read_file")
            self.assertEqual(output.blocks[3].details["assistant_seq"], 4)
            self.assertEqual(output.blocks[3].details["call_seq"], 5)
            self.assertNotIn("HIDDEN", output.model_dump_json())
            agent.close()
            with SessionEventWorkflow(storage_directory=directory) as reopened:
                self.workflow = reopened
                replay = self.invoke("read_session_events", turn=2).output
                self.assertNotIn("读取结果", replay.model_dump_json())
                self.assertEqual(replay.blocks[3].details["status"], "success")
                self.assertEqual(replay.blocks[3].content, "")
                self.assertEqual(len(self.invoke("search_session_events", query="读取结果").output.hits), 1)

    def test_turn_read_follows_projection_order_for_interleaved_async_result(self):
        append_until_accepted(self.workflow)
        self.workflow.append("async/task/started", AsyncTaskStartedEventData(task_id=TASK))
        self.workflow.append("step/end", StepEndEventData(turn_id=TURN, step=0, kind="interrupted"))
        self.workflow.append("turn/end", TurnEndEventData(turn_id=TURN, kind="interrupted"))
        self.assertEqual(self.invoke("read_session_events", turn=1).status, "error")
        calls = [ToolCall(id=str(index), name="read_file", arguments={}) for index in range(2)]
        turn, _ = begin(self.workflow, calls)
        for index, call in enumerate(calls):
            dispatch(self.workflow, turn, call)
            self.workflow.append("tool/result", ToolResultEventData(
                turn_id=turn, step=0, call_id=call.id,
                result=tool_result_snapshot(ToolResult(status="success", output=f"结果{index}")),
            ))
            if index == 0:
                self.workflow.append("async/task/completed", AsyncTaskCompletedEventData(
                    task_id=TASK,
                    result=tool_result_snapshot(ToolResult(status="success", output="后台结果")),
                ))
        self.workflow.append("step/end", StepEndEventData(turn_id=turn, step=0, kind="error"))
        self.workflow.append("turn/end", TurnEndEventData(turn_id=turn, kind="error"))
        blocks = self.invoke("read_session_events", turn=2).output.blocks
        self.assertEqual([b.seq for b in blocks], [12, 14, 15, 16, 18, 19, 17])
        self.assertEqual([b.details["call_index"] for b in blocks[2:6]], [0, 0, 1, 1])
        self.assertEqual(blocks[-1].details["call_seq"], 5)
        self.assertEqual(blocks[-1].content, "后台结果")

    def test_turn_pagination_continues_within_content_and_across_metadata(self):
        calls = [ToolCall(id=str(i), name="grep", arguments={}) for i in range(12)]
        turn, _ = begin(self.workflow, calls)
        for call in calls:
            dispatch(self.workflow, turn, call)
            self.workflow.append("tool/result", ToolResultEventData(
                turn_id=turn, step=0, call_id=call.id,
                result=tool_result_snapshot(ToolResult(status="denied", error="HIDDEN_REASON")),
            ))
        self.workflow.append("step/end", StepEndEventData(turn_id=turn, step=0, kind="error"))
        self.workflow.append("turn/end", TurnEndEventData(turn_id=turn, kind="error"))
        first = self.invoke("read_session_events", turn=1).output
        self.assertEqual(len(first.blocks), 24)
        last = self.invoke("read_session_events", turn=1, cursor=first.next_cursor).output
        self.assertIsNone(last.next_cursor)
        all_blocks = first.blocks + last.blocks
        self.assertEqual([b.seq for b in all_blocks], [2, *range(4, 29)])
        self.assertNotIn("HIDDEN_REASON", str(all_blocks))
        self.assertEqual(all_blocks[-1].details["status"], "denied")

        text = "前🙂中后" * 4750
        agent, _ = self.agent([reply(content=text)])
        agent.run("读取长文本")
        cursor = None
        parts = []
        for _ in range(3):
            page = self.invoke("read_session_events", turn=2, cursor=cursor).output
            if page.next_cursor is not None:
                self.assertEqual(sum(len(b.content) for b in page.blocks), 8192)
            for block in page.blocks:
                if block.type == "assistant/message":
                    self.assertEqual(block.offset, len("".join(parts)))
                    parts.append(block.content)
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertIsNone(cursor)
        self.assertEqual("".join(parts), text)

    def test_every_covered_turn_resolves_to_summary_and_stale_pages_are_masked(self):
        completed(self.workflow)
        completed(self.workflow)
        old = self.invoke("read_session_events", turn=2, max_chars=1)
        call = ToolCall(id="turn-read", name="read_session_events", arguments={"turn": 2, "max_chars": 1})
        turn, _ = begin(self.workflow, [call])
        dispatch(self.workflow, turn, call)
        self.workflow.append("tool/result", ToolResultEventData(
            turn_id=turn, step=0, call_id=call.id, result=tool_result_snapshot(old),
        ))
        self.workflow.recover_incomplete()
        summary = self.workflow.append_compaction_summary(
            summary="前两轮摘要", replace_start_seq=1, replace_end_seq=12,
        )
        projected = self.workflow.project_context("系统").request_messages
        masked = next(m for m in projected if isinstance(m, ToolMessage))
        self.assertEqual((masked.tool_call_id, masked.result.status), ("turn-read", "error"))
        for turn in (1, 2):
            output = self.invoke("read_session_events", turn=turn).output
            self.assertEqual([b.seq for b in output.blocks], [summary.seq])
            self.assertEqual(output.blocks[0].content, "前两轮摘要")
            self.assertEqual((output.blocks[0].replace_start_seq, output.blocks[0].replace_end_seq), (1, 12))
        stale = self.invoke("read_session_events", turn=2, cursor=old.output.next_cursor)
        self.assertEqual(stale.status, "error")

    def test_turn_selector_and_cursor_require_an_eligible_turn(self):
        completed(self.workflow)
        begin(self.workflow, content="尚未结束")
        for arguments in (
            {}, {"turn": 0}, {"turn": True}, {"turn": 2}, {"turn": 3},
            {"turn": 1, "seqs": [4]}, {"turn": 1, "offset": 1},
            {"seqs": [4], "cursor": "4:1"}, {"turn": 1, "cursor": "1:0"},
            {"turn": 1, "cursor": "4:99"}, {"turn": 1, "cursor": "8:0"},
            {"turn": 1, "through_seq": 6}, {"turn": 1, "cursor": "invalid"},
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.invoke("read_session_events", **arguments).status, "error")
