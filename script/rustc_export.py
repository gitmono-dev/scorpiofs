#!/usr/bin/env python3
"""Export one verified executable and its matching Rust library for private use."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_action as action
from crate_session import CrateStore, stamp, unpack
from crate_chunks import family


def component(name):
    if not name or name in (".", "..") or name != Path(name).name:
        raise ValueError("expected a filename")
    return name


def export(store, results, target, index, dest, name):
    """Copy and hash the selected pair. Never link a shared inode into an export."""
    if (index < 0 or os.path.lexists(dest) or dest.resolve().is_relative_to(store.root)
            or dest.resolve().is_relative_to(results.resolve(strict=True))):
        raise ValueError("expected a fresh output outside cache and results")
    record = json.loads((results / "manifest.json").read_bytes())["targets"][target]
    archive = results / component(record["file"])
    if action.digest(archive) != record["sha256"]:
        raise ValueError("session archive changed")
    with zipfile.ZipFile(archive) as z, tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        row = json.loads(z.read("manifest.json"))[index]
        dep = row["dependency"]
        if (dep["context"] != action.key(store.context)
                or not re.fullmatch("[a-f0-9]{64}", dep["key"])):
            raise ValueError("wrong trust scope, host or platform")
        root = action.private(store.root / "crates")
        slot = action.private(root / dep["key"])
        libname = component(dep["name"])
        stage = Path(tmp) / "pair"
        (stage / "bin").mkdir(parents=True)
        (stage / "lib").mkdir()
        stage.chmod(0o700)
        exe = stage / "bin" / component(name)
        with z.open(f"bin/{index}") as src, exe.open("xb") as out:
            shutil.copyfileobj(src, out)
        if action.digest(exe) != row["leaf"]["sha256"]:
            raise ValueError("invalid executable")
        exe.chmod(0o700)
        output = stage / "lib" / libname
        if os.path.lexists(slot / "ready"):
            ready = action.private(slot / "ready")
            library = ready / libname
            token = stamp(library)
            if (json.loads((ready / "manifest").read_bytes())
                    != action.record(dep["key"], dep["sha256"], 0o400)):
                raise ValueError("unexpected library manifest")
            action.copy_out(library, output, dep["sha256"], 0o600)
            if stamp(library) != token:
                raise ValueError("library changed during export")
        else:
            unpack(slot, libname, output, dep["sha256"], group=family(store.context, libname))
            output.chmod(0o600)
        (stage / "receipt.json").write_text(json.dumps(row))
        stage.rename(dest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("cache", "results", "output"):
        p.add_argument("--" + arg, type=Path, required=True)
    for arg in ("scope", "platform", "target"):
        p.add_argument("--" + arg, required=True)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--name", default="app")
    args = p.parse_args()
    store = CrateStore(args.cache, args.scope, args.platform)
    export(store, args.results, args.target, args.index, args.output, args.name)


if __name__ == "__main__":
    main()
