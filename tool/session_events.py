"""当前会话的只读目录与历史工具。正文仅取自同一次消息投影允许查阅的历史。"""

from collections import deque
from collections.abc import Iterator, Set
from dataclasses import dataclass
import re

from app.schemas import (
    AssistantMessageEventData,
    AsyncTaskAcceptedEventData,
    CompactionSummaryEventData,
    HistoryBlock,
    HistoryHit,
    ListSessionEventsArguments,
    ListSessionEventsOutput,
    ReadSessionEventsArguments,
    ReadSessionEventsOutput,
    ReadSessionTurnOutput,
    RecoveryResolutionEventData,
    SearchSessionEventsArguments,
    SearchSessionEventsOutput,
    SessionEvent,
    SessionEventBlock,
    SessionEventGroup,
    ToolCallEventData,
    ToolResultEventData,
    TurnHistoryBlock,
    UserMessageEventData,
)
from app.workflow import HistoryEntry, SessionContext


_INLINE_EVENTS = 24
_DESCRIPTION_BUDGET = 640


@dataclass(frozen=True, slots=True)
class _Span:
    turn: int | None
    start: int
    end: int
    status: str
    tool_call_count: int = 0

    @property
    def count(self) -> int:
        return self.end - self.start + 1


def _spans(events: tuple[SessionEvent, ...]) -> Iterator[_Span]:
    """按发生时的轮边界分组。恢复结论、后台任务可能指向更早的调用。"""
    turn = 0
    start = None
    tool_call_count = 0
    for event in events:
        if event.type == "turn/start":
            turn += 1
            start = event.seq
            tool_call_count = 0
        elif event.type == "tool/call":
            tool_call_count += 1
        elif event.type == "turn/end":
            yield _Span(turn, start, event.seq, event.data.kind, tool_call_count)
            start = None
        elif start is None:
            yield _Span(None, event.seq, event.seq, "outside_turn")
    if start is not None:
        yield _Span(turn, start, len(events), "open", tool_call_count)


def session_directory_description(events: tuple[SessionEvent, ...]) -> str:
    """给 SDK 的动态说明只拼接数字和固定枚举，控制长度，优先展示最近的轮。"""
    recent = deque(_spans(events), maxlen=12)
    header = f"本次目录 through_seq={len(events)}"
    lines = []
    remaining = _DESCRIPTION_BUDGET - len(header) - 48
    omitted_end = len(events)
    for span in reversed(recent):
        if span.turn is None:
            label = f"轮外 {span.start}={events[span.start - 1].type}"
        else:
            label = (
                f"第{span.turn}轮[{span.start}-{span.end}，{span.count}条，"
                f"工具调用{span.tool_call_count}次，{span.status}]"
            )
            if len(events) <= _INLINE_EVENTS:
                children = " ".join(
                    f"{event.seq}={event.type}" for event in events[span.start - 1:span.end]
                )
                label += " " + children if len(label) + len(children) + 2 <= remaining else "（折叠）"
            else:
                label += "（折叠）"
        if len(label) + 1 > remaining:
            break
        lines.append(label)
        remaining -= len(label) + 1
        omitted_end = span.start - 1
    if omitted_end:
        header += f"，前缀 1-{omitted_end} 已折叠，用 {{}} 分页查看"
    return "\n".join([header, *reversed(lines)])


def _blocks(
    events: tuple[SessionEvent, ...],
    selected: set[int],
    tool_names: Set[str],
) -> dict[int, SessionEventBlock]:
    """仅引用原始编号。不要复制参数、调用 ID、推理流或嵌套工具结果。"""
    if not selected:
        return {}
    calls: dict[tuple[str, int, str], int] = {}
    accepted: dict[str, tuple[int, int]] = {}
    requested = {}
    blocks = {}
    for event in events:
        data = event.data
        if isinstance(data, AssistantMessageEventData):
            requested = {
                call.id: (event.seq, index, call.name)
                for index, call in enumerate(data.message.tool_calls)
            }
        elif isinstance(data, ToolCallEventData):
            calls[data.turn_id, data.step, data.call.id] = event.seq
        elif isinstance(data, AsyncTaskAcceptedEventData):
            accepted[data.task_id] = event.seq, calls[data.turn_id, data.step, data.call_id]
        if event.seq not in selected:
            continue
        details: dict[str, int | str] = {}
        if hasattr(data, "step"):
            details["step"] = data.step
        if hasattr(data, "kind"):
            details["status"] = data.kind
        if isinstance(data, UserMessageEventData):
            details["characters"] = len(data.message.content)
        elif isinstance(data, AssistantMessageEventData):
            details["characters"] = len(data.message.content or "")
            details["tool_calls"] = len(data.message.tool_calls)
        elif isinstance(data, CompactionSummaryEventData):
            details["replace_start_seq"] = data.replace_start_seq
            details["replace_end_seq"] = data.replace_end_seq
        elif isinstance(data, ToolResultEventData):
            details["status"] = data.result.status
            details["recovery_status"] = data.recovery_status
        elif isinstance(data, RecoveryResolutionEventData):
            details["status"] = data.resolution
        if isinstance(data, (ToolCallEventData, ToolResultEventData)):
            call_id = data.call.id if isinstance(data, ToolCallEventData) else data.call_id
            assistant_seq, index, name = requested[call_id]
            details.update(assistant_seq=assistant_seq, call_index=index)
            if name in tool_names:
                details["tool_name"] = name
        if isinstance(data, (ToolResultEventData, RecoveryResolutionEventData, AsyncTaskAcceptedEventData)):
            call_seq = calls.get((data.turn_id, data.step, data.call_id))
            if call_seq is not None:
                details["call_seq"] = call_seq
        elif hasattr(data, "task_id"):
            details["accepted_seq"], details["call_seq"] = accepted[data.task_id]
        blocks[event.seq] = SessionEventBlock(seq=event.seq, type=event.type, details=details)
    return blocks


def list_session_events(
    arguments: ListSessionEventsArguments,
    events: tuple[SessionEvent, ...],
    tool_names: Set[str],
) -> ListSessionEventsOutput:
    """翻页固定在请求时指定的连续前缀，避免工具调用自己不断延长尾页。"""
    if arguments.through_seq is not None:
        if arguments.through_seq > len(events):
            raise ValueError("快照上界超出会话")
        events = events[:arguments.through_seq]
    turn_count = 0
    page: list[tuple[_Span, range]] = []
    next_start_seq = None
    for span in _spans(events):
        if span.turn is not None:
            turn_count = span.turn
        if arguments.seq is not None:
            if span.start <= arguments.seq <= span.end:
                page.append((span, range(arguments.seq, arguments.seq + 1)))
        elif arguments.turn is not None:
            if span.turn != arguments.turn:
                continue
            start = arguments.start_seq or span.start
            if not span.start <= start <= span.end:
                raise ValueError("页起点不在指定轮内")
            stop = min(start + arguments.limit, span.end + 1)
            page.append((span, range(start, stop)))
            if stop <= span.end:
                next_start_seq = stop
        else:
            if span.end < (arguments.start_seq or 1):
                continue
            if span.start < (arguments.start_seq or 1):
                raise ValueError("目录起点必须是节点起点")
            if len(page) == arguments.limit:
                if next_start_seq is None:
                    next_start_seq = span.start
                continue
            folded = span.turn is not None and len(events) > _INLINE_EVENTS
            page.append((span, range(0) if folded else range(span.start, span.end + 1)))
    if not page and (arguments.seq or arguments.turn or arguments.start_seq):
        raise ValueError("请求的轮次或事件不存在")

    selected = {seq for _, numbers in page for seq in numbers}
    blocks = _blocks(events, selected, tool_names)
    groups = [
        SessionEventGroup(
            turn=span.turn,
            start_seq=span.start,
            end_seq=span.end,
            count=span.count,
            tool_call_count=span.tool_call_count,
            status=span.status,
            collapsed=not numbers,
            events=[blocks[seq] for seq in numbers],
        )
        for span, numbers in page
    ]
    return ListSessionEventsOutput(
        through_seq=len(events),
        turn_count=turn_count,
        groups=groups,
        next_start_seq=next_start_seq,
    )


def _history_text(entry: HistoryEntry) -> str:
    if isinstance(entry.content, str):
        return entry.content
    output = entry.content.output
    return output if isinstance(output, str) else output.model_dump_json()


def _location(entry: HistoryEntry, offset: int) -> dict:
    return {
        "seq": entry.seq,
        "turn": entry.turn,
        "type": entry.type,
        "offset": offset,
        "replace_start_seq": entry.replace_start_seq,
        "replace_end_seq": entry.replace_end_seq,
    }


def search_session_events(
    arguments: SearchSessionEventsArguments, context: SessionContext,
) -> SearchSessionEventsOutput:
    # 转义所有输入。匹配位置始终指向原文，忽略大小写时也可直接用作读取偏移量。
    terms = [re.compile(re.escape(term), re.IGNORECASE) for term in arguments.query.split()]
    hits = []
    # 逆投影顺序使摘要留在其覆盖的历史位置，避免新生成的旧摘要盖过后续修改。
    for entry in reversed(context.history):
        content = _history_text(entry)
        matches = [term.search(content) for term in terms]
        if not all(matches):
            continue
        offset = max(0, min(match.start() for match in matches) - 48)
        hits.append(HistoryHit(**_location(entry, offset), snippet=content[offset:offset + 240]))
        if len(hits) >= arguments.limit:
            break
    return SearchSessionEventsOutput(through_seq=context.through_seq, hits=hits)


def _turn_order(context: SessionContext, span: _Span) -> list[int]:
    """沿用模型投影的顺序，将已落盘的调用编号附在配对结果之前。"""
    calls = {}
    for event in context.events[span.start - 1:span.end]:
        data = event.data
        if isinstance(data, ToolCallEventData):
            calls[data.step, data.call.id] = event.seq
    order = []
    for seq in context.projected_seqs:
        if not span.start <= seq <= span.end:
            continue
        data = context.events[seq - 1].data
        if isinstance(data, ToolResultEventData):
            call_seq = calls.get((data.step, data.call_id))
            if call_seq is not None:
                order.append(call_seq)
        order.append(seq)
    return order


def _read_turn(
    arguments: ReadSessionEventsArguments, context: SessionContext, tool_names: Set[str],
) -> ReadSessionTurnOutput:
    span = next((item for item in _spans(context.events) if item.turn == arguments.turn), None)
    if span is None or span.status == "open":
        raise ValueError("该轮不存在或未结束")
    entries = {}
    source = None
    for entry in context.history:
        if (
            entry.replace_start_seq is not None and entry.replace_end_seq is not None
            and entry.replace_start_seq <= span.start and span.end <= entry.replace_end_seq
        ):
            source = entry
            entries = {entry.seq: entry}
            break
        if entry.turn == span.turn:
            entries[entry.seq] = entry
            if entry.type == "user/message":
                source = entry
    if source is None:
        raise ValueError("该轮未进入可读历史")
    order = [source.seq] if source.type == "compaction/summary" else _turn_order(context, span)
    index = offset = 0
    if arguments.cursor is not None:
        seq, offset = map(int, arguments.cursor.split(":"))
        index = order.index(seq)
    page = order[index:index + 24]
    directory = _blocks(context.events, set(page), tool_names)
    blocks = []
    remaining = 8192
    for seq in page:
        entry = entries.get(seq)
        text = _history_text(entry) if entry is not None else ""
        if offset and offset >= len(text):
            raise ValueError("续读位置无效")
        length = min(remaining, arguments.block_chars)
        content = text[offset:offset + length]
        block = directory[seq]
        blocks.append(TurnHistoryBlock(
            seq=seq, turn=span.turn, type=block.type, offset=offset,
            content=content, details=block.details,
            replace_start_seq=block.details.get("replace_start_seq"),
            replace_end_seq=block.details.get("replace_end_seq"),
        ))
        remaining -= len(content)
        offset += len(content)
        if offset < len(text):
            break
        index += 1
        offset = 0
        if not remaining:
            break
    return ReadSessionTurnOutput(
        through_seq=context.through_seq, turn=span.turn, status=span.status,
        start_seq=span.start, end_seq=span.end, source_seq=source.seq,
        blocks=blocks, next_cursor=f"{order[index]}:{offset}" if index < len(order) else None,
    )


def read_session_events(
    arguments: ReadSessionEventsArguments, context: SessionContext,
    tool_names: Set[str] = frozenset(),
) -> ReadSessionEventsOutput | ReadSessionTurnOutput:
    if arguments.turn is not None:
        return _read_turn(arguments, context, tool_names)
    assert arguments.seqs is not None
    requested = set(arguments.seqs)
    entries = {entry.seq: entry for entry in context.history if entry.seq in requested}
    if entries.keys() != requested:
        raise ValueError("所选编号不属于当前可读取的历史")
    blocks = []
    size = min(arguments.max_chars, 8192 // len(requested))
    for seq in arguments.seqs:
        entry = entries[seq]
        text = _history_text(entry)
        start = arguments.offset
        if start >= len(text):
            raise ValueError("历史文本偏移超界")
        stop = start + size
        blocks.append(HistoryBlock(
            **_location(entry, start),
            content=text[start:stop],
            next_offset=stop if stop < len(text) else None,
        ))
    return ReadSessionEventsOutput(through_seq=context.through_seq, blocks=blocks)
