"""Self-contained runner embedded in a private Kaggle notebook."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4


class KaggleBatch:
    def __init__(self, stages, sources):
        self.stages, self.sources = stages, sources
        self.session = uuid4().hex
        self.root = Path.cwd().resolve() / ("kitabridge-" + self.session[:12])
        self.root.mkdir()
        self.results = {}
        self.next_stage = 0
        print("Batch ready:", self.root, "kernel PID", os.getpid(), flush=True)

    def _task(self, task, slot):
        key = task["id"]
        if any(self.results[dep]["state"] != "completed" for dep in task.get("needs", [])):
            return dict(id=key, state="skipped")
        out = self.root / key
        out.mkdir()
        env = dict(os.environ, KITABRIDGE_BATCH_DIR=str(self.root), KITABRIDGE_TASK_ID=key,
                   KITABRIDGE_OUTPUT_DIR=str(out), KITABRIDGE_SESSION=self.session)
        if slot is not None:
            raw = env.get("CUDA_VISIBLE_DEVICES")
            if raw is not None:
                devices = [d.strip() for d in raw.split(",") if d.strip()]
            else:
                try:
                    out_gpu = subprocess.check_output(["nvidia-smi", "-L"], text=True, timeout=10)
                    count = sum(1 for line in out_gpu.splitlines() if line.strip().startswith("GPU "))
                    devices = [str(i) for i in range(count)]
                except (OSError, subprocess.SubprocessError):
                    devices = []
            if slot >= len(devices):
                return dict(id=key, state="failed", error="missing_gpu_slot")
            env["CUDA_VISIBLE_DEVICES"] = devices[slot]
        start = time.monotonic()
        info = dict(id=key, state="failed", gpu_slot=slot)
        with tempfile.TemporaryDirectory() as tmp, (out / "task.log").open("wb") as log:
            script = Path(tmp) / "task.py"
            script.write_text(self.sources[task["script"]], encoding="utf8")
            cmd = [sys.executable, "-u", str(script), *task.get("args", [])]
            with subprocess.Popen(cmd, cwd=out, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=subprocess.STDOUT, start_new_session=True) as proc:
                try:
                    info["rc"] = proc.wait(timeout=task.get("timeout"))
                except subprocess.TimeoutExpired:
                    info["state"] = "timeout"
                finally:
                    if proc.poll() is None:
                        try:
                            if os.name == "posix":
                                os.killpg(proc.pid, signal.SIGKILL)
                            else:
                                proc.kill()
                        except ProcessLookupError:
                            pass
        if info.get("rc") == 0:
            for name in task.get("outputs", []):
                path = (out / name).resolve()
                if out not in path.parents or not path.is_file():
                    info["error"] = "missing_output"
                    break
            else:
                info["state"] = "completed"
        info["seconds"] = round(time.monotonic() - start, 3)
        return info

    def run(self, index):
        if index != self.next_stage:
            raise ValueError("Run stages in order. Re-run setup to start a new batch.")
        stage = self.stages[index]
        with ThreadPoolExecutor(max_workers=len(stage)) as pool:
            futures = [pool.submit(self._task, task, i if len(stage) == 2 else None)
                       for i, task in enumerate(stage)]
            for task, future in zip(stage, futures):
                try:
                    result = future.result()
                except Exception as exc:
                    result = dict(id=task["id"], state="failed", error=type(exc).__name__)
                self.results[task["id"]] = result
                print(json.dumps(result), flush=True)
        self.next_stage += 1
        state = "running"
        if self.next_stage == len(self.stages):
            state = "completed" if all(r["state"] == "completed" for r in self.results.values()) else "partial"
        report = dict(state=state, session=self.session, kernel_pid=os.getpid(), tasks=self.results)
        temp = self.root / "batch.tmp"
        temp.write_text(json.dumps(report, indent=2), encoding="utf8")
        temp.replace(self.root / "batch.json")
        print("Batch", self.root.name, state, "kernel PID", os.getpid(), flush=True)
