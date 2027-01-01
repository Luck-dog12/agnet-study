"""父目录路由与带标记编号的端到端验证。"""

import json
from pathlib import Path
import tempfile
from typing import get_args
import unittest
from unittest.mock import Mock, patch

from app.agent import CodingAgent
from app.config import Settings
from app.observability import Observability
from app.schemas import (
    NormalHostEventData, SessionEventType, ToolCall, ToolMessage, ToolResult, ToolResultEventData,
)
from app.session_directory import HistoryEntry, MAX_SESSION_EVENTS, _TAGS
from app.workflow import SessionEventError, SessionEventWorkflow, tool_result_snapshot
from tests.test_agent import FakeClient, reply
from tests.test_session_cache import notice, query
from tests.test_session_hardening import begin, completed, dispatch


class SessionRouteTests(unittest.TestCase):
    def agent(self, workflow, responses):
        client = FakeClient(responses)
        with patch("app.agent.build_skill_catalog_message", return_value=None):
            agent = CodingAgent(
                client, Settings(api_key="offline"), system_prompt="系统",
                session_workflow=workflow, observability=Mock(spec=Observability),
            )
        self.addCleanup(agent.close)
        return agent, client.completions.requests

    def test_every_committed_event_has_a_route_or_an_outside_marker_before_projection(self):
        self.assertEqual(set(_TAGS), set(get_args(SessionEventType)))
        self.assertEqual(len(_TAGS), len(set(_TAGS.values())))
        self.assertEqual(MAX_SESSION_EVENTS.bit_length(), 20)
        with SessionEventWorkflow.in_memory() as workflow:
            completed(workflow)
            first = workflow._index.snapshot()
            self.assertEqual(first.parents[0].packed, (1 << 20) | 6)
            notice(workflow)
            completed(workflow)
            directory = workflow._index.snapshot()
            self.assertEqual(directory.route(1), range(1, 7))
            self.assertEqual(directory.route(2), range(8, 14))
            self.assertEqual(directory.rows[6].ref, "0:7:7-normal")
            self.assertEqual(directory.resolve("2:9:9-user").turn, 2)
            self.assertIs(first.parents[0], directory.parents[0])
            for event, row in zip(workflow.events, directory.rows, strict=True):
                self.assertEqual(row.seq, event.seq)
                self.assertIs(directory.resolve(row.ref), row)
                if row.turn:
                    self.assertIn(row.seq, directory.route(row.turn))
            with self.assertRaises(ValueError):
                first.resolve("2:9:9-user")
            for bad in (0, 3, -1, True, 1.0, "1"):
                with self.subTest(turn=bad), self.assertRaises(ValueError):
                    directory.route(bad)

    def test_failed_publication_does_not_index_the_unpublished_suffix(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "session"
            with SessionEventWorkflow(storage_directory=directory) as workflow:
                completed(workflow)
                publish = workflow._atomic_publish

                def fail(target, payload, *, seq=0):
                    if seq == 8:
                        raise OSError("simulated disk failure")
                    publish(target, payload, seq=seq)

                with patch.object(workflow, "_atomic_publish", new=fail), self.assertRaises(SessionEventError):
                    workflow.append_batch([
                        ("host/normal", NormalHostEventData(source="cli", message=value))
                        for value in ("可见", "未发布")
                    ])
                snapshot = workflow._index.snapshot()
                self.assertEqual(len(snapshot.rows), 7)
                with self.assertRaises(ValueError):
                    snapshot.resolve("0:8:8-normal")
            with SessionEventWorkflow(storage_directory=directory) as reopened:
                self.assertEqual(reopened._index.snapshot(), snapshot)
                self.assertEqual(completed(reopened), (8, 13))
                self.assertEqual(reopened._index.snapshot().route(2), range(8, 14))

    def test_model_can_read_only_selected_refs_with_tool_call_metadata(self):
        with SessionEventWorkflow.in_memory(history_cache_tokens=0) as workflow:
            requests = [
                reply(calls=[("PRIVATE_ID", "read_file", '{"path":"PRIVATE_PATH"}')], reasoning="PRIVATE_REASON"),
                reply(content="文件检查完成"),
                reply(calls=[("list", "list_session_events", '{"turn":1}')]),
                reply(calls=[("read", "read_session_events", '{"refs":["1:5:5-tooluse","1:6:6-toolresult"]}')]),
                reply(content="已核实"),
            ]
            agent, sent = self.agent(workflow, requests)
            returned = ToolMessage(
                tool_call_id="PRIVATE_ID", result=ToolResult(status="success", output="timeout=30"),
            )
            with patch("app.agent.call_tool", return_value=returned.model_dump_json()):
                agent.run("检查配置")
            agent.run("上次的超时是多少")
            self.assertEqual(sent[2]["tools"], sent[0]["tools"])
            self.assertNotIn("1:5:5-tooluse", str(sent[2]))
            self.assertNotIn("timeout=30", str(sent[2:4]))
            self.assertNotIn("PRIVATE", str(sent[2:]))
            listing = json.loads(sent[3]["messages"][-1]["content"])["output"]
            self.assertEqual([event["seq"] for event in listing["events"]], list(range(1, 12)))
            self.assertEqual([(row["ref"], row["access"]) for row in listing["events"][4:6]], [
                ("1:5:5-tooluse", "metadata"), ("1:6:6-toolresult", "text"),
            ])
            metadata, text = json.loads(sent[4]["messages"][-1]["content"])["output"]["blocks"]
            self.assertEqual((metadata["content"], metadata["details"]["tool_name"]), ("", "read_file"))
            self.assertEqual(metadata["details"]["assistant_seq"], 4)
            self.assertEqual((text["ref"], text["content"]), ("1:6:6-toolresult", "timeout=30"))
            context = workflow.project_context("系统")
            hits = query(context, "search_session_events", query="timeout").output.hits
            self.assertEqual([hit.ref for hit in hits], ["1:6:6-toolresult"])
            self.assertFalse(query(context, "search_session_events", query="PRIVATE").output.hits)

    def test_legacy_grouped_result_reopens_without_becoming_searchable(self):
        legacy = {
            "through_seq": 6, "turn_count": 1, "next_start_seq": None,
            "groups": [{
                "turn": 1, "start_seq": 1, "end_seq": 6, "count": 6, "tool_call_count": 0,
                "status": "completed", "collapsed": True, "events": [],
            }],
        }
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "session"
            with SessionEventWorkflow(storage_directory=path) as workflow:
                completed(workflow)
                call = ToolCall(id="old", name="list_session_events", arguments={})
                turn, _ = begin(workflow, [call])
                dispatch(workflow, turn, call)
                original = ToolResult.model_validate({"status": "success", "output": legacy})
                workflow.append("tool/result", ToolResultEventData(
                    turn_id=turn, step=0, call_id=call.id, result=tool_result_snapshot(original),
                ))
                workflow.recover_incomplete()
                completed(workflow)
                previous = workflow.events
            with SessionEventWorkflow(storage_directory=path) as reopened:
                context = reopened.project_context("系统")
                self.assertEqual(context.events, previous)
                self.assertNotIn("groups", context.directory.cache_text)
                self.assertFalse(query(context, "search_session_events", query="groups").output.hits)
                self.assertEqual(query(context, "read_session_events", refs=["1:4:4-assistant"]).status, "success")
                self.assertEqual(query(context, "read_session_events", refs=["2:12:12-toolresult"]).status, "error")

    def test_bad_references_cannot_return_other_event_bodies_in_a_batch(self):
        with SessionEventWorkflow.in_memory() as workflow:
            completed(workflow)
            completed(workflow)
            notice(workflow)
            context = workflow.project_context("系统")
            for ref in ("1:04:4-assistant", "1:4:4-assistant\n", "1:4:4-assistant "):
                with self.subTest(ref=ref):
                    result = query(context, "read_session_events", refs=["1:2:2-user", ref])
                    self.assertEqual(result.status, "error")
                    self.assertEqual(result.output, "")
            for ref, turn, reason in (
                ("1:4:5-assistant", None, "reference_mismatch"),
                ("2:4:4-assistant", 2, "reference_mismatch"),
                ("1:4:4-user", 1, "reference_mismatch"),
                ("1:3:3-stepstart", 1, "hidden"),
                ("1:5:5-tooluse", 1, "reference_mismatch"),
                ("0:13:13-normal", None, "hidden"),
                ("1:15:15-user", 1, "reference_mismatch"),
                ("1:4:4-unknown", 1, "reference_mismatch"),
                ("0:4:4-assistant", None, "reference_mismatch"),
            ):
                with self.subTest(ref=ref):
                    result = query(context, "read_session_events", refs=["1:2:2-user", ref])
                    self.assertEqual(result.status, "success")
                    self.assertEqual([(b.seq, b.content) for b in result.output.blocks], [(2, "任务")])
                    skip, = result.output.skipped
                    self.assertEqual((skip.index, skip.turn, skip.reason), (1, turn, reason))
                    self.assertNotIn(ref, result.model_dump_json())
                    self.assertNotIn("回答", result.model_dump_json())
                    self.assertEqual(query(context, "read_session_events", refs=[ref]).status, "error")
            for args in ({"turn": 1}, {"seqs": [4]}, {"cursor": "4:1"}):
                result = query(context, "read_session_events", refs=["1:4:4-assistant"], **args)
                self.assertEqual(result.status, "error")
            self.assertEqual(workflow.events, context.events)

    def test_user_turns_respect_summary_watermarks_order_and_paging(self):
        with SessionEventWorkflow.in_memory() as workflow:
            for _ in range(3):
                completed(workflow)
            workflow.append_compaction_summary(summary="仅摘要", replace_start_seq=1, replace_end_seq=6)
            context = workflow.project_context("系统")
            preview = query(context, "list_session_events", turns=[1, 2, 3], through_seq=10).output
            self.assertNotIn("cached_tokens", preview.model_dump())
            self.assertNotIn("cache_budget_tokens", preview.model_dump())
            self.assertEqual([s.user_access for s in preview.turn_access], ["hidden", "open", "unknown_turn"])
            self.assertNotIn("0:19:19-summary", preview.model_dump_json())
            current = query(context, "list_session_events", turn=1, limit=1).output.turn_access[0]
            self.assertEqual((current.access, current.user_access, current.summary_ref),
                             ("summary", "summarized", "0:19:19-summary"))
            page = query(context, "read_session_events", user_turns=[3, 1, 2], max_chars=1).output
            self.assertEqual([(b.turn, b.content, b.next_offset) for b in page.blocks], [(3, "任", 1), (2, "任", 1)])
            skip, = page.skipped
            self.assertEqual((skip.index, skip.turn, skip.reason, skip.summary_ref),
                             (1, 1, "summarized", current.summary_ref))
            self.assertNotIn("仅摘要", page.model_dump_json())
            suffix = query(context, "read_session_events", user_turns=[3], offset=1).output
            self.assertEqual(suffix.blocks[0].content, "务")
            none = query(context, "read_session_events", user_turns=[1, 4]).output
            self.assertEqual(none.blocks, [])
            self.assertEqual([s.reason for s in none.skipped], ["summarized", "unknown_turn"])
            self.assertNotIn("任务", none.model_dump_json())
            for args in ({"user_turns": []}, {"user_turns": [1, 1]}, {"user_turns": [True]},
                         {"user_turns": list(range(1, 10))}, {"user_turns": [1], "turn": 1},
                         {"user_turns": [2, 3], "offset": 1}, {"user_turns": [2], "cursor": "1:0"}):
                self.assertEqual(query(context, "read_session_events", **args).status, "error")
            for args in ({"turns": []}, {"turns": [1, 1]}, {"turns": [1], "seq": 2}, {"turns": [1], "limit": 1}):
                self.assertEqual(query(context, "list_session_events", **args).status, "error")

    def test_summary_redirects_each_covered_route_and_revokes_old_references(self):
        with SessionEventWorkflow.in_memory() as workflow:
            completed(workflow)
            completed(workflow)
            before = workflow.project_context("系统")
            workflow.append_compaction_summary(summary="仅摘要有效", replace_start_seq=1, replace_end_seq=12)
            current = workflow.project_context("系统")
            for turn in (1, 2):
                page = query(current, "list_session_events", turn=turn).output
                self.assertEqual(page.summary_ref, "0:13:13-summary")
                self.assertEqual({row.access for row in page.events}, {"hidden"})
                self.assertEqual([item.seq for item in current.turn_entries(turn)], [13])
            self.assertFalse(query(current, "search_session_events", query="回答").output.hits)
            self.assertEqual(len(query(before, "search_session_events", query="回答").output.hits), 2)
            self.assertEqual(query(current, "read_session_events", refs=["1:4:4-assistant"]).status, "error")
            self.assertIsNone(query(current, "list_session_events", turn=1, through_seq=6).output.summary_ref)
            ref = query(current, "search_session_events", query="摘要").output.hits[0].ref
            self.assertEqual(ref, "0:13:13-summary")
            self.assertEqual(query(current, "read_session_events", refs=[ref]).output.blocks[0].content,
                             "仅摘要有效")
            self.assertEqual(current.directory.cache_text.count(ref), 1)
            workflow.append_compaction_summary(summary="二次更新", replace_start_seq=1, replace_end_seq=12)
            latest = workflow.project_context("系统")
            self.assertEqual(query(latest, "read_session_events", refs=[ref]).status, "error")
            self.assertFalse(query(latest, "search_session_events", query="摘要").output.hits)

    def test_compaction_masks_already_returned_call_metadata_in_interrupted_turn(self):
        with SessionEventWorkflow.in_memory() as workflow:
            read_file = ToolCall(id="f", name="read_file", arguments={"path": "hidden"})
            turn, _ = begin(workflow, [read_file])
            dispatch(workflow, turn, read_file)
            workflow.recover_incomplete()
            completed(workflow)
            call = ToolCall(id="r", name="read_session_events", arguments={"refs": ["1:5:5-tooluse"]})
            result = query(workflow.project_context("系统"), call.name, **call.arguments)
            self.assertEqual(result.status, "success")
            turn, _ = begin(workflow, [call])
            dispatch(workflow, turn, call)
            workflow.append("tool/result", ToolResultEventData(
                turn_id=turn, step=0, call_id=call.id, result=tool_result_snapshot(result),
            ))
            workflow.recover_incomplete()

            def last_status():
                messages = workflow.project_context("系统").request_messages
                return next(m.result.status for m in messages if isinstance(m, ToolMessage))

            self.assertEqual(last_status(), "success")
            workflow.append_compaction_summary(summary="已核对", replace_start_seq=1, replace_end_seq=8)
            self.assertEqual(last_status(), "error")
            self.assertEqual(query(workflow.project_context("系统"), call.name, **call.arguments).status, "error")

    def test_keyword_lookup_rechecks_only_candidates_and_preserves_original_offsets(self):
        with SessionEventWorkflow.in_memory(history_cache_tokens=0) as workflow:
            agent, _ = self.agent(workflow, [reply(content=t) for t in ("无关内容", "ab bc", "前" * 55 + "AbC超时")])
            for _ in range(3):
                agent.run("查找")
            context = workflow.project_context("系统")
            original = HistoryEntry.text
            visited = []

            def trace(entry):
                visited.append(entry.seq)
                return original(entry)

            with patch.object(HistoryEntry, "text", new=trace):
                hits = query(context, "search_session_events", query="abc").output.hits
            self.assertEqual([h.ref for h in hits], ["3:16:16-assistant"])
            self.assertNotIn(4, visited)
            self.assertEqual(hits[0].offset, 7)
            page = query(context, "read_session_events", refs=[hits[0].ref], offset=55, max_chars=3).output
            self.assertEqual((page.blocks[0].content, page.blocks[0].next_offset), ("AbC", 58))
            suffix = query(context, "read_session_events", refs=[hits[0].ref], offset=58).output
            self.assertEqual(suffix.blocks[0].content, "超时")
