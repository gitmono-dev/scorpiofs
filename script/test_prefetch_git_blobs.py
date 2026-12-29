"""Local Git partial-clone tests, with no external transport or global configuration."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from prefetch_git_blobs import prefetch


class PrefetchTests(unittest.TestCase):
    def test_exact_paths_and_ancestor_attributes(self):
        for fmt in ("sha1", "sha256"):
            with self.subTest(object_format=fmt), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src, dst = root / "src", root / "dst"

                def git(repo, *args):
                    return subprocess.check_output(["git", "-C", repo, *args])

                git(root, "init", "--quiet", "--object-format=" + fmt, src)
                (src / "a").mkdir()
                (src / ".gitattributes").write_text("*.rs text\n")
                (src / "a/.gitattributes").write_text("*.bin binary\n")
                for name in ("a/file 1.rs", "a/[x].rs"):
                    (src / name).write_bytes(b"identical\n")
                (src / "a/x.rs").write_bytes(b"not selected\n")
                git(src, "add", ".")
                git(src, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                    "commit", "--quiet", "--no-gpg-sign", "-m", "fixture")
                git(src, "config", "uploadpack.allowFilter", "true")
                git(root, "clone", "--quiet", "--no-local", "--filter=blob:none",
                    "--depth=1", "--no-checkout", "--no-tags", src, dst)
                head = git(dst, "rev-parse", "HEAD")
                for path in (b"", b"/a", b"../a", b"a//x", b"a", b"a/no.rs", b".git/config"):
                    with self.assertRaises(ValueError):
                        prefetch(dst, "HEAD", [path])
                paths = [b"a/file 1.rs", b"a/[x].rs", b"a/[x].rs"]
                result = prefetch(dst, "HEAD", paths)
                self.assertEqual(result["paths"], 2)
                self.assertEqual(result["extra_attributes"], 2)
                self.assertEqual(result["requested_oids"], 3)
                self.assertEqual(prefetch(dst, "HEAD", paths)["requested_oids"], 0)
                self.assertEqual(head, git(dst, "rev-parse", "HEAD"))
                self.assertEqual([p.name for p in dst.iterdir()], [".git"])
                self.assertFalse((dst / ".git/index").exists())
                self.assertFalse((dst / ".git/FETCH_HEAD").exists())
                missing = git(dst, "rev-list", "--objects", "--missing=print",
                              "--no-object-names", "HEAD").splitlines()
                self.assertEqual([s[1:] for s in missing if s.startswith(b"?")],
                                 [git(src, "rev-parse", "HEAD:a/x.rs").strip()])


if __name__ == "__main__":
    unittest.main()
