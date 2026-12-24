"""可见历史正文的分段倒排表。只保存编号与字符特征，精确匹配由读取层完成。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import chain, islice
from types import MappingProxyType


_SEGMENT_SIZE = 128
_MAX_CHARS = 65_536
_MAX_KEYS = 2048


def _keys(text: str) -> Iterator[int]:
    # re.IGNORECASE 还将带点和无点的 I 与 i 视为相同。原文偏移不能用折叠后的下标。
    folded = text.replace("İ", "i").replace("ı", "i").casefold()
    previous = 0
    for char in folded:
        point = ord(char)
        yield point
        if previous:
            # 一个码点最多 21 位。高位加一使包含 NUL 的双字符键也与单字键分开。
            yield (previous << 21) | point
        previous = point + 1


@dataclass(frozen=True, slots=True)
class _Segment:
    seqs: tuple[int, ...]
    postings: Mapping[int, int]  # 每个特征对应一张位图，位号为段内位置。
    fallback: int


@dataclass(frozen=True, slots=True)
class KeywordIndex:
    """每次追加只复制未满的末段。旧查询快照和已封闭的段始终只读。"""

    _segments: tuple[_Segment, ...] = ()

    def extend(self, entries: Iterable[tuple[int, str]]) -> KeywordIndex:
        iterator = iter(entries)
        segments = list(self._segments)
        for first in iterator:
            if segments and len(segments[-1].seqs) < _SEGMENT_SIZE:
                base = segments.pop()
            else:
                base = _Segment((), {}, 0)
            seqs = list(base.seqs)
            postings = dict(base.postings)
            fallback = base.fallback
            remaining = _SEGMENT_SIZE - len(seqs) - 1
            for seq, text in chain((first,), islice(iterator, remaining)):
                bit = 1 << len(seqs)
                seqs.append(seq)
                # 超限时整条记录转交原文复核，截断后建索引会漏掉尾部匹配。
                if len(text) > _MAX_CHARS:
                    fallback |= bit
                    continue
                keys = set()
                for key in _keys(text):
                    keys.add(key)
                    if len(keys) > _MAX_KEYS:
                        fallback |= bit
                        break
                else:
                    for key in keys:
                        postings[key] = postings.get(key, 0) | bit
            segments.append(_Segment(tuple(seqs), MappingProxyType(postings), fallback))
        return KeywordIndex(tuple(segments))

    def candidates(self, terms: list[str]) -> set[int]:
        """同一事件必须包含各词的所有特征，候选还须按原文复核顺序和连续性。"""
        required = {key for term in terms for key in _keys(term)}
        result = set()
        if not required:
            return result
        for segment in self._segments:
            bits = (1 << len(segment.seqs)) - 1
            for key in required:
                bits &= segment.postings.get(key, 0)
                if not bits:
                    break
            bits |= segment.fallback
            while bits:
                index = bits.bit_length() - 1
                result.add(segment.seqs[index])
                bits ^= 1 << index
        return result
