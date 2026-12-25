"""smaps accounting and simultaneous real-file mappings, without mounting."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from probe_stage1_pages import mappings, measure


class PageEvidence(unittest.TestCase):
    def test_exact_names_and_counters(self):
        key = "compiler/demo/code.rs"
        info = {key: [4041, "unused"]}
        text = """1010-1020 r--p 00000000 00:21 33    /root/seed/compiler/demo/code.rs
Rss:              4 kB
Pss:              2 kB
Shared_Clean:     4 kB
Private_Clean:    0 kB
Shared_Dirty:     0 kB
Private_Dirty:    0 kB
VmFlags: mr mw me
2020-2030 rw-p 00000000 00:00 0
Rss:            512 kB
"""
        result = mappings(text, info, 4)
        self.assertEqual(result[key]["inode"], 33)
        self.assertEqual(result[key]["Pss"], 2)
        for bad in [
            text + text,
            text.replace("r--p", "rw-p"),
            text.replace("4 kB", "0 kB"),
            text.replace("demo", "other"),
            text.replace("2 kB", "8 kB"),
        ]:
            with self.assertRaises(ValueError):
                mappings(bad, info, 4)

    def test_shared_mapping_vs_isolated_files(self):
        with TemporaryDirectory() as scratch:
            base = Path(scratch).resolve()
            source = "compiler/probe/entry.rs"
            content = b"// a page of source\n" * 16384
            items = {source: [len(content), sha256(content).hexdigest()]}
            folders = [base / "a", base / "b"]
            for folder in folders:
                f = folder / source
                f.parent.mkdir(parents=True)
                f.write_bytes(content)
            shared = measure([folders[0], folders[0]], items)
            solo = measure(folders, items)
            self.assertEqual(shared["distinct_mappings_max"], 1)
            self.assertEqual(solo["distinct_mappings_min"], 2)
            self.assertEqual(shared["total_kib"]["Rss"], solo["total_kib"]["Rss"])
            self.assertLess(shared["total_kib"]["Pss"], solo["total_kib"]["Pss"])


if __name__ == "__main__":
    unittest.main()
