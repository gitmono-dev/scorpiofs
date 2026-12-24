import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest

from rustc_frontier import side
from stage1_object import (
    rebase_dep,
    PATH_TOKEN,
    Store,
    decode,
    key_for,
    pack,
    references,
    sha,
    FORMAT,
    LinkStore,
    FRAME,
    pack_link,
    decode_link,
)


def member(name, body):
    header = name.encode().ljust(16) + b" " * 32 + str(len(body)).encode().ljust(10) + b"\x60\n"
    return header + body + (b"\n" if len(body) % 2 else b"")


def library(generation, meta=b"metadata", unit=b"same body"):
    name = f"lib.compile.{generation}.rcgu.o/\n".encode()
    return b"".join(
        [
            b"!<arch>\n",
            member("/", b"sym" + generation.encode()),
            member("//", name),
            member("lib.rmeta/", b"ELF" + meta),
            member("lib.rmeta-link/", name),
            member("/0", unit),
            member("aux.o/", b"native"),
        ]
    )


class Encoding(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.out = Path(t.name) / "object"
        self.seed = library("000")
        self.new = library("111", b"fresh meta")
        self.dep = b"new record\n"

    def test_member_names_and_metadata_churn_without_carrying_native_bytes(self):
        refs = references(self.seed, self.new)
        self.assertEqual([n for _, n, _ in refs], [len(b"same body")])
        info, data = pack(self.seed, self.new, b"fresh meta", self.dep)
        self.assertGreater(info["offset"], 0)
        self.assertEqual(decode(info, data, self.seed, self.out), (b"fresh meta", self.dep))
        self.assertEqual(self.out.read_bytes(), self.new)

    def test_bytes_over_names_and_optional_metadata(self):
        current = library("000", unit=b"new bytes")
        info, data = pack(self.seed, current, b"not embedded", self.dep)
        self.assertEqual(info["refs"], [])
        self.assertEqual(info["offset"], -1)
        self.assertEqual(decode(info, data, self.seed, self.out), (b"not embedded", self.dep))
        self.assertEqual(self.out.read_bytes(), current)

    def test_unrecognized_container_has_no_semantic_shortcut(self):
        info, data = pack(self.seed, b"other", b"sidecar", self.dep)
        self.assertEqual(info["refs"], [])
        self.assertEqual(decode(info, data, self.seed, self.out), (b"sidecar", self.dep))
        self.assertEqual(self.out.read_bytes(), b"other")

    def test_changed_anchor_or_payload_cannot_be_delivered(self):
        info, data = pack(self.seed, self.new, b"fresh meta", self.dep)
        with self.assertRaises(ValueError):
            decode(info, data[:-1], self.seed, self.out)
        with self.assertRaises(ValueError):
            decode(info, data, library("000", unit=b"torn body"), self.out)

    def test_declared_length_and_single_frame_only(self):
        info, data = pack(self.seed, self.new, b"fresh meta", self.dep)
        for candidate in [data[:-1], data + b"x", data + data, b"", b"uncompressed"]:
            with self.subTest(size=len(candidate)), self.assertRaises(ValueError):
                decode(info | {"packed": sha(candidate)}, candidate, self.seed, self.out)
            self.assertFalse(self.out.exists())

    def test_invalid_ranges_and_compression_limits(self):
        info, data = pack(self.seed, self.new, b"fresh meta", self.dep)
        for bad in (
            dict(refs=[[-1, 1, 0]]),
            dict(refs=[[0, 1, len(self.seed)]]),
            dict(refs=[[0, 8, 0], [2, 8, 8]]),
            dict(size=2**46),
            dict(msize=0),
            dict(dsize=1),
            dict(offset=-2),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode(info | bad, data, self.seed, self.out)


class Handoff(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.root = self.home / "public"
        self.root.mkdir(mode=0o700)
        self.anchor = self.home / "out/libbeta-0000000000000001.rlib"
        self.anchor.parent.mkdir()
        self.anchor.write_bytes(library("000"))
        dep = self.home / "out/libalpha-0000000000000002.rmeta"
        self.job = dict(
            name="beta",
            profile="v1",
            cache_root=str(self.root),
            domain=sha(b"project"),
            original=str(self.anchor),
            external=[str(dep)],
            dependencies=[str(dep.with_suffix(".rlib"))],
            packages=["compiler/beta"],
            argv=["compiler", "--opt-level=0"],
            env={"PWD": str(self.home / "src")},
        )
        self.source = sha(b"beta source")
        self.meta = b"new metadata"
        self.current = library("new", self.meta)
        self.depname = dep.name

    def request(
        self, n, *, job=None, source=None, dep=b"current alpha", bad=False, attempt=None
    ):
        root = self.home / str(n) / "buck-out"
        root.mkdir(parents=True)
        folder = root
        if attempt:
            folder = root / attempt / "art/root/conf/node"
            folder.mkdir(parents=True)
        arg = folder / self.depname
        arg.write_bytes(dep)
        dst = folder / self.anchor.name
        with Store(job or self.job, source or self.source, [arg], root) as store:
            result = store.load(dst)
            if result is None:
                dst.write_bytes(self.current)
                dst.with_suffix(".rmeta").write_bytes(self.meta)
                path = side(dst)
                path.write_text(f"{path}: compiler/beta/lib.rs {arg}\n")
                if bad:
                    raise RuntimeError("failed compiler")
                result = store.save(dst)
        self.assertEqual(dst.read_bytes(), self.current)
        self.assertEqual(dst.with_suffix(".rmeta").read_bytes(), self.meta)
        self.assertEqual(side(dst).read_text(), f"{side(dst)}: compiler/beta/lib.rs {arg}\n")
        self.assertEqual(dst.stat().st_nlink, 1)
        return result

    def test_offline_reader_rebuilds_members_and_rejects_a_wrong_receipt(self):
        from audit_stage1_cache import extract

        record = self.request(11, attempt="one") | {"metadata": sha(self.meta)}
        self.anchor.with_suffix(".rmeta").write_bytes(b"metadata")
        scratch = self.home / "scratch"
        scratch.mkdir()
        ctx = [self.root, scratch, None, self.anchor.parent]
        value, counts = extract(self.job, record, *ctx)
        self.assertEqual(value["archive"], sha(self.current))
        self.assertEqual(counts["borrowed_bytes"], record["borrowed"])
        self.assertEqual(counts["same_metadata"], 0)
        self.assertGreater(counts["borrowed_objects"], 0)
        self.assertFalse(list(scratch.iterdir()))
        with self.assertRaisesRegex(ValueError, "wrong cached result"):
            extract(self.job, record | {"archive": sha(b"bad")}, *ctx)

    def test_attempt_specific_isolation_and_same_inputs(self):
        a = self.request(8, attempt="job-a")
        b = self.request(9, attempt="job-b")
        self.assertEqual(a["key"], b["key"])
        self.assertEqual(b["cache"], "restored")

    def test_mixed_bucket_cannot_hide_stale_dependencies(self):
        base = Path("/work/buck-out")
        live = base / "job-a/art/root/cfg/node/lib.rmeta"
        prior = PATH_TOKEN + b"job-b/art/root/cfg/node/lib.rmeta"
        self.assertEqual(rebase_dep(prior, base, [live]), str(live).encode())
        for invalid in [
            prior + b" " + PATH_TOKEN + b"job-a/art/root/dep",
            PATH_TOKEN + b"../art/root/x",
            PATH_TOKEN + b"job-b/cache/key",
        ]:
            with self.assertRaises(ValueError):
                rebase_dep(invalid, base, [live])
        with self.assertRaises(ValueError):
            rebase_dep(prior, base, [live, base / "job-b/art/root/cfg/node/lib.rmeta"])
        # Rebinding a key cannot turn another target into our input.
        self.assertNotEqual(
            rebase_dep(prior.replace(b"cfg/", b"old/"), base, [live]), str(live).encode()
        )

    def test_concurrent_publisher_and_distinct_buck_output_roots(self):
        with ThreadPoolExecutor(8) as pool:
            events = list(pool.map(self.request, range(8)))
        self.assertEqual(sum(e["cache"] == "published" for e in events), 1)
        self.assertEqual(sum(e["cache"] == "restored" for e in events), 7)
        self.assertEqual(len({e["key"] for e in events}), 1)
        self.assertTrue(all(e["borrowed"] == len(b"same body") for e in events))

    def test_opaque_input_changes_and_scope_isolation(self):
        requests = [
            self.request(0),
            self.request(1, source=sha(b"edit")),
            self.request(2, dep=b"other metadata"),
            self.request(3, job=self.job | dict(domain=sha(b"fork-private"))),
            self.request(4, job=self.job | dict(argv=["compiler", "--opt-level=1"])),
            self.request(5, job=self.job | dict(env=self.job["env"] | dict(MODE="2"))),
            self.request(6, job=self.job | dict(profile="v2")),
        ]
        self.assertEqual(len({e["key"] for e in requests}), len(requests))
        self.assertTrue(all(e["cache"] == "published" for e in requests))
        self.assertEqual(self.request(7)["cache"], "restored")

    def test_failed_execution_leaves_no_cache_hit(self):
        with self.assertRaises(RuntimeError):
            self.request(0, bad=True)
        self.assertEqual(list(self.root.glob("*/ready")), [])
        self.assertEqual(self.request(1)["cache"], "published")

    def test_corruption_does_not_expose_partial_outputs(self):
        e = self.request(0)
        p = self.root / e["key"] / "ready/pack"
        p.chmod(0o600)
        p.write_bytes(p.read_bytes()[:-1])
        p.chmod(0o400)
        with self.assertRaises(ValueError):
            self.request(1)
        root = self.home / "1/buck-out"
        self.assertEqual([p.name for p in root.iterdir()], [self.depname])

    def test_symlink_and_wrong_domain(self):
        e = self.request(0)
        slot = self.root / e["key"] / "ready"
        index = slot / "index"
        body, tag = json.loads(index.read_bytes())
        self.assertEqual(body[:2], [FORMAT, e["key"]])
        index.chmod(0o600)
        index.write_text(json.dumps([body[:-1] + [{}], tag]))
        index.chmod(0o400)
        with self.assertRaises(ValueError):
            self.request(1)
        unsafe = self.home / "alias"
        unsafe.symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.request(2, job=self.job | dict(cache_root=str(unsafe)))

    def test_no_alias_collision(self):
        pair = ("name", sha(b"dependency"))
        with self.assertRaises(ValueError):
            key_for(self.job, self.source, [pair, pair])
        clone = copy.deepcopy(self.job)
        clone["cache_root"] = "/different-storage"
        self.assertEqual(
            key_for(clone, self.source, [pair]), key_for(self.job, self.source, [pair])
        )


class LinkCache(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.cache = self.home / "cache"
        self.cache.mkdir(mode=0o700)
        self.lib = self.home / "out/librustc_driver-0000000000000001.so"
        self.lib.parent.mkdir()
        self.lib.write_bytes(b"initial")
        self.dep = self.home / "out/libalpha-0000000000000002.rlib"
        self.job = dict(
            name="rustc_driver",
            profile="v1",
            cache_root=str(self.cache),
            original=str(self.lib),
            domain=sha(b"token"),
            dependencies=[str(self.dep)],
            packages=["compiler/rustc_driver"],
            external=[str(self.dep), str(self.dep.with_suffix(".rmeta"))],
            env={"PWD": str(self.home / "src")},
        )
        self.output = b"test-dylib" + b"X" * FRAME

    def request(self, i, *, source=b"tree", archive=b"new", metadata=b"meta"):
        root = self.home / str(i) / "buck-out"
        root.mkdir(parents=True)
        dep = root / self.dep.name
        dep.write_bytes(archive)
        meta = dep.with_suffix(".rmeta")
        meta.write_bytes(metadata)
        expected = f"{side(self.lib)}: compiler/rustc_driver/src/lib.rs {dep} {meta}\n"
        with LinkStore(self.job, sha(source), [dep], root) as slot:
            result = slot.load(self.lib)
            if result is None:
                self.lib.write_bytes(self.output)
                side(self.lib).write_text(expected)
                result = slot.save(self.lib)
        self.assertEqual(self.lib.read_bytes(), self.output)
        self.assertEqual(side(self.lib).read_text(), expected)
        return result

    def test_rmeta_and_rlib_and_root_all_key_the_link(self):
        events = [
            self.request(0),
            self.request(1, archive=b"other"),
            self.request(2, metadata=b"changed"),
            self.request(3, source=b"changed source"),
        ]
        self.assertEqual(len({e["key"] for e in events}), 4)
        self.assertTrue(all(e["cache"] == "published" for e in events))
        self.assertEqual(self.request(4)["cache"], "restored")

    def test_restore_replaces_private_names_without_writing_through(self):
        self.request(0)
        self.lib.write_bytes(b"prior")
        alias = self.home / "cargo-alias"
        alias.hardlink_to(self.lib)
        self.assertEqual(self.request(1)["cache"], "restored")
        self.assertEqual(alias.read_bytes(), b"prior")
        self.assertEqual(self.lib.stat().st_nlink, 1)

    def test_bad_pack_cannot_change_the_active_link_or_dep_info(self):
        result = self.request(0)
        pack = self.cache / result["key"] / "ready/pack"
        pack.chmod(0o600)
        pack.write_bytes(pack.read_bytes()[:-3])
        pack.chmod(0o400)
        self.lib.write_bytes(b"prior")
        before = side(self.lib).read_bytes()
        with self.assertRaises(ValueError):
            self.request(1)
        self.assertEqual(self.lib.read_bytes(), b"prior")
        self.assertEqual(side(self.lib).read_bytes(), before)

    def test_frame_lengths_are_bounded(self):
        self.lib.write_bytes(self.output)
        info, data = pack_link(self.lib, b"dep")
        for bad in [
            dict(size=1 << 40),
            dict(frames=[0, 0]),
            dict(frames=[-1, 2]),
            dict(dsize=0),
        ]:
            with self.assertRaises(ValueError):
                decode_link(info | bad, data, self.home / "pending")
        self.assertFalse((self.home / "pending").exists())
