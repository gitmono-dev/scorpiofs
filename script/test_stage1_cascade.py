import unittest

from report_stage1_cascade import partition, verify_private_pair


def event(name, key, source="f", hit=False):
    return dict(
        cache="restored" if hit else "published",
        role="downstream",
        name=name,
        key=key * 64,
        source=source * 64,
        archive="1" * 64,
        metadata="2" * 64,
        inputs=2,
    )


class Propagation(unittest.TestCase):
    def test_an_unchanged_crate_can_require_new_binary_inputs(self):
        old = {
            (1, name): event(name, key) for name, key in zip(("lib", "alpha", "beta"), "abc")
        }
        new = {
            (1, "lib"): event("lib", "a", hit=True),
            (1, "alpha"): event("alpha", "e", "0"),
            (1, "beta"): event("beta", "d"),
            (2, "extra"): event("extra", "0"),
        }
        rows = partition(old, new, exact=False)
        self.assertEqual(
            {r["crate"]: r["reason"] for r in rows},
            {
                "lib": "restored",
                "alpha": "changed_package",
                "beta": "same_source_different_inputs",
                "extra": "additional_action",
            },
        )
        with self.assertRaisesRegex(ValueError, "different shared frontier"):
            partition(old, new, exact=True)

    def test_mismatched_result_or_scope_is_not_a_hit(self):
        old = {(1, "alpha"): event("alpha", "a")}
        hit = event("alpha", "a", hit=True)
        self.assertEqual(partition(old, {(1, "alpha"): hit}, exact=True)[0]["supplier_step"], 1)
        for patch in (
            dict(key="c" * 64),
            dict(archive="9" * 64),
            dict(metadata="8" * 64),
            dict(source="c" * 64),
            dict(cache="published"),
        ):
            with self.assertRaises(ValueError):
                partition(old, {(1, "alpha"): {**hit, **patch}}, exact=False)

    def test_a_result_may_have_been_published_at_another_step(self):
        old = {(1, "alpha"): event("alpha", "a")}
        later = {(2, "alpha"): event("alpha", "a", hit=True)}
        self.assertEqual(partition(old, later, exact=False)[0]["supplier_step"], 1)

    def test_links_are_not_counted_as_ordinary_unchanged_sources(self):
        old = event("rustc_driver", "a")
        del old["metadata"]
        pos = (3, "rustc_driver")
        rows = partition({pos: old}, {pos: dict(old, key="b" * 64)}, exact=False)
        self.assertEqual(rows[0]["reason"], "link_rebuilt")
        self.assertIsNone(rows[0]["same_metadata"])

    def test_disjoint_proof_compares_both_private_outputs_and_public_frontier(self):
        ref = dict(
            tree=1,
            commit=2,
            driver=3,
            projection=4,
            crates=["beta"],
            files=5,
            schedule="every",
            public_restored=["beta", "alpha"],
        )
        old = dict(
            ref,
            private_inputs=["u", "v"],
            leaf=[11, 12],
            revisions=[1, 1],
            dirty=["alpha", "beta"],
            public_restored=[],
        )
        hit = dict(old, dirty=[], public_restored=ref["public_restored"])
        self.assertEqual(verify_private_pair([ref], [old], [hit], {"other"}), 2)
        for patch in (
            dict(driver=1),
            dict(public_restored=["beta"]),
            dict(leaf=[1, 2]),
            dict(dirty=["new"]),
            dict(private_inputs=["u", "wrong"]),
        ):
            with self.assertRaises(ValueError):
                verify_private_pair([ref], [old], [dict(hit, **patch)], set())
        with self.assertRaisesRegex(ValueError, "input overlap"):
            verify_private_pair([ref], [old], [hit], {"u"})
        with self.assertRaisesRegex(ValueError, "repeated private"):
            verify_private_pair([ref] * 2, [old] * 2, [hit] * 2, set())
