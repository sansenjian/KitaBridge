"""Standalone supervisor sent to an existing Linux workspace on job submission."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def publish(folder, state):
    tmp = folder / "status.tmp"
    tmp.write_text(json.dumps(state), encoding="utf8")
    # A concurrent reader may briefly prevent replacement on Windows.
    for attempt in range(6):
        try:
            tmp.replace(folder / "status.json")
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 5:
                raise
            time.sleep(0.02)


def run(folder, spec):
    state = {"state": "running", "started": time.time(), "pid": os.getpid()}
    output = folder / "out"
    publish(folder, state)
    try:
        with (folder / "job.log").open("ab") as log:
            process = subprocess.Popen(spec["argv"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       start_new_session=True, env=dict(os.environ, KITABRIDGE_OUTPUT_DIR=str(output)))
            try:
                rc = process.wait(timeout=spec.get("timeout"))
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(process.pid, sig)
                        except ProcessLookupError:
                            break
                        if sig == signal.SIGTERM:
                            time.sleep(2)
                else:
                    process.kill()
                process.wait()
                state.update(state="timeout")
                return
        state.update(rc=rc, state="paused" if rc == 75 else "failed")
        if rc == 0:
            artifacts = []
            for name in spec["outputs"]:
                path = (output / name).resolve(strict=True)
                if output not in path.parents or not path.is_file():
                    raise ValueError("unsafe output")
                h = hashlib.sha256()
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                artifacts.append(dict(name=name, size=path.stat().st_size, sha256=h.hexdigest()))
            state.update(state="completed", outputs=artifacts)
    except Exception:
        state.update(state="failed", error="missing_artifact" if state.get("rc") == 0 else "launch_failed")
    finally:
        state["ended"] = time.time()
        publish(folder, state)


if __name__ == "__main__":
    run(Path(sys.argv[1]), json.load(sys.stdin))
