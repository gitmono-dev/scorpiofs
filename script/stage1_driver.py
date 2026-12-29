"""Select the public rustc_driver library in a sealed, trusted stage1 view.

The caller supplies the final Cargo invocation from the matching x.py build.
Never infer it from ambient environment variables or a mutable checkout.
"""
from pathlib import Path

import build_action as action


def _option(argv, name):
    if argv.count(name) != 1 or argv[-1] == name:
        raise ValueError("missing or ambiguous stage1 option " + name)
    return argv[argv.index(name) + 1]


class DriverBuild:
    def __init__(self, session, *, argv, env, profile, strip_debug):
        src, out = session.src, session.out
        original = session.producer
        if (not isinstance(profile, str) or not profile or
                original[1:3] != ["x.py", "build"] or _option(original, "--stage") != "1"
                or original[-1] != "compiler/rustc" or _option(original, "--build-dir") != str(out)):
            raise ValueError("expected a pinned x.py stage1 compiler build")
        if (not isinstance(argv, list) or len(argv) < 3 or argv[1] != "build"
                or not all(isinstance(s, str) for s in argv)
                or "--locked" not in argv or "--profile=release" not in argv):
            raise ValueError("expected locked release Cargo build")
        if len(argv) != len(set(argv)) or any(
                s.startswith(("--package", "-p", "--workspace", "--lib", "--bin", "--all",
                              "--exclude", "--config", "--target-dir", "--build-dir",
                              "--manifest-path=", "--target=", "--example", "--test", "--bench"))
                or s == "--" for s in argv[2:]):
            raise ValueError("unexpected Cargo selection or layout override")
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                               for k, v in env.items()):
            raise ValueError("expected a complete producer environment")
        host = _option(argv, "--target")
        root = out / host / "stage1-rustc"
        manifest = src / "compiler/rustc/Cargo.toml"
        if (Path(host).name != host or not host or host in (".", "..")
                or env.get("CFG_COMPILER_HOST_TRIPLE") != host
                or env.get("CFG_COMPILER_BUILD_TRIPLE") != host
                or env.get("RUSTC_STAGE") != "0" or env.get("CARGO_NET_OFFLINE") != "true"
                or env.get("PWD") != str(src) or _option(argv, "--manifest-path") != str(manifest)
                or env.get("CARGO_TARGET_DIR") != str(root)
                or env.get("CARGO_BUILD_BUILD_DIR") != str(root)
                or env.get("RUSTC_REAL") != session.argv[0]
                or env.get("RUSTC") != env.get("RUSTC_WRAPPER")
                or not session.library.is_relative_to(root / host / "release")
                or not session.library.name.startswith("librustc_driver-")
                or session.library.suffix != ".so"):
            raise ValueError("incompatible stage1 view")
        if not env.get("RUSTC"):
            raise ValueError("missing bootstrap wrapper")
        if type(strip_debug) is not bool or (strip_debug and (
                not session.strip_debug or host != "x86_64-unknown-linux-gnu")):
            raise ValueError("expected an explicit compatible driver strip policy")
        self.strip_debug = strip_debug
        tools = [Path(argv[0]), Path(env["RUSTC"])]
        if any(not p.is_absolute() or not p.is_relative_to(out) or ".." in p.parts
               for p in tools) or tools[0].name != "cargo":
            raise ValueError("expected the stage1 view's own Cargo and wrapper")
        self.files = [*tools, manifest, src / "compiler/rustc_driver/Cargo.toml",
                      src / "Cargo.lock", Path(_option(original, "--config"))]
        if strip_debug:
            self.files.append(Path(session.strip_debug))
        self.argv = [*argv, "-p", "rustc-main", "-p", "rustc_driver", "--lib"]
        self.env = dict(env)
        self.pins = self.fingerprints()
        self.identity = ["stage1-driver-v2", profile, self.argv, self.env, self.pins,
                         session.strip_debug if strip_debug else None]

    def fingerprints(self):
        return [action.digest(path.resolve(strict=True)) for path in self.files]

    def verify(self):
        if self.fingerprints() != self.pins:
            raise ValueError("stage1 producer inputs changed")
