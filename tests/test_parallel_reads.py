"""普通只读工具并发的离线验收，使用同步原语验证重叠和边界。"""

import json
from pathlib import Path
import tempfile
from threading import Barrier, Event, Lock, Thread, get_ident
import unittest
from unittest.mock import Mock, patch

from app.agent import AgentLoopLimitError, AgentProtocolError, AgentSessionError, CodingAgent
from app.config import Settings
from app.daemon_executor import DaemonExecutor
from app.observability import Observability
from app.schemas import ToolCall, ToolMessage, ToolResult
from app.workflow import SessionEventError, SessionEventWorkflow
from tests.test_agent import FakeClient, reply
from tests.test_agent_execution_runtime import _remote_runtime
from tool.registry import TOOLSCHEMAS, call_tool, is_parallel_read_tool


def read(call_id, path=None):
    return (call_id, "read_file", json.dumps({"path": path or call_id + ".txt"}))


def success(call_id, value):
    return ToolMessage(
        tool_call_id=call_id, result=ToolResult(status="success", output=value),
    ).model_dump_json()


class ParallelReadTests(unittest.TestCase):
    def agent(self, calls, *, session=None, prior=(), **kwargs):
        client = FakeClient([*prior, reply(calls=calls), reply(content="完成")])
        with patch("app.agent.build_skill_catalog_message", return_value=None):
            agent = CodingAgent(
                client, Settings(api_key="offline"), system_prompt="Test agent",
                session_workflow=session or SessionEventWorkflow.in_memory(),
                observability=Mock(spec=Observability), **kwargs,
            )
        self.addCleanup(agent.close)
        return agent, client.completions.requests

    def test_local_reads_overlap_but_keep_permissions_order_and_replay(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project = directory / "project"
        project.mkdir()
        (project / "a.txt").write_text("needle", encoding="utf-8")
        (project / ".env").write_text("DO_NOT_RETURN", encoding="utf-8")
        session_path = directory / "session"
        calls = [
            read("a"), ("b", "list_files", "{}"),
            ("c", "grep", '{"pattern":"needle"}'), read("d", ".env"),
        ]
        agent, requests = self.agent(calls, session=SessionEventWorkflow(storage_directory=session_path))
        self.assertEqual(agent.max_parallel_reads, 4)
        together = Barrier(4, timeout=5)
        last_finished = Event()
        finished = []

        def execute(call, **kwargs):
            self.assertTrue(any(
                e.type == "tool/call" and e.data.call.id == call.id for e in agent.session_events
            ))
            together.wait()
            if call.id == "a":
                self.assertTrue(last_finished.wait(5))
            result = call_tool(call, **kwargs)
            finished.append(call.id)
            if call.id == "d":
                last_finished.set()
            return result

        with patch("tool.file_access._PROJECT_ROOT", project), patch("app.agent.call_tool", new=execute):
            self.assertEqual(agent.run("检查项目"), "完成")
        self.assertLess(finished.index("d"), finished.index("a"))
        messages = requests[1]["messages"][-4:]
        self.assertEqual([m["tool_call_id"] for m in messages], list("abcd"))
        results = [json.loads(m["content"]) for m in messages]
        self.assertEqual([r["status"] for r in results], ["success"] * 3 + ["denied"])
        self.assertEqual(results[0]["output"]["content"], "needle")
        self.assertEqual(results[2]["output"]["count"], 1)
        self.assertNotIn("DO_NOT_RETURN", str(messages))
        agent.close()
        with SessionEventWorkflow(storage_directory=session_path) as reopened:
            events = reopened.events
            self.assertEqual([e.seq for e in events], list(range(1, len(events) + 1)))
            self.assertEqual([e.data.call.id for e in events if e.type == "tool/call"], list("abcd"))
            self.assertEqual([e.data.call_id for e in events if e.type == "tool/result"], list("abcd"))
            history = reopened.project_context("system").messages
            self.assertEqual([m.tool_call_id for m in history if m.role == "tool"], list("abcd"))

    def test_one_history_snapshot_across_three_concurrent_queries(self):
        agent, requests = self.agent([
            ("index", "list_session_events", "{}"),
            ("search", "search_session_events", '{"query":"原文"}'),
            ("turn", "read_session_events", '{"refs":["1:4:4-assistant"]}'),
        ], prior=[reply(content="第一轮原文")])
        agent.run("第一轮")
        together = Barrier(3, timeout=5)

        def execute(call, **kwargs):
            together.wait()
            return call_tool(call, **kwargs)

        with patch("app.agent.call_tool", new=execute):
            agent.run("查历史")
        outputs = [json.loads(m["content"])["output"] for m in requests[-1]["messages"][-3:]]
        self.assertEqual([o["through_seq"] for o in outputs], [9, 9, 9])
        self.assertFalse(any(row["type"] == "tool/call" for row in outputs[0]["events"]))
        self.assertEqual(outputs[1]["hits"][0]["seq"], 4)
        self.assertEqual(outputs[1]["hits"][0]["ref"], "1:4:4-assistant")
        self.assertEqual(outputs[2]["blocks"][0]["ref"], outputs[1]["hits"][0]["ref"])
        self.assertEqual(outputs[2]["blocks"][-1]["content"], "第一轮原文")

    def test_width_limit_and_write_separate_the_read_groups(self):
        calls = [read(c) for c in "abcd"] + [
            ("write", "write_file", '{"path":"a.txt","content":"updated"}'),
            ("e", "web_search", '{"query":"example"}'),
            ("f", "web_fetch", '{"url":"https://example.com"}'),
        ]
        agent, requests = self.agent(calls, max_parallel_reads=2)
        together = Barrier(2, timeout=5)
        lock = Lock()
        active = set()
        done = set()
        main_thread = get_ident()

        def execute(call, **kwargs):
            if call.id == "write":
                self.assertEqual(get_ident(), main_thread)
                self.assertEqual(done, set("abcd"))
                self.assertFalse(active)
                done.add("write")
            else:
                with lock:
                    self.assertEqual("write" in done, call.id in "ef")
                    active.add(call.id)
                    self.assertLessEqual(len(active), 2)
                together.wait()
                with lock:
                    active.remove(call.id)
                    done.add(call.id)
            return success(call.id, call.id)

        with patch("app.agent.call_tool", new=execute):
            agent.run("先读再写")
        self.assertEqual([m["tool_call_id"] for m in requests[1]["messages"][-7:]],
                         [call[0] for call in calls])

    def test_bad_correlation_keeps_other_dispatched_work_and_skips_the_tail(self):
        agent, requests = self.agent([read(c) for c in "abc"], max_parallel_reads=2)
        together = Barrier(2, timeout=5)

        def execute(call, **kwargs):
            together.wait()
            return success("unrelated" if call.id == "a" else call.id, call.id)

        with patch("app.agent.call_tool", new=execute), self.assertRaises(AgentProtocolError):
            agent.run("处理故障")
        self.assertEqual(len(requests), 1)
        results = [e.data for e in agent.session_events if e.type == "tool/result"]
        self.assertEqual([(r.call_id, r.recovery_status) for r in results], [
            ("a", "outcome_unknown"), ("b", "recorded"), ("c", "not_started"),
        ])
        self.assertEqual(results[1].result.status, "success")
        self.assertEqual(agent.session_events[-1].data.kind, "error")
        self.assertFalse(agent.pending_recovery())

    def test_loop_limit_stops_before_dispatching_next_read(self):
        for pattern in ("aaax", "ababax", "abcabcax"):
            with self.subTest(pattern=pattern):
                agent, _ = self.agent([read(str(i), path) for i, path in enumerate(pattern)])
                executed = []

                def execute(call, **kwargs):
                    executed.append(call.arguments["path"])
                    return success(call.id, "unchanged")

                with patch("app.agent.call_tool", new=execute), self.assertRaises(AgentLoopLimitError):
                    agent.run("重复读取")
                self.assertCountEqual(executed, pattern[:-1])
                self.assertEqual(agent.session_events[-3].data.recovery_status, "not_started")

    def test_failed_call_checkpoint_prevents_read_execution(self):
        workflow = SessionEventWorkflow.in_memory()
        agent, _ = self.agent([read("a"), read("b")], session=workflow)
        append = workflow.append_batch

        def checkpoint(pending):
            items = tuple(pending)
            if any(kind == "tool/call" for kind, _ in items):
                raise SessionEventError("failed checkpoint")
            return append(items)

        with patch.object(workflow, "append_batch", side_effect=checkpoint), \
                patch("app.agent.call_tool") as run, self.assertRaises(AgentSessionError):
            agent.run("读取")
        run.assert_not_called()

    def test_worker_creation_failure_never_replays_and_preserves_first_result(self):
        agent, requests = self.agent([read(c) for c in "abc"], max_parallel_reads=2)
        submit = DaemonExecutor.submit

        def limited(executor, function, call):
            if call.id == "b":
                raise RuntimeError("PRIVATE worker failure")
            return submit(executor, function, call)

        with patch.object(DaemonExecutor, "submit", new=limited), \
                patch("app.agent.call_tool", return_value=success("a", "ok")) as run, \
                self.assertRaises(AgentProtocolError) as caught:
            agent.run("启动失败")
        self.assertNotIn("PRIVATE", str(caught.exception))
        run.assert_called_once()
        self.assertEqual(len(requests), 1)
        results = [e.data for e in agent.session_events if e.type == "tool/result"]
        self.assertEqual([r.recovery_status for r in results], ["recorded", "outcome_unknown", "not_started"])
        self.assertEqual(results[0].result.status, "success")
        self.assertFalse(agent.pending_recovery())

    def test_interrupted_result_persistence_preserves_prefix_and_does_not_launch_write(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / "session"
        workflow = SessionEventWorkflow(storage_directory=directory)
        agent, requests = self.agent([
            read("a"), read("b"), ("write", "write_file", '{"path":"a.txt","content":"never"}'),
        ], session=workflow)
        publish = workflow._atomic_publish

        def fail_second_result(target, payload, *, seq=0):
            event = json.loads(payload)
            if event["type"] == "tool/result" and event["data"]["call_id"] == "b":
                raise OSError("simulated disk error")
            publish(target, payload, seq=seq)

        with patch.object(workflow, "_atomic_publish", new=fail_second_result), \
                patch("app.agent.call_tool", side_effect=lambda call, **kw: success(call.id, "ok")) as run, \
                self.assertRaises(AgentSessionError):
            agent.run("读后再写")
        self.assertEqual(len(requests), 1)
        self.assertCountEqual([c.args[0].id for c in run.call_args_list], ["a", "b"])
        agent.close()
        with SessionEventWorkflow(storage_directory=directory) as reopened:
            results = [e.data for e in reopened.events if e.type == "tool/result"]
            self.assertEqual([(r.call_id, r.recovery_status) for r in results], [
                ("a", "recorded"), ("b", "outcome_unknown"), ("write", "not_started"),
            ])
            self.assertFalse(reopened.unresolved_external_calls())

    def test_only_known_stateless_queries_can_run_together(self):
        shared = {
            "get_async_task", "web_search", "web_fetch",
            "list_session_events", "read_session_events", "search_session_events",
        }
        calls = [ToolCall(id="one", name=t["function"]["name"], arguments={}) for t in TOOLSCHEMAS]
        calls.append(ToolCall(id="unknown", name="unregistered", arguments={}))
        for backend in ("local", "aliyun-sandbox"):
            enabled = {c.name for c in calls if is_parallel_read_tool(c, backend_name=backend)}
            expected = shared | {"read_file", "list_files", "grep"} if backend == "local" else shared
            self.assertEqual(enabled, expected)

    def test_background_terminal_during_reads_follows_all_tool_messages(self):
        agent, requests = self.agent([
            ("compute", "code_interpreter", '{"code":"1+1"}'), read("a"), read("b"),
        ])
        together = Barrier(3, timeout=5)

        def compute(*args, **kwargs):
            together.wait()
            return ToolResult(status="success", output="BACKGROUND_VALUE")

        def read_while_running(call, **kwargs):
            together.wait()
            task = agent.list_async_tasks()[0]
            if task.status.value == "running":
                agent._tasks.wait_for_change(
                    agent._session.session_id, ((task.task_id, task.status),), timeout=5,
                )
            return success(call.id, call.id)

        with patch("tool.registry._execute", new=compute), patch("app.agent.call_tool", new=read_while_running):
            self.assertEqual(agent.run("同时计算并查找"), "完成")
        messages = requests[-1]["messages"][-4:]
        self.assertEqual([m.get("tool_call_id") for m in messages], ["compute", "a", "b", None])
        self.assertEqual(json.loads(messages[0]["content"])["status"], "accepted")
        self.assertIn("BACKGROUND_VALUE", messages[-1]["content"])
        self.assertEqual(len(requests), 2)

    def test_emergency_close_does_not_wait_for_or_publish_late_reads(self):
        agent, requests = self.agent([read(c) for c in "abcd"], max_parallel_reads=2)
        together = Barrier(3, timeout=5)
        release = Event()
        finished = [Event(), Event()]
        errors = []

        def blocked(call, **kwargs):
            together.wait()
            release.wait(5)
            finished["ab".index(call.id)].set()
            return success(call.id, "late")

        def run():
            try:
                agent.run("读取时退出")
            except Exception as exc:
                errors.append(exc)

        worker = Thread(target=run, daemon=True)
        with patch("app.agent.call_tool", new=blocked):
            worker.start()
            try:
                together.wait()
                agent.close(wait=False)
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], AgentSessionError)
            finally:
                release.set()
                worker.join(5)
        self.assertTrue(all(event.wait(2) for event in finished))
        self.assertEqual(len(requests), 1)
        self.assertEqual([e.data.call.id for e in agent.session_events if e.type == "tool/call"], ["a", "b"])
        self.assertFalse(any(e.type == "tool/result" for e in agent.session_events))

    def test_serial_setting_and_remote_workspace_preserve_call_result_pairs(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                session = SessionEventWorkflow.in_memory(
                    execution_backend_name="aliyun-sandbox" if remote else "local",
                )
                runtime = _remote_runtime(session.session_id)[0] if remote else None
                agent, _ = self.agent(
                    [read("a"), read("b")], session=session, execution_runtime=runtime,
                    max_parallel_reads=4 if remote else 1,
                )
                with patch("app.agent.call_tool", side_effect=lambda call, **kw: success(call.id, "ok")):
                    agent.run("按序读取")
                self.assertEqual(
                    [e.type for e in agent.session_events if e.type.startswith("tool/")],
                    ["tool/call", "tool/result"] * 2,
                )

    def test_parallel_limit_is_a_bounded_integer(self):
        for invalid in (True, False, 0, -1, 33, 1.5, None, "2"):
            with self.subTest(limit=invalid), self.assertRaises((ValueError, TypeError)):
                self.agent([], max_parallel_reads=invalid)
