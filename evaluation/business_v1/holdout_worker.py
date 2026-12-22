"""Filesystem boundary for the staged evaluation-only Worker."""
import json
import os
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit


def install_boundary():
    stage = Path(__file__).resolve().parents[2]
    task = Path.cwd().resolve()
    runtime = Path(sys.base_prefix).resolve()
    packages = (Path(sys.prefix) / "Lib" / "site-packages").resolve()
    roots = (stage, task, runtime, packages)
    # Do not preserve repository or user-site import paths.
    sys.path[:] = [item for item in sys.path if item and any(
        Path(item).resolve().is_relative_to(root) for root in roots)]

    def verify(path, access=roots):
        if isinstance(path, int):
            return  # already-open protocol and SQLite handles
        if path is None:
            path = "."
        if not any(Path(os.fsdecode(path)).resolve().is_relative_to(root) for root in access):
            raise PermissionError("HOLDOUT_WORKER_PATH_DENIED")

    def audit(event, args):
        if event == "open":
            flags = args[2]
            writing = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            verify(args[0], (task,) if writing else roots)
        elif event == "sqlite3.connect":
            path = os.fsdecode(args[0])
            if path == ":memory:":
                return
            if path.startswith("file:"):
                target = urlsplit(path)
                if target.netloc:
                    raise PermissionError("HOLDOUT_WORKER_REMOTE_DB_DENIED")
                path = unquote(target.path)
                if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
                    path = path[1:]
            verify(path, (task,))
        elif event in {"os.listdir", "os.scandir"}:
            verify(args[0])
        elif event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen",
                       "os.system", "os.startfile", "os.exec", "os.posix_spawn"}:
            raise PermissionError("HOLDOUT_WORKER_OUTBOUND_DENIED")

    sys.addaudithook(audit)


def probe(public, scoring):
    def denied(operation):
        try:
            operation()
        except PermissionError:
            return True
        return False

    canary = Path(scoring)
    proof = {
        "input_readable": Path(public).read_text(encoding="utf-8") == "allowed input",
        "score_file_denied": denied(canary.read_bytes),
        "score_directory_denied": denied(lambda: list(canary.parent.iterdir())),
        "scoring_import_absent": not (Path(__file__).parent / "scorer.py").exists(),
        "fixture_tree_absent": not (Path(__file__).parent / "fixtures").exists(),
    }
    print(json.dumps(proof), flush=True)
    if not all(proof.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    install_boundary()
    if len(sys.argv) == 3:
        probe(*sys.argv[1:])
    else:
        from .eval_worker import main

        main()
