import json
import os
import sys
from pathlib import Path
import tempfile
import subprocess as sp

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
mode = sys.argv[1]
if mode != "driver" and os.environ.get("SCORPIO_MOUNTED") != "yes":
    os.environ["SCORPIO_MOUNTED"] = "yes"
    os.execv(
        "/usr/bin/unshare",
        [
            "unshare",
            "--map-current-user",
            "--mount",
            "--keep-caps",
            "--propagation",
            "private",
            "/usr/bin/python3",
            "-I",
            "-B",
            *sys.argv,
        ],
    )
with tempfile.TemporaryDirectory() as tmp, (root / "logs" / str(os.getpid())).open("wb") as log:
    os.dup2(log.fileno(), 1)
    if mode != "driver":
        plan = json.loads(
            Path(
                sys.argv[2] if mode == "leaf" else sys.argv[sys.argv.index("--plan") + 1]
            ).read_bytes()
        )
        main = (
            Path(plan["src"] if mode == "leaf" else plan["recipe"]["src"])
            / "compiler/rustc/src/main.rs"
        )
        private = Path(plan["workspace"]) / "compiler/rustc/src/main.rs"
        assert private.read_text() == (
            plan["source"] if mode == "leaf" else plan["edits"][0]["leaf"]
        )
        if mode != "leaf":
            p = Path(tmp) / "main.rs"
            p.write_bytes(main.read_bytes())
        else:
            p = private
        sp.run(["/usr/bin/mount", "--bind", p, main], check=True)
    log.write(
        json.dumps(
            dict(runner="driver" if mode == "driver" else int(Path(plan["workspace"]).name))
        ).encode()
        + b"\n"
    )
    log.flush()
    if mode in ("driver", "leaf"):
        from stage1_action import main
    else:
        from rustc_batch import main
    main()
