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
    TurnHistoryBlock,
)
from app.session_directory import DirectoryIndex, ProjectedEvent, SessionEventReader
from app.workflow import SessionContext


_DESCRIPTION_BUDGET = 640


def _reader(source: SessionContext | tuple[SessionEvent, ...]) -> SessionEventReader:
    if isinstance(source, SessionContext):
        return source.reader
    # 兼容只传原始事件的宿主。没有消息投影时只显示编号和审计信息。
    index = DirectoryIndex()
    index.advance(source)
    return SessionEventReader(source, index.snapshot())


def session_directory_description(events: SessionContext | tuple[SessionEvent, ...]) -> str:
    """模型优先看到最近可读的标记编号。说明中不包含正文、参数、调用 ID。"""
    reader = _reader(events)
    directory = reader.directory
    text = f"当前会话 through_seq={len(reader.events)}，共{len(directory.parents)}轮。"
    if isinstance(events, SessionContext):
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
    open_turn = None
    if directory.parents and directory.parents[-1].status == "open":
        open_turn = directory.parents[-1].turn
    summary_ref = None
    if turn is not None and turn != open_turn:
        source = reader.turn_source(turn)
        if source and source.type == "compaction/summary" and source.seq <= len(events):
            summary_ref = directory.row(source.seq).ref
    page = []
    for seq in range(start, stop):
        row = directory.row(seq)
        access = "hidden" if open_turn is not None and row.turn == open_turn else reader.access(seq)
        page.append(SessionEventReference(
            turn=row.turn, seq=seq, type=events[seq - 1].type, ref=row.ref, access=access,
            details=reader.details(seq, tool_names),
        ))
    return ListSessionEventsOutput(
        through_seq=len(events), turn_count=len(directory.parents), open_turn=open_turn, events=page,
        next_start_seq=stop if arguments.seq is None and stop < numbers.stop else None,
        summary_ref=summary_ref,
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
    source = reader.turn_source(turn)
    if source is None:
        raise ValueError("该轮未进入可读历史")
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


def read_session_events(
    arguments: ReadSessionEventsArguments, context: SessionContext,
    tool_names: Set[str] = frozenset(),
) -> ReadSessionEventsOutput | ReadSessionTurnOutput:
    if arguments.turn is not None:
        return _read_turn(arguments, context, tool_names)
    reader = context.reader
    if arguments.refs:
        requested = [reader.directory.resolve(ref).seq for ref in arguments.refs]
    else:
        assert arguments.seqs is not None
        requested = arguments.seqs
    blocks = []
    size = min(arguments.max_chars, 8192 // len(requested))
    for seq in requested:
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
    return ReadSessionEventsOutput(through_seq=context.through_seq, blocks=blocks)
