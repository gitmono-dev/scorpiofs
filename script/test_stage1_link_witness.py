"""Diagnostic equivalence must not hide any other change or affect a cache key."""

import unittest

from stage1_link_witness import compare
from stage1_object import key_for, sha

STEM = "rustc_example-0123456789abcdef"
CODEGEN = STEM.encode() + b"." + b"5" * 25 + b"."


def member(name, body):
    return (
        name.ljust(16)
        + b"0".ljust(12)
        + b"0".ljust(6) * 2
        + b"644".ljust(8)
        + str(len(body)).encode().ljust(10)
        + b"\x60\n"
        + body
        + (b"\n" if len(body) % 2 else b"")
    )


def archive(token=b"0abcdef", other=None, obj=b"same", symbols=b"s", metadata=b"m", extra=None):
    name = CODEGEN + token + b".rcgu.o"
    linked = CODEGEN + (other if other is not None else token) + b".rcgu.o"
    table = name + b"/\n"
    parts = member(b"/0", obj)
    if extra is not None:
        parts += member(b"/" + str(len(table)).encode(), extra)
        table += b"123456780abcdef0-RustWrapper.o/\n"
    return (
        b"!<arch>\n"
        + member(b"/", symbols)
        + member(b"//", table)
        + member(b"lib.rmeta/", metadata)
        + member(b"lib.rmeta-link/", b"\x7fELF" + linked)
        + parts
    )


class LinkWitnessTests(unittest.TestCase):
    def test_only_invocation_names_differ_real_keys_stay_distinct(self):
        a, b = archive(), archive(b"1defabc")
        self.assertEqual(compare(a, b, STEM)["members"], 1)

        def driver_key(content):
            return key_for({"name": "rustc_driver"}, "0" * 64, [("dep.rlib", sha(content))])

        self.assertNotEqual(driver_key(a), driver_key(b))
        self.assertEqual(compare(a, a, STEM)["actual_nonce"], "0abcdef")

    def test_reject_changes_to_regular_or_special_members(self):
        for other in (
            archive(obj=b"else"),
            archive(symbols=b"r"),
            archive(metadata=b"n"),
            archive(other=b"1abcdef"),
            archive(token=b"!abcdef"),
            archive()[:-1],
            archive() + b"h",
        ):
            with self.assertRaises(ValueError):
                compare(archive(), other, STEM)
        with self.assertRaises(ValueError):
            compare(archive(extra=b"1234"), archive(b"1abcdef", extra=b"1235"), STEM)

    def test_real_object_name_lookalike_must_match_exactly(self):
        left = archive(obj=CODEGEN + b"0abcdef.rcgu.o")
        right = archive(b"1abcdef", obj=CODEGEN + b"1abcdef.rcgu.o")
        with self.assertRaises(ValueError):
            compare(left, right, STEM)


if __name__ == "__main__":
    unittest.main()
