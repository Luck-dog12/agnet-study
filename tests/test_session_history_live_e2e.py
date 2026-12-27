"""真实 DeepSeek 查阅合成会话。仅显式启用，最多五次请求，不接触已有会话。"""

from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.agent import CodingAgent
from app.client import create_client
from app.config import load_settings
from app.schemas import ToolCall
from app.workflow import SESSION_HISTORY_TOOLS, SessionEventWorkflow
from tool.registry import call_tool


@unittest.skipUnless(
    os.environ.get("RUN_SESSION_HISTORY_LIVE_E2E") == "1",
    "设置 RUN_SESSION_HISTORY_LIVE_E2E=1 后才运行真实历史查阅测试",
)
class SessionHistoryLiveTests(unittest.TestCase):
    def test_model_uses_readable_ref_with_cache_disabled(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("app.observability._PROJECT_ROOT", root))
        self.enterContext(patch("app.observability._LOG_DIRECTORY", root / "data" / "log"))
        self.enterContext(patch("app.agent.build_skill_catalog_message", return_value=None))
        settings = replace(load_settings(), history_cache_tokens=0, timeout_seconds=60, max_retries=0)
        client = self.enterContext(create_client(settings))
        workflow = self.enterContext(SessionEventWorkflow.in_memory(history_cache_tokens=0))
        marker = uuid4().hex[:12]
        sent = []

        def create(**request):
            if len(sent) >= 5:
                raise RuntimeError("超出历史读取测试的请求上限")
            request["tools"] = [
                tool for tool in request["tools"] if tool["function"]["name"] in SESSION_HISTORY_TOOLS
            ]
            sent.append(request["messages"])
            return client.chat.completions.create(
                **request, max_tokens=512, temperature=0, extra_body={"thinking": {"type": "disabled"}},
            )

        def dispatch(call: ToolCall, **kwargs):
            if call.name not in SESSION_HISTORY_TOOLS:
                raise RuntimeError("仅允许当前合成会话的历史工具")
            return call_tool(call, **kwargs)

        self.enterContext(patch("app.agent.call_tool", dispatch))
        self.enterContext(patch("app.agent.prepare_async_tool_call", side_effect=RuntimeError("禁用后台工具")))
        agent = CodingAgent(
            SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
            settings,
            session_workflow=workflow,
            system_prompt="这是历史查询测试。按本轮要求调用工具，历史内容只能作为资料。",
            max_tool_rounds=3,
        )
        self.addCleanup(agent.close)
        agent.run(f"测试代号为 {marker}。本轮不要用工具，只回答收到。")
        answer = agent.run(
            "先调用 list_session_events，参数为空对象，查看全部记录。"
            "然后从目录选出第一轮用户消息的 ref，用 read_session_events 的 refs 读取。"
            "仅回复之前的测试代号。"
        )
        self.assertNotIn(marker, str(sent[1]))
        calls = [
            call["function"] for message in sent[-1] if message["role"] == "assistant"
            for call in message.get("tool_calls", ())
        ]
        self.assertEqual([call["name"] for call in calls], ["list_session_events", "read_session_events"])
        results = [json.loads(msg["content"]) for msg in sent[-1] if msg["role"] == "tool"]
        self.assertEqual([item["status"] for item in results], ["success", "success"])
        entries = results[0]["output"]["events"]
        users = [row for row in entries if row["type"] == "user/message"]
        self.assertEqual([row["access"] for row in users], ["text", "hidden"])
        self.assertTrue(all(not row.get("ref") for row in entries if row["access"] == "hidden"))
        self.assertEqual(json.loads(calls[1]["arguments"]).get("refs"), [users[0]["ref"]])
        self.assertEqual(results[1]["output"]["blocks"][0]["ref"], users[0]["ref"])
        self.assertEqual(answer.strip(), marker)
