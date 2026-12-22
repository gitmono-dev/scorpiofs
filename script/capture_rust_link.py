#!/usr/bin/python3 -I
"""rustc linker adapter for the frozen stage1 target. Capture, do not run, cc."""

import base64
import json
import os
from pathlib import Path
import sys


def capture(argv, root, lib):
    if argv.count("-o") != 1 or argv[0] != "-m64" or "-fuse-ld=lld" not in argv:
        raise ValueError("expected the pinned x86-64 Rust linker profile")
    objs = []
    flags = []
    for i, arg in enumerate(argv):
        p = Path(arg)
        if not arg or arg[0] in ("@", "$") or "\n" in arg:
            raise ValueError("unsupported argument")
        if i and argv[i - 1] == "-o":
            if p.resolve().parent != root:
                raise ValueError("output escaped work dir")
            flags.append("$output")
        elif p.suffix == ".o":
            if not p.is_absolute() or not p.resolve().is_relative_to(root):
                raise ValueError("unexpected native object")
            flags.append("$obj" + str(len(objs)))
            objs.append(base64.b64encode(p.read_bytes()).decode("ascii"))
        elif p.suffix == ".so":
            if not p.samefile(lib):
                raise ValueError("unexpected shared library")
            flags.append("$provider")
        elif i and argv[i - 1] == "-L" and p.name == "raw-dylibs":
            if not p.resolve().is_relative_to(root) or any(p.iterdir()):
                raise ValueError("unexpected raw dylib inputs")
            flags.pop()
        elif str(root) in arg or (p.is_absolute() and not p.exists()):
            raise ValueError("unbound linker input")
        else:
            flags.append(arg)
    if (
        len(objs) != 2
        or flags[1:3] != ["$obj0", "$obj1"]
        or flags.count("$provider") != 1
        or flags.index("$provider") < 3
    ):
        raise ValueError("expected symbols and one codegen unit before the driver")
    # Unresolved references must be introduced before loading the DSO. Putting
    # the private object last makes LLD's symbol order depend on unrelated exports.
    flags.insert(3, "$private")
    return dict(argv=flags, objects=objs)


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    result = capture(sys.argv[1:], root, Path(os.environ["SCORPIO_LINK_INPUT"]))
    (root / "captured.json").write_text(json.dumps(result))
