import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from negative_view import candidates, project, select_missing


class MissingViewTests(unittest.TestCase):
    def test_logs_are_only_bounded_hints(self):
        lines = [
            b'WARN lookup_node: child examples not found under parent 42 (path "/rust/src/pkg")',
            b'WARN lookup_node: child fake not found under parent 10 (path "/other")',
            b'WARN lookup_node: child Cargo.toml not found under parent 2 (path "/rust")',
            b'WARN lookup_node: child bin not found under parent 2 (path "/rust/src/pkg")',
        ]
        hints = candidates(lines + lines)
        self.assertEqual(hints, {b"src/pkg/examples", b"Cargo.toml", b"src/pkg/bin"})
        entries = [b"Cargo.toml", b"src/pkg/bin/x"]
        self.assertEqual(list(select_missing(entries, hints)), ["src/pkg/examples"])
        many = (b'lookup_node: child %d not found under parent 1 (path "/rust")' % i
                for i in range(9000))
        self.assertEqual(len(candidates(many)), 8192)

    def test_never_hide_existing_names_or_descend_into_leaves(self):
        hints = {b"lib", b"lib/entry", b"lib/entry/foo", b"absent/entry", b"lib/extra",
                 b"a/link/build.rs", b"b/empty/build.rs", b"README"}
        entries = [b"lib/entry", b"a/link", b"b/empty/real", b"README"]
        self.assertEqual(list(select_missing(entries, hints)), ["b/empty/build.rs", "lib/extra"])

    def test_reject_ambiguous_paths(self):
        hints = {b"", b"/", b"..", b"./x", b"../x", b"crate/../x", b"/absolute",
                 b"crate/.", b"crate/.git", b".git", b"crate/..", b"crate//x",
                 b"crate/\0", b"crate/\xff", b"crate/x\ny", b"a" * 256}
        self.assertEqual(list(select_missing([b"crate/mod.rs"], hints)), [])

    def test_project_checks_live_source_and_preserves_it(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            src = base / "src"
            out = base / "overlay"
            (src / "lib").mkdir(parents=True)
            (src / "lib/existing").write_bytes(b"content")
            # The manifest is deliberately missing this real file and dangling symlink.
            (src / "lib/link").symlink_to("nowhere")
            entries = [b"lib/other"]
            hints = {b"lib/missing", b"lib/existing", b"lib/link"}
            self.assertEqual(project(src, out, entries, hints), ["lib/missing"])
            self.assertEqual((out / "lib/missing").read_bytes(), b"")
            self.assertEqual(os.getxattr(out / "lib/missing", "user.overlay.whiteout"), b"y")
            self.assertEqual(os.getxattr(out / "lib", "user.overlay.opaque"), b"x")
            self.assertFalse((out / "lib/link").exists())
            self.assertFalse((out / "lib/existing").exists())
            self.assertEqual((src / "lib/existing").read_bytes(), b"content")
            self.assertFalse((src / "lib/missing").exists())
            with self.assertRaises(FileExistsError):
                project(src, out, entries, hints)

    def test_reject_mismatched_lower_and_missing_parent(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            src = base / "src"
            src.mkdir()
            (src / "lib").symlink_to(base, target_is_directory=True)
            with self.assertRaises(ValueError):
                project(src, base / "out", [b"lib/x"], {b"lib/README"})
            with self.assertRaises(FileNotFoundError):
                project(src, base / "out2", [b"other/x"], {b"other/README"})


if __name__ == "__main__":
    unittest.main()
