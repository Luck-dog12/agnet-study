"""同一会话内的只读查询。编号定位事件，当前消息投影决定正文与元数据的读取范围。"""

from collections.abc import Set
import re

from app.schemas import (
    HistoryBlock,
    HistoryHit,
    ListSessionEventsArguments,
    ListSessionEventsOutput,
    ReadSessionEventsArguments,
    ReadSessionEventsOutput,
    ReadSessionTurnOutput,
    SearchSessionEventsArguments,
    SearchSessionEventsOutput,
    SessionEvent,
    SessionEventReference,
    SkippedHistoryItem,
    TurnHistoryBlock,
)
from app.session_directory import DirectoryIndex, ProjectedEvent, SessionEventReader
from app.workflow import SessionContext


_DESCRIPTION_BUDGET = 640


class HistorySelectionError(ValueError):
    """单项查询只公开已经验证过的轮号、固定原因和可见摘要编号。"""

    def __init__(self, item: SkippedHistoryItem) -> None:
        where = f"第 {item.turn} 轮" if item.turn is not None else "所选事件"
        follow = f"请读取 summary_ref={item.summary_ref}。" if item.summary_ref else "请核对 list_session_events。"
        super().__init__(f"{where}不可读取（{item.reason}）。{follow}")


def _reader(source: SessionContext | tuple[SessionEvent, ...]) -> SessionEventReader:
    if isinstance(source, SessionContext):
        return source.reader
    # 兼容只传原始事件的宿主。没有消息投影时只显示编号和审计信息。
    index = DirectoryIndex()
    index.advance(source)
    return SessionEventReader(source, index.snapshot())


def _restricted_turns(reader: SessionEventReader) -> str:
    """限制预告开销。更早轮次和被省略的区间可按轮号另查。"""
    labels = []
    for span in reversed(reader.restricted[-8:]):
        numbers = str(span.first) if span.first == span.last else f"{span.first}-{span.last}"
        labels.append(f"{numbers}={span.reason}")
    if not labels:
        return ""
    follow = "更早的限制已省略，可用 turns 核对。" if len(reader.restricted) > 8 else "其余已知轮次直接读原话，无需再列举。"
    return "user_turns 跳过 " + "，".join(labels) + "。" + follow


def session_directory_description(events: SessionContext | tuple[SessionEvent, ...]) -> str:
    """模型优先看到最近可读的标记编号。说明中不包含正文、参数、调用 ID。"""
    reader = _reader(events)
    directory = reader.directory
    text = f"当前会话 through_seq={len(reader.events)}，共{len(directory.parents)}轮。"
    if isinstance(events, SessionContext):
        text += _restricted_turns(reader)
        text += f"已附历史约{directory.cached_tokens} tokens。最近可读编号（新到旧）"
        refs = []
        for entry in reversed(events.history[-24:]):
            row = directory.row(entry.seq)
            refs.append(row.ref)
            if (entry.type == "tool/result" and row.link and row.link.call_seq
                    and reader.access(row.link.call_seq) == "metadata"):
                refs.append(directory.row(row.link.call_seq).ref)
    else:
        text += "最近事件编号（新到旧）"
        refs = [row.ref for row in reversed(directory.rows[-24:])]
    if not refs:
        return text + "暂无"
    for ref in refs:
        if len(text) + len(ref) + 1 > _DESCRIPTION_BUDGET:
            break
        text += " " + ref
    return text


def list_session_events(
    arguments: ListSessionEventsArguments,
    events: SessionContext | tuple[SessionEvent, ...],
    tool_names: Set[str],
) -> ListSessionEventsOutput:
    """按物理事件顺序列出一页。旧快照上界只限制编号范围，不能恢复已失效的正文。"""
    reader = _reader(events)
    events, directory = reader.events, reader.directory
    if arguments.through_seq is not None:
        if arguments.through_seq > len(events):
            raise ValueError("快照上界超出会话")
        events = events[:arguments.through_seq]
        directory = directory.prefix(events)

    open_turn = directory.parents[-1].turn if directory.parents and directory.parents[-1].status == "open" else None
    if arguments.turns is not None:
        return ListSessionEventsOutput(
            through_seq=len(events), turn_count=len(directory.parents), open_turn=open_turn,
            turn_access=[reader.turn_access(turn, directory) for turn in arguments.turns],
            events=[], next_start_seq=None,
        )
    turn = arguments.turn
    if arguments.seq is not None:
        if arguments.seq > len(events):
            raise ValueError("事件不存在")
        turn = directory.row(arguments.seq).turn
    numbers = directory.route(turn) if turn is not None else range(1, len(events) + 1)
    start = arguments.seq or arguments.start_seq or numbers.start
    if start not in numbers and (numbers or arguments.seq or arguments.start_seq):
        raise ValueError("起始编号超出查询范围")
    stop = min(numbers.stop, start + (1 if arguments.seq else arguments.limit))
    page = []
    for seq in range(start, stop):
        row = directory.row(seq)
        access = "hidden" if open_turn is not None and row.turn == open_turn else reader.access(seq)
        page.append(SessionEventReference(
            turn=row.turn, seq=seq, type=events[seq - 1].type, ref=row.ref, access=access,
            details=reader.details(seq, tool_names),
        ))
    statuses = {
        n: reader.turn_access(n, directory)
        for n in dict.fromkeys(row.turn for row in page if row.turn is not None)
    }
    return ListSessionEventsOutput(
        through_seq=len(events), turn_count=len(directory.parents), open_turn=open_turn, events=page,
        next_start_seq=stop if arguments.seq is None and stop < numbers.stop else None,
        turn_access=list(statuses.values()), summary_ref=statuses[turn].summary_ref if turn is not None else None,
    )


def _location(entry: ProjectedEvent, offset: int) -> dict:
    return {
        "seq": entry.seq,
        "ref": entry.ref,
        "turn": entry.turn,
        "type": entry.type,
        "offset": offset,
        "replace_start_seq": entry.replace_start_seq,
        "replace_end_seq": entry.replace_end_seq,
    }


def search_session_events(
    arguments: SearchSessionEventsArguments, context: SessionContext,
) -> SearchSessionEventsOutput:
    # 倒排表只给候选。转义后在原文核对每个词，字符偏移不受大小写转换影响。
    words = arguments.query.split()
    terms = [re.compile(re.escape(word), re.IGNORECASE) for word in words]
    hits = []
    for seq in context.reader.search_candidates(words):
        entry = context.reader.read(seq)
        content = entry.content
        matches = [term.search(content) for term in terms]
        if not all(matches):
            continue
        offset = max(0, min(match.start() for match in matches) - 48)
        hits.append(HistoryHit(**_location(entry, offset), snippet=content[offset:offset + 240]))
        if len(hits) >= arguments.limit:
            break
    return SearchSessionEventsOutput(through_seq=context.through_seq, hits=hits)


def _read_turn(
    arguments: ReadSessionEventsArguments, context: SessionContext, tool_names: Set[str],
) -> ReadSessionTurnOutput:
    turn = arguments.turn
    assert turn is not None
    reader = context.reader
    status = reader.turn_access(turn)
    if status.access == "unavailable":
        raise HistorySelectionError(SkippedHistoryItem(index=0, turn=turn, reason=status.user_access))
    source = reader.turn_source(turn)
    assert source is not None
    span = reader.directory.parents[turn - 1]
    order = reader.turn_seqs(turn, include_metadata=True)
    index = offset = 0
    if arguments.cursor is not None:
        seq, offset = map(int, arguments.cursor.split(":"))
        index = order.index(seq)
    blocks = []
    remaining = 8192
    for seq in order[index:index + 24]:
        text = reader.read(seq).content if reader.access(seq) != "hidden" else ""
        if offset and offset >= len(text):
            raise ValueError("续读位置无效")
        length = min(remaining, arguments.block_chars)
        content = text[offset:offset + length]
        details = reader.details(seq, tool_names)
        blocks.append(TurnHistoryBlock(
            seq=seq, ref=reader.directory.row(seq).ref, turn=turn,
            type=context.events[seq - 1].type, offset=offset, content=content, details=details,
            replace_start_seq=details.get("replace_start_seq"), replace_end_seq=details.get("replace_end_seq"),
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
        through_seq=context.through_seq, turn=turn, status=span.status,
        start_seq=span.start, end_seq=span.end, source_seq=source.seq,
        blocks=blocks, next_cursor=f"{order[index]}:{offset}" if index < len(order) else None,
    )


def _select_event(
    reader: SessionEventReader, args: ReadSessionEventsArguments, index: int,
) -> int | SkippedHistoryItem:
    if args.user_turns is not None:
        turn = args.user_turns[index]
        status = reader.turn_access(turn)
        if status.user_access != "readable":
            return SkippedHistoryItem(
                index=index, turn=turn, reason=status.user_access, summary_ref=status.summary_ref,
            )
        return reader.visible.sources[turn]

    if args.refs is not None:
        ref = args.refs[index]
        try:
            row = reader.directory.resolve(ref)
        except ValueError:
            # 不从错误引用指向的真实事件补出轮号，也不回显用户传入的原始引用。
            parent, seq, tagged = ref.split(":")
            turn = int(parent) if tagged.startswith(seq + "-") and parent != "0" else None
            return SkippedHistoryItem(index=index, turn=turn, reason="reference_mismatch")
    else:
        assert args.seqs is not None
        seq = args.seqs[index]
        if seq > len(reader.events):
            return SkippedHistoryItem(index=index, turn=None, reason="unknown_event")
        row = reader.directory.row(seq)

    access = reader.access(row.seq)
    if access == "hidden":
        status = reader.turn_access(row.turn) if row.turn is not None else None
        return SkippedHistoryItem(
            index=index, turn=row.turn,
            reason=status.user_access if status and status.access != "readable" else "hidden",
            summary_ref=status.summary_ref if status else None,
        )
    if access == "metadata" and not args.refs:
        return SkippedHistoryItem(index=index, turn=row.turn, reason="requires_ref")
    return row.seq


def read_session_events(
    arguments: ReadSessionEventsArguments, context: SessionContext,
    tool_names: Set[str] = frozenset(),
) -> ReadSessionEventsOutput | ReadSessionTurnOutput:
    if arguments.turn is not None:
        return _read_turn(arguments, context, tool_names)
    reader = context.reader
    requested = arguments.refs or arguments.seqs or arguments.user_turns
    assert requested is not None
    blocks = []
    skipped = []
    size = min(arguments.max_chars, 8192 // len(requested))
    for index in range(len(requested)):
        seq = _select_event(reader, arguments, index)
        if isinstance(seq, SkippedHistoryItem):
            if len(requested) == 1 and arguments.user_turns is None:
                raise HistorySelectionError(seq)
            skipped.append(seq)
            continue
        entry = reader.read(seq)
        if entry.access == "metadata":
            if not arguments.refs or arguments.offset:
                raise ValueError("调用元数据仅支持使用完整标记编号读取")
            blocks.append(HistoryBlock(
                **_location(entry, 0), content="", next_offset=None, source_seq=entry.source_seq,
                details=reader.details(seq, tool_names),
            ))
            continue
        text = entry.content
        start = arguments.offset
        if start >= len(text):
            raise ValueError("历史文本偏移超界")
        stop = start + size
        blocks.append(HistoryBlock(
            **_location(entry, start),
            content=text[start:stop], next_offset=stop if stop < len(text) else None,
        ))
    return ReadSessionEventsOutput(through_seq=context.through_seq, blocks=blocks, skipped=skipped)
