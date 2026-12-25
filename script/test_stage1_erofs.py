"""The offline validations do not require mounts, the Nydus binary or sudo."""

from collections import Counter
from itertools import pairwise
import os
from pathlib import Path
import tempfile
import unittest

from bench_stage1_kernel_plan import plan
from probe_stage1_erofs import identity, walk
from report_stage1_kernel import validate_image
from stage1_erofs import backing, images


class TestImage(unittest.TestCase):
    def test_private_read_only_devices_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp).resolve()
            entry = cache / ("b" * 64)
            entry.mkdir(mode=0o700)
            (entry / "blobs").mkdir(mode=0o700)
            boot = entry / "bootstrap"
            blob = entry / "blobs" / ("c" * 64)
            for f in [boot, blob]:
                f.write_bytes(b"one")
                f.chmod(0o400)
            im = dict(
                key=entry.name, blob_sha256=blob.name, bootstrap_sha256="d" * 64, image_bytes=6
            )
            self.assertEqual(images(cache, im), [blob, boot])
            for k, value in [
                ("key", ".."),
                ("blob_sha256", "/dev/foo"),
                ("bootstrap_sha256", "0"),
                ("image_bytes", 5),
            ]:
                with self.assertRaises((ValueError, RuntimeError)):
                    images(cache, {**im, k: value})
            os.link(boot, entry / "different")
            with self.assertRaises((ValueError, RuntimeError)):
                images(cache, im)
            boot.unlink()
            boot.symlink_to(blob)
            with self.assertRaises((ValueError, RuntimeError)):
                images(cache, im)
            with self.assertRaises((ValueError, RuntimeError)):
                backing("/dev/loop2/../vda")
            self.assertEqual(
                backing("/dev/loop12"), Path("/sys/block/loop12/loop/backing_file")
            )

    def test_walk_includes_empty_directories_links_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            (tree / "empty").mkdir()
            (tree / "link").symlink_to("absent")
            src = tree / "source"
            src.write_bytes(b"one")
            src.chmod(0o600)
            initial = walk(tree)
            self.assertEqual(initial["empty"], ("directory",))
            self.assertEqual(initial["link"], ("link", "absent"))
            src.chmod(0o700)
            self.assertNotEqual(identity(initial), identity(walk(tree)))
            src.chmod(0o600)
            src.write_bytes(b"two")
            self.assertNotEqual(identity(initial), identity(walk(tree)))

    def test_warm_export_must_not_refetch_or_rebuild(self):
        image = dict(
            key="a" * 64,
            bootstrap_sha256="b" * 64,
            blob_sha256="c" * 64,
            snapshot_id="anchor",
            files=2,
            directories=1,
            logical_bytes=1,
            image_bytes=1,
        )
        cold = dict(image=image, reused=False, resolve_ms=1, wait_ms=0, materialize_ms=2)
        src = dict(
            freq={"1": 2},
            unique_objects=2,
            objects=1,
            object_items=2,
            chunk=0,
            raw=0,
            meta=1,
            content_bytes=1,
            unique_bytes=1,
        )
        warm = dict(cold=cold, hit=dict(cold, reused=True), source=src, source_hit=src)
        self.assertEqual(validate_image(warm, "anchor", True), image)
        for bad in (
            dict(warm, source_hit=dict(src, objects=2)),
            dict(warm, hit=cold),
            dict(warm, hit=dict(cold, reused=True, image=dict(image, key="d" * 64))),
        ):
            with self.assertRaises(ValueError):
                validate_image(bad, "anchor", True)


class TestSchedule(unittest.TestCase):
    def test_balanced_positions_and_pairwise_carryover(self):
        groups = plan()["groups"]
        self.assertEqual(len(groups), 8)
        labels = [row["case"][0] for g in groups for row in g]
        self.assertEqual(len(set(labels)), 32)
        matrix = [[r["case"][0][:-1] for r in g] for g in groups]
        transitions = Counter(edge for g in matrix for edge in pairwise(g))
        self.assertEqual((len(transitions), set(transitions.values())), (12, {2}))
        for col in zip(*matrix, strict=True):
            self.assertEqual(set(Counter(col).values()), {2})
        for group in groups:
            for row in group:
                case = row["case"]
                self.assertEqual(
                    case[1:-1],
                    ["buck2", "2048", "fastseed", "novel", "split", "drain", "no", "exact"],
                )
                self.assertEqual(case[-1], "erofs" if row["binary"] == "image" else "layerfs")
                self.assertEqual("--reuse-base" in row["flags"], row["reuse"])


if __name__ == "__main__":
    unittest.main()
