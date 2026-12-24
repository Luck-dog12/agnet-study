"""验证倒排候选覆盖原始字面检索，并隔离并发读取的历史快照。"""

import re
import unittest

from app.history_keywords import KeywordIndex


class KeywordIndexTests(unittest.TestCase):
    def test_literal_substrings_and_multi_term_intersection(self):
        index = KeywordIndex().extend([
            (2, "更新超时设置 timeout_ms=400，A+B[2]"),
            (5, "超时调整：tImeOut_ms=800"),
            (9, "更新时超设置 TIMEOUT_MS=400，A+B[2]"),
            (20, "未更改🙂"),
        ])
        self.assertEqual(index.candidates(["超时"]), {2, 5})
        self.assertEqual(index.candidates(["超时", "TIMEOUT_ms=4"]), {2})
        self.assertEqual(index.candidates(["A+B[2]"]), {2, 9})
        self.assertEqual(index.candidates(["设"]), {2, 9})
        self.assertEqual(index.candidates(["🙂"]), {20})
        self.assertEqual(index.candidates(["超时", "🙂"]), set())
        self.assertEqual(index.candidates([]), set())

    def test_incremental_snapshots_match_batch_even_for_nonmonotonic_ids(self):
        # 位号取自投影位置，后来生成的摘要可以位于较小事件编号的前面。
        entries = [(1_000_000 - i, "alpha" if i % 3 else "beta") for i in range(513)]
        earlier = KeywordIndex().extend(iter(entries[:259]))
        later = earlier.extend(iter(entries[259:]))
        complete = KeywordIndex().extend(iter(entries))
        self.assertIs(earlier._segments[0], later._segments[0])
        self.assertEqual(later, complete)
        self.assertEqual(earlier.candidates(["beta"]), {seq for seq, _ in entries[:259:3]})
        self.assertEqual(later.candidates(["beta"]), {seq for seq, _ in entries[::3]})
        changed = later.candidates(["alpha"])
        changed.clear()
        self.assertTrue(later.candidates(["alpha"]))
        self.assertEqual(earlier.extend([]), earlier)
        self.assertEqual(KeywordIndex().candidates(["alpha"]), set())

    def test_unicode_ignorecase_and_candidate_recheck(self):
        corpus = ["İı", "ſK", "Θϑ", "µΜ", "Σς", "ßẞ", "\0符号", "ab bc", "a🧊β"]
        index = KeywordIndex().extend(enumerate(corpus, 1))
        for query in ["ii", "sk", "θθ", "μμ", "σσ", "ẞß", "\0符", "abc", "🧊Β"]:
            with self.subTest(query=query):
                literal = re.compile(re.escape(query), re.IGNORECASE)
                expected = {i for i, text in enumerate(corpus, 1) if literal.search(text)}
                candidates = index.candidates([query])
                self.assertEqual({i for i in candidates if literal.search(corpus[i - 1])}, expected)
        # 双字符都出现仍可能不连续，工具层必须做最后的字面匹配。
        self.assertIn(8, index.candidates(["abc"]))

    def test_oversized_entries_remain_searchable_without_indexing_a_truncated_prefix(self):
        large = "x" * 70_000 + "末尾"
        diverse = "".join(chr(0x4E00 + i) for i in range(3000)) + "末尾"
        index = KeywordIndex().extend([(3, large), (7, diverse), (8, "短消息")])
        self.assertEqual(index.candidates(["末尾"]), {3, 7})
        self.assertEqual(index.candidates(["未知"]), {3, 7})
        self.assertNotIn("短消息", repr(index))
