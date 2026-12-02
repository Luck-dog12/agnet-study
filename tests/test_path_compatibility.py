"""Cross-version path matching and Windows reserved-name security contracts."""

from itertools import product
import ntpath
from pathlib import PurePosixPath
import unittest
from unittest.mock import patch

from tool.path_glob import full_match
from tool.path_safety import is_windows_reserved
from tool.policy import load_tool_policy, path_is_allowed
from tool.project_scan import matches_glob


class FullPathGlobTests(unittest.TestCase):
    def test_full_path_and_directory_boundaries(self):
        cases = (
            ("src/a.py", "src/*.py", True),
            ("src/a/b.py", "src/*.py", False),
            ("other/src/a.py", "src/*.py", False),
            ("src/a.py", "*.py", False),
            ("src/a.py", "src/?.py", True),
            ("src/ab.py", "src/?.py", False),
            ("src/a.py", "src/[ab].py", True),
            ("src/c.py", "src/[!ab].py", True),
            ("a/b", "a?b", False),
            ("a/b", "a*b", False),
            ("a/b", "a[!x]b", False),
            ("a/b", "a[/]b", False),
            (".hidden/a.py", "*/*.py", True),
        )
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(full_match(path, pattern), expected)

    def test_recursive_patterns_and_empty_paths(self):
        cases = (
            ("a.py", "**/*.py", True),
            ("src/nested/a.py", "**/*.py", True),
            ("src/a.py", "src/**/a.py", True),
            ("src/a/b.py", "src/**", True),
            ("src", "src/**", False),
            ("src", "src/**/**", False),
            ("src/a.py", "src/**/**", True),
            ("a.py", "**/**/a.py", True),
            ("", "**", True),
            ("", "*", False),
            ("", "**/*", False),
            (".", "", True),
            ("src/./a.py", "./src//*.py", True),
        )
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(full_match(path, pattern), expected)

    def test_policy_and_scan_keep_their_separate_case_rules(self):
        policy = load_tool_policy().model_copy(deep=True)
        policy.file_access.allowed_path_patterns = ["src/*.py"]
        self.assertTrue(path_is_allowed("SRC/A.PY", policy))
        self.assertFalse(path_is_allowed("other/src/a.py", policy))
        self.assertFalse(path_is_allowed("src/deep/a.py", policy))
        self.assertFalse(path_is_allowed("src/.ENV", policy))
        self.assertFalse(matches_glob("SRC/A.PY", "src/*.py"))
        for path, pattern in (("İ", "i"), ("K", "[a-z]"), ("ſ", "s")):
            self.assertTrue(full_match(path, pattern, case_sensitive=False))
            self.assertFalse(full_match(path, pattern, case_sensitive=True))
        self.assertFalse(full_match("ß", "ss", case_sensitive=False))

    @unittest.skipUnless(hasattr(PurePosixPath, "full_match"), "Native oracle requires Python 3.13+")
    def test_relative_path_results_match_native_glob(self):
        paths = ("", ".", "a", "b.py", ".hidden", "src/a.py", "src/sub/a.py", "İ", "K")
        segments = ("*", "**", "***", "a", "*.py", "src", "[ab]", "[!a]", "?", "[", "İ")
        patterns = segments + tuple("/".join(parts) for parts in product(segments, repeat=2))
        for path, pattern, case_sensitive in product(paths, patterns, (True, False)):
            with self.subTest(path=path, pattern=pattern, case_sensitive=case_sensitive):
                self.assertEqual(
                    full_match(path, pattern, case_sensitive=case_sensitive),
                    PurePosixPath(path).full_match(pattern, case_sensitive=case_sensitive),
                )


class WindowsReservedPathTests(unittest.TestCase):
    def test_fallback_rejects_device_names_and_unsafe_components(self):
        with patch.object(ntpath, "isreserved", None, create=True):
            for path in (
                "CON", "con.txt", "CON .txt", "CONIN$", "conout$.txt",
                "COM¹", "com².py", "LPT³.txt", "dir/NUL/ordinary.txt",
                "bad.", "bad ", "bad:stream", "bad\x00name", "bad?name",
            ):
                with self.subTest(path=path):
                    self.assertTrue(is_windows_reserved(path))
            for path in ("ordinary.txt", "CONsole.txt", "COM10", "LPT0", ".", "..", "C:/src/a.py"):
                with self.subTest(path=path):
                    self.assertFalse(is_windows_reserved(path))

    @unittest.skipUnless(hasattr(ntpath, "isreserved"), "Native oracle requires Python 3.13+")
    def test_fallback_matches_native_for_relative_and_anchored_paths(self):
        native = ntpath.isreserved
        names = (
            "a", "con", "con .txt", "conin$", "conout$", "COM¹", "LPT³.txt",
            "com10", "a.", "a ", ".", "..", "a\x1f", "a:b", "[a]", "a*b", "a?b",
        )
        prefixes = ("", "ordinary/", "C:/", "//server/share/", "\\\\?\\C:\\")
        with patch.object(ntpath, "isreserved", None):
            for prefix, name in product(prefixes, names):
                path = prefix + name
                with self.subTest(path=path):
                    self.assertEqual(is_windows_reserved(path), native(path))


if __name__ == "__main__":
    unittest.main()
