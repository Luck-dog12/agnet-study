"""单个用户轮内的工具循环检测，只消费已提交的事件。"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from hashlib import sha256
import json

from app.schemas import (
    AssistantMessageEventData,
    AsyncTaskAcceptedEventData,
    AsyncTaskCancelledEventData,
    AsyncTaskCompletedEventData,
    AsyncTaskFailedEventData,
    SessionEvent,
    SessionToolCallSnapshot,
    SessionToolResultSnapshot,
    ToolCall,
    ToolResultEventData,
)


TOOL_REPEAT_LIMIT = 3
DEFAULT_PARALLEL_READS = 4
_Request = tuple[str, bytes]


def _request(call: SessionToolCallSnapshot) -> _Request:
    # 事件快照已有稳定的 JSON 键顺序。令牌续发不改变资源或核验目标。
    arguments = call.arguments_json
    if call.name in {"read_skill_resource", "resolve_recovery"}:
        values = json.loads(arguments)
        values.pop("skill_token", None)
        values.pop("inspection_token", None)
        arguments = json.dumps(values, ensure_ascii=False)
    return call.name, sha256(arguments.encode()).digest()


def _outcome(result: SessionToolResultSnapshot | None) -> bytes | None:
    """错误、拒绝及非零退出统一计失败；成功只比较有意义的输出。"""
    if result is None or result.status != "success":
        return None
    output = json.loads(result.result_json).get("output", "")
    if isinstance(output, dict):
        if output.get("exit_code"):
            return None
        for field in ("skill_token", "inspection_token", "through_seq"):
            output.pop(field, None)
        if "events" in output and "open_turn" in output:
            # 同轮查询会追加自己的记录，仅比较已固定的事件，忽略进行中轮的增长。
            output = [
                (event["ref"], event["access"]) for event in output["events"]
                if output["open_turn"] is None or event["turn"] != output["open_turn"]
            ]
        elif "groups" in output:
            # 兼容旧版分组目录。
            output = [
                (group["turn"], group["start_seq"], group["end_seq"], group["status"])
                for group in output["groups"] if group["status"] != "open"
            ]
    return sha256(json.dumps(output, ensure_ascii=False).encode()).digest()


class ToolLoopGuard:
    """按完成顺序识别重复调用及短周期循环，状态不跨轮复用。"""

    def __init__(self, *, after_seq: int, max_period: int) -> None:
        self._through_seq = after_seq
        self._stopped = False
        self._calls: dict[str, _Request] = {}
        self._tasks: dict[str, _Request] = {}
        self._recent: deque[tuple[_Request, bytes | None]] = deque(
            maxlen=(TOOL_REPEAT_LIMIT - 1) * max_period + 1
        )

    def observe(self, events: tuple[SessionEvent, ...]) -> bool:
        if self._stopped:
            return True
        for event in events[self._through_seq:]:
            self._through_seq = event.seq
            data = event.data
            if isinstance(data, AssistantMessageEventData):
                # 恢复闸门拒绝的调用只有 assistant 请求和 not_started 结果。
                self._calls = {call.id: _request(call) for call in data.message.tool_calls}
            elif isinstance(data, AsyncTaskAcceptedEventData):
                self._tasks[data.task_id] = self._calls[data.call_id]
            elif isinstance(data, ToolResultEventData):
                if data.result.status != "accepted" and self._record(
                    self._calls[data.call_id], data.result
                ):
                    return True
            elif isinstance(data, (
                AsyncTaskCompletedEventData, AsyncTaskFailedEventData, AsyncTaskCancelledEventData,
            )):
                # 上一轮的迟到终态不参与本轮检测。accepted 占位只在此结算一次。
                request = self._tasks.pop(data.task_id, None)
                result = data.result if isinstance(data, AsyncTaskCompletedEventData) else None
                if request is not None and self._record(request, result):
                    return True
        return False

    def read_batch_size(self, calls: Sequence[ToolCall]) -> int:
        """不并发同一个请求，可能触发防循环的调用后先等结果再派发。"""
        seen: set[_Request] = set()
        for index, call in enumerate(calls):
            request = self._calls[call.id]
            if request in seen:
                return index
            seen.add(request)
            if sum(key == request for key, _ in self._recent) >= TOOL_REPEAT_LIMIT - 1:
                return index + 1
        return len(calls)

    def _record(self, request: _Request, result: SessionToolResultSnapshot | None) -> bool:
        self._recent.append((request, _outcome(result)))
        recent = list(self._recent)
        # AAA、ABABA、ABCABCA 都在第三次 A 落盘时停止。两个 A 之间
        # 的调用和结果也必须逐一相同，避免打断仍有进展的交替操作。
        for period in range(1, (len(recent) - 1) // (TOOL_REPEAT_LIMIT - 1) + 1):
            if recent[-1] != recent[-period - 1]:
                continue
            start = -(TOOL_REPEAT_LIMIT - 1) * period - 1
            if recent[start:-period] == recent[start + period:]:
                self._stopped = True
                return True
        return False
