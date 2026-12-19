"""Scoped, local crate sharing for a pinned Linux rustc leaf build.

Use inside an exclusive, already verified build_view. The caller owns the
complete closure of immutable inputs and the explicit, fixed compiler plan.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time

import build_action as action


def stamp(path):
    st = action.regular(path)
    if st.st_nlink != 1 or st.st_mode & 0o222:
        raise ValueError("expected a sealed crate without writable aliases")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class CrateStore:
    """Return a verified, read-only dependency path. Never lend it as an output."""

    def __init__(self, cache, scope, platform):
        if not scope or not platform or not cache.is_absolute():
            raise ValueError("expected a private cache, scope and platform")
        self.root = action.private(action.private(cache) / action.key(scope), True)
        self.context = ["scorpio-crate-v1", scope, platform, list(os.uname()),
                        os.geteuid(), os.getegid()]
        self.last = None

    def require(self, recipe, name, produce):
        if Path(name).name != name or not name.endswith((".so", ".rlib", ".rmeta")):
            raise ValueError("expected a single Rust library filename")
        key = action.key([self.context, recipe, name])
        if self.last and self.last[0] == key:
            _, path, token, sha = self.last
            if stamp(path) != token:
                raise ValueError("crate changed in an active session")
            return path, dict(key=key, sha256=sha, status="resident", wait_s=0)

        store = action.private(self.root / "crates", True)
        slot = action.private(store / key, True)
        ready = slot / "ready"
        path = ready / name
        start = time.monotonic()
        status = "hit"
        fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.lexists(ready):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    status = "joined"
                    fcntl.flock(fd, fcntl.LOCK_EX)
            wait = time.monotonic() - start
            if not os.path.lexists(ready):
                original = produce()
                sha = action.digest(original)
                with tempfile.TemporaryDirectory(dir=slot) as scratch:
                    stage = Path(scratch) / "next"
                    stage.mkdir(mode=0o700)
                    blob = stage / name
                    shutil.copyfile(original, blob)
                    if action.digest(blob) != sha:
                        raise ValueError("crate changed during publication")
                    blob.chmod(0o400)
                    (stage / "manifest").write_bytes(action.encode(action.record(key, sha, 0o400)))
                    stage.rename(ready)
                status = "executed"
        finally:
            os.close(fd)
        # Concurrent readers hash their own view outside the producer lock.
        action.private(ready)
        manifest = ready / "manifest"
        if action.regular(manifest).st_size > 1024:
            raise ValueError("oversized crate manifest")
        token = stamp(path)
        if status != "executed":
            sha = action.digest(path)
        if (json.loads(manifest.read_bytes()) != action.record(key, sha, 0o400)
                or stamp(path) != token):
            raise ValueError("crate verification failed")
        self.last = key, path, token, sha
        return path, dict(key=key, sha256=sha, status=status, wait_s=wait)


def existing(root, relative):
    if not relative or any(p in ("", ".", "..") for p in relative.split("/")):
        raise ValueError("expected a normalized relative file")
    path = root / relative
    if path.resolve(strict=True) != path:
        raise ValueError("unexpected symlink in plan")
    action.regular(path)
    return path


class RustcSession:
    """One shared library and one private executable with a stable crate graph."""

    def __init__(self, store, src, out, producer, library, leaf, argv, binary, env,
                 leaf_env, common_files, adaptive=True, strip_debug=None):
        self.store = store
        self.src, self.out = src.resolve(strict=True), out.resolve(strict=True)
        if (store.root.is_relative_to(self.src) or store.root.is_relative_to(self.out)
                or self.src.is_relative_to(store.root) or self.out.is_relative_to(store.root)):
            raise ValueError("keep shared storage outside the private view")
        self.library = existing(self.out, library)
        self.leaf = existing(self.src, leaf)
        self.clean = self.leaf.read_bytes()
        self.common = {p: existing(self.src, p) for p in common_files}
        if not self.common or self.leaf in self.common.values():
            raise ValueError("expected disjoint shared and private sources")
        self.producer, self.argv = list(producer), list(argv)
        if (not binary or Path(binary).name != binary or binary in (".", "..")
                or not Path(argv[0]).is_absolute() or not Path(producer[0]).is_absolute()
                or argv.count("--out-dir") != 1 or leaf not in argv):
            raise ValueError("unsupported leaf plan")
        self.binary = binary
        self.output_arg = self.argv.index("--out-dir") + 1
        self.extern_arg, = [i for i, v in enumerate(argv)
                            if i and argv[i-1] == "--extern" and v.endswith("=" + str(self.library))]
        self.env, self.leaf_env = dict(env), dict(env, **leaf_env)
        self.adaptive = adaptive
        self.tools = [Path(x[0]) for x in (self.producer, self.argv)]
        self.strip_debug = strip_debug
        if strip_debug:
            if not Path(strip_debug).is_absolute():
                raise ValueError("expected an absolute strip tool")
            self.tools.append(Path(strip_debug))
        self.pins = self.check_tools()
        self.shared = [self.producer, self.env, self.pins, library, leaf,
                       hashlib.sha256(self.clean).hexdigest(), str(self.src), str(self.out)]
        self.plan = action.key([self.argv, self.leaf_env, self.pins, self.binary, self.strip_debug])

    def check_tools(self):
        return [action.digest(p.resolve(strict=True)) for p in self.tools]

    def build(self, common, leaf, dest):
        if (common.keys() != self.common.keys() or os.path.lexists(dest)
                or dest.resolve().is_relative_to(self.store.root)):
            raise ValueError("invalid source set or output destination")
        if self.pins != self.check_tools():
            raise ValueError("compiler or producer changed")
        for rel, data in common.items():
            path = self.common[rel]
            if path.read_bytes() != data:
                path.write_bytes(data)
        inputs = {k: action.digest(p) for k, p in self.common.items()}
        if any(p.read_bytes() != common[k] for k, p in self.common.items()):
            raise ValueError("shared input changed")

        def produce():
            # Never expose a fork's private main to a shared producer.
            if self.leaf.read_bytes() != self.clean:
                self.leaf.write_bytes(self.clean)
            previous = action.regular(self.library)
            subprocess.run(self.producer, env=self.env, cwd=self.src, check=True)
            if (self.pins != self.check_tools() or self.leaf.read_bytes() != self.clean
                    or any(action.digest(p) != inputs[k] for k, p in self.common.items())):
                raise ValueError("producer inputs changed")
            current = action.regular(self.library)
            if ((current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns)
                    == (previous.st_dev, previous.st_ino, previous.st_mtime_ns, previous.st_ctime_ns)):
                raise ValueError("producer left the old library untouched")
            return self.library

        lib, info = self.store.require([self.shared, inputs], self.library.name, produce)
        self.leaf.write_bytes(leaf)
        leaf_sha = action.digest(self.leaf)
        key = action.key(["scorpio-leaf-v1", self.store.context, self.plan, info["key"],
                          info["sha256"], leaf_sha])
        with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
            def compile_leaf():
                args = self.argv.copy()
                args[self.output_arg] = str(Path(temp).resolve())
                args[self.extern_arg] = args[self.extern_arg].split("=", 1)[0] + "=" + str(lib)
                subprocess.run(args, env=self.leaf_env, cwd=self.src, check=True)
                result = Path(temp) / self.binary
                if self.strip_debug:
                    action.inspect_output(result)
                    subprocess.run([self.strip_debug, "--strip-debug", result.resolve()],
                                   env=self.leaf_env, cwd=self.src, check=True)
                if self.pins != self.check_tools() or action.digest(self.leaf) != leaf_sha:
                    raise ValueError("leaf inputs changed")
                return result, *action.inspect_output(result)

            root = self.store.root
            if self.adaptive:
                status, sha, wait = action.adaptive(root, key, self.plan, dest, compile_leaf)
            else:
                objects = action.private(root / "objects", True)
                slot = action.private(action.private(root / "actions", True) / key, True)
                status, sha, wait = action.acquire(slot, objects, dest, compile_leaf)
        return lib, dict(dependency=dict(info, name=lib.name, context=action.key(self.store.context)),
                         leaf=dict(key=key, sha256=sha, status=status, wait_s=wait))
