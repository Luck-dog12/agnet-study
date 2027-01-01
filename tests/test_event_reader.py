"""缓存策略与模型选择不同编号，共用同一个会话投影和只读接口。"""

import json
import unittest
from unittest.mock import patch

from app.schemas import (
    AssistantMessage, AssistantMessageEventData, AsyncTaskCompletedEventData,
    AsyncTaskStartedEventData, StepEndEventData, StepStartEventData,
    ToolCall, ToolResult, ToolResultEventData, TurnEndEventData,
)
from app.session_directory import SessionEventReader
from app.workflow import SessionEventWorkflow, assistant_message_snapshot, tool_result_snapshot
from tests.test_async_workflow import TASK, TURN, append_until_accepted
from tests.test_session_cache import query
from tests.test_session_hardening import begin, completed, dispatch


def finish_after_tools(workflow, turn):
    workflow.append("step/end", StepEndEventData(turn_id=turn, step=0, kind="completed"))
    workflow.append("step/start", StepStartEventData(turn_id=turn, step=1))
    workflow.append("assistant/message", AssistantMessageEventData(
        turn_id=turn, step=1, stream=(),
        message=assistant_message_snapshot(AssistantMessage(content="已核对")),
    ))
    workflow.append("step/end", StepEndEventData(turn_id=turn, step=1, kind="completed"))
    workflow.append("turn/end", TurnEndEventData(turn_id=turn, kind="completed"))


class EventReaderTests(unittest.TestCase):
    def setUp(self):
        self.workflow = self.enterContext(SessionEventWorkflow.in_memory())

    def test_policy_and_model_select_individual_ids_through_the_same_reader(self):
        workflow = self.workflow
        completed(workflow)
        visited = []
        original = SessionEventReader.read

        def trace(reader, seq, *args, **kwargs):
            visited.append(seq)
            return original(reader, seq, *args, **kwargs)

        self.enterContext(patch.object(SessionEventReader, "read", new=trace))
        # 策略只选回答。若缓存层自行重新展开整轮，就会把用户问题也带上。
        with patch("app.session_directory.select_cache_seqs", return_value=((1, (4,)),)):
            context = workflow.project_context("系统")
        self.assertEqual(visited, [4])
        cached, = json.loads(context.directory.cached[0].text)["blocks"]
        self.assertEqual((cached["ref"], cached["content"]), ("1:4:4-assistant", "回答"))
        self.assertEqual(tuple(context.reader.turn_seqs(1)), (2, 4))

        visited.clear()
        listing = query(context, "list_session_events", turn=1).output
        self.assertFalse(visited, "列举标记不应解码正文")
        refs = [e.ref for e in listing.events if e.access == "text"]
        result = query(context, "read_session_events", refs=refs).output
        self.assertEqual(visited, [2, 4])
        self.assertEqual([b.content for b in result.blocks], ["任务", cached["content"]])
        visited.clear()
        hit, = query(context, "search_session_events", query="回答").output.hits
        self.assertEqual((visited, hit.ref), ([4], cached["ref"]))
        visited.clear()
        query(context, "read_session_events", turn=1)
        self.assertEqual(visited, [2, 4])
        self.assertEqual(context.events, workflow.events)

        visited.clear()
        completed(workflow)
        newer = workflow.project_context("另一份系统提示")
        self.assertEqual(visited, [8, 10])
        self.assertIs(context.directory.cached[0], newer.directory.cached[0])
        with self.assertRaises(ValueError):
            context.reader.read(10)

    def test_invalid_policy_selection_cannot_publish_hidden_or_cross_turn_content(self):
        workflow = self.workflow
        completed(workflow)
        completed(workflow)
        before = workflow.events
        for invalid in (3, 8):
            # 3 是步骤边界，8 是第 2 轮可读正文，均不能当作第 1 轮正文。
            with self.subTest(seq=invalid), patch(
                "app.session_directory.select_cache_seqs", return_value=((1, (2, invalid)),),
            ), self.assertRaises(ValueError):
                workflow.project_context("系统")
        recovered = workflow.project_context("系统")
        self.assertEqual(recovered.directory.cached_turns, (1, 2))
        self.assertEqual(workflow.events, before)

    def test_summary_is_read_by_its_real_number_at_the_replaced_position(self):
        workflow = self.workflow
        for _ in range(3):
            completed(workflow)
        workflow.project_context("系统")
        workflow.append_compaction_summary(summary="两轮摘要", replace_start_seq=1, replace_end_seq=12)
        context = workflow.project_context("系统")
        self.assertEqual(tuple(context.reader.turn_seqs(1)), (19,))
        self.assertEqual(tuple(context.reader.turn_seqs(2)), (19,))
        self.assertEqual(context.reader.read(19).content, "两轮摘要")
        for seq in (True, 0, 1, 2, 4, 7, 10, 20):
            with self.subTest(seq=seq), self.assertRaises(ValueError):
                context.reader.read(seq)
        blocks = [b for item in context.directory.cached for b in json.loads(item.text)["blocks"]]
        self.assertEqual([b["seq"] for b in blocks], [19, 14, 16])
        self.assertEqual([b["content"] for b in blocks], [context.reader.read(b["seq"]).content for b in blocks])

    def test_cache_and_both_read_modes_follow_deferred_message_order(self):
        workflow = self.workflow
        append_until_accepted(workflow)
        workflow.append("async/task/started", AsyncTaskStartedEventData(task_id=TASK))
        workflow.append("step/end", StepEndEventData(turn_id=TURN, step=0, kind="interrupted"))
        workflow.append("turn/end", TurnEndEventData(turn_id=TURN, kind="interrupted"))
        self.assertFalse(workflow.project_context("系统").directory.cached)

        calls = [ToolCall(id=str(i), name="read_file", arguments={"path": "PRIVATE"}) for i in range(2)]
        turn, _ = begin(workflow, calls)
        for i, call in enumerate(calls):
            dispatch(workflow, turn, call)
            workflow.append("tool/result", ToolResultEventData(
                turn_id=turn, step=0, call_id=call.id,
                result=tool_result_snapshot(ToolResult(status="success", output=f"结果{i}")),
            ))
            if i == 0:
                workflow.append("async/task/completed", AsyncTaskCompletedEventData(
                    task_id=TASK, result=tool_result_snapshot(ToolResult(status="success", output="后台结果")),
                ))
        finish_after_tools(workflow, turn)
        before = workflow.events
        context = workflow.project_context("系统")
        cached = json.loads(context.directory.cached[-1].text)["blocks"]
        # 后台结果 17 落盘早于 19，消息投影必须先闭合两条普通工具结果。
        self.assertEqual([b["seq"] for b in cached], [12, 16, 19, 17, 22])
        expected = [(b["ref"], b["content"]) for b in cached]
        page = query(context, "read_session_events", turn=2).output
        self.assertEqual([(b.ref, b.content) for b in page.blocks if b.content], expected)
        refs = [b["ref"] for b in reversed(cached)]
        picked = query(context, "read_session_events", refs=refs).output
        self.assertEqual([(b.ref, b.content) for b in picked.blocks], expected[::-1])
        self.assertNotIn("PRIVATE", context.directory.cache_text + page.model_dump_json())
        self.assertEqual(before, workflow.events)

    def test_empty_tool_result_is_never_advertised_as_readable_text(self):
        workflow = self.workflow
        call = ToolCall(id="empty", name="read_file", arguments={"path": "empty"})
        turn, _ = begin(workflow, [call])
        dispatch(workflow, turn, call)
        workflow.append("tool/result", ToolResultEventData(
            turn_id=turn, step=0, call_id=call.id,
            result=tool_result_snapshot(ToolResult(status="success", output="")),
        ))
        finish_after_tools(workflow, turn)
        context = workflow.project_context("系统")
        row = query(context, "list_session_events", seq=6).output.events[0]
        self.assertEqual(row.access, "hidden")
        self.assertNotIn(row.ref, context.directory.cache_text)
        self.assertEqual(query(context, "read_session_events", refs=[row.ref]).status, "error")
        page = query(context, "read_session_events", turn=1).output
        self.assertEqual([b.content for b in page.blocks if b.seq == 6], [""])

    def test_cache_policy_does_not_grant_or_revoke_model_access(self):
        workflow = self.workflow
        completed(workflow)
        turn, _ = begin(workflow, content="仅供核对的故障记录")
        workflow.append("step/end", StepEndEventData(turn_id=turn, step=0, kind="error"))
        workflow.append("turn/end", TurnEndEventData(turn_id=turn, kind="error"))
        completed(workflow)
        context = workflow.project_context("系统")
        self.assertEqual(context.directory.cached_turns, (1, 3))
        self.assertEqual(query(context, "list_session_events", turns=[2]).output.turn_access[0].user_access, "failed")
        mixed = query(context, "read_session_events", user_turns=[1, 2, 3]).output
        self.assertEqual([block.turn for block in mixed.blocks], [1, 3])
        self.assertEqual([(item.turn, item.reason) for item in mixed.skipped], [(2, "failed")])
        hit, = query(context, "search_session_events", query="故障记录").output.hits
        self.assertEqual(hit.ref, "2:10:10-assistant")
        read = query(context, "read_session_events", refs=[hit.ref]).output
        self.assertEqual(read.blocks[0].content, "仅供核对的故障记录")

        # 摘要覆盖一个可缓存轮和一个故障轮，不可借第 1 轮绕过排除条件。
        workflow.append_compaction_summary(summary="复盘", replace_start_seq=1, replace_end_seq=12)
        updated = workflow.project_context("系统")
        self.assertEqual(updated.directory.cached_turns, (3,))
        self.assertEqual(query(updated, "read_session_events", refs=[hit.ref]).status, "error")
        for turn in (1, 2):
            summary = query(updated, "list_session_events", turn=turn).output.summary_ref
            self.assertEqual(summary, "0:19:19-summary")
            block, = query(updated, "read_session_events", refs=[summary]).output.blocks
            self.assertEqual(block.content, "复盘")
        self.assertEqual(query(context, "read_session_events", refs=[hit.ref]).output, read)

    def test_explicit_lookup_reports_old_restrictions_after_eviction_and_rebuild(self):
        workflow = self.workflow
        for _ in range(3):
            completed(workflow)
        first = workflow.project_context("系统")
        workflow.append_compaction_summary(summary="SUMMARY_PRIVATE", replace_start_seq=1, replace_end_seq=12)
        replaced = workflow.project_context("系统")
        self.assertEqual(query(first, "list_session_events", turns=[1]).output.turn_access[0].user_access, "readable")
        for _ in range(26):
            completed(workflow)
        latest = workflow.project_context("系统")
        for snapshot in (replaced, latest):
            page = query(snapshot, "list_session_events", turns=[1, 2]).output
            self.assertEqual([t.user_access for t in page.turn_access], ["summarized", "summarized"])
            self.assertEqual(page.cached_tokens, snapshot.directory.cached_tokens)
            self.assertNotIn("SUMMARY_PRIVATE", page.model_dump_json())
            self.assertNotIn("1:2:2-user", page.model_dump_json())
            self.assertEqual(query(snapshot, "read_session_events", user_turns=[1]).output.blocks, [])
        self.assertEqual(query(first, "read_session_events", user_turns=[1]).output.blocks[0].content, "任务")
