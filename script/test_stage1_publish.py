"""Check the fresh-publication schedule and negative cache inventory cases."""

from pathlib import Path
import json
import tempfile
import unittest

from bench_stage1_publish_plan import plan
from report_stage1_publish import published, sha


class Publication(unittest.TestCase):
    def test_four_pairs_use_distinct_empty_stores(self):
        groups = plan()["groups"]
        self.assertEqual(len(groups), 4)
        self.assertEqual([g[0]["binary"] for g in groups], ["image", "layer", "layer", "image"])
        seen = set()
        for group in groups:
            self.assertEqual({r["case"][-1] for r in group}, {"erofs", "layerfs"})
            for r in group:
                args = r["case"]
                self.assertNotIn(args[3], seen)
                seen.add(args[3])
                self.assertFalse(r["reuse"])
                self.assertEqual(args[4:-1], ["novel", "split", "drain", "no", "exact"])
                self.assertEqual(args[0], r["flags"][r["flags"].index("--label") + 1])
        self.assertEqual(len(seen), 8)

    def test_refuse_reused_namespace_or_unseen_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r = root / "receipts"
            r.mkdir()
            cold = r / "fresh1.empty.json"
            warm = r / "fresh1.cache.json"
            cold.write_text(json.dumps(dict(case="npimage1", items=0, scope="fresh1")))
            actions = {f"{i:064x}": [[13, "a" * 64], [1, "b" * 64]] for i in range(224)}
            warm.write_text(json.dumps(actions))
            receipt = dict(
                case=["npimage1", "", "", "fresh1"], empty=sha(cold), cache=sha(warm)
            )
            self.assertEqual(published(root, receipt, set(actions)), 224 * 14)
            with self.assertRaises(ValueError):
                published(root, receipt, set(actions) | {"e" * 64})
            cold.write_text(json.dumps(dict(case="npimage1", items=1, scope="fresh1")))
            receipt["empty"] = sha(cold)
            with self.assertRaises(ValueError):
                published(root, receipt, set(actions))


if __name__ == "__main__":
    unittest.main()
