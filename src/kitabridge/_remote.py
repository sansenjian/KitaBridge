"""Standard-library RPCs. One request per isolated remote Python process."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


def child(root, name):
    parts = name.split("/")
    if any(p in ("", ".", "..") or "\\" in p or ":" in p for p in parts):
        raise ValueError
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError
    if root not in path.resolve().parents:
        raise ValueError
    return path


def info(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return dict(size=path.stat().st_size, sha256=h.hexdigest())


def inspect_job(folder):
    status = folder / "status.json"
    for attempt in range(6):
        try:
            state = json.loads(status.read_text(encoding="utf8"))
            break
        except FileNotFoundError:
            return {"state": "unknown"}
        except PermissionError:
            if sys.platform != "win32" or attempt == 5:
                raise
            time.sleep(0.02)
    if state["state"] == "running" and sys.platform == "linux":
        try:
            process = Path("/proc") / str(state["pid"])
            if os.fsencode(folder) not in (process / "cmdline").read_bytes().split(b"\0"):
                state["state"] = "unknown"
        except OSError:
            state["state"] = "unknown"
    return state


def job(root, p):
    key = p["id"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", key):
        raise ValueError
    folder = child(root, ".kitabridge/jobs/" + key)
    marker = folder / "request.json"
    if not folder.exists() and p["op"] == "submit":
        spec = p["spec"]
        work = child(root, spec["cwd"]) if spec.get("cwd") else root
        if not work.is_dir():
            raise ValueError
        try:
            folder.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            pass
        else:
            (folder / "out").mkdir()
            temp = folder / "request.tmp"
            temp.write_text(json.dumps(dict(target=p["target"], digest=p["digest"])), encoding="utf8")
            temp.replace(marker)
            with (folder / "job.log").open("ab") as log:
                proc = subprocess.Popen([sys.executable, "-I", "-c", p["worker"], str(folder)],
                                        cwd=work, stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
                with proc.stdin:
                    proc.stdin.write(json.dumps(spec).encode())
            return {"state": "submitted", "pid": proc.pid}
    if not marker.exists():
        return {"state": "unknown"}
    stored = json.loads(marker.read_text(encoding="utf8"))
    if stored["target"] != p["target"] or p.get("digest", stored["digest"]) != stored["digest"]:
        raise FileExistsError
    if p["op"] == "logs":
        with child(folder, "job.log").open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 65536))
            return {"text": f.read().decode("utf8", "replace")}
    return inspect_job(folder)


def handle(p):
    root = Path(p["root"]).resolve(strict=True)
    op = p["op"]
    if not root.is_dir():
        raise ValueError
    if op == "doctor":
        return dict(ready=True, python=sys.version.split()[0], free_bytes=shutil.disk_usage(root).free)
    if op == "exec_batch":
        deadline = time.monotonic() + p["timeout"]
        results = []
        for index, argv in enumerate(p["commands"]):
            start = time.monotonic()
            remaining = deadline - start
            try:
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, 0)
                item = handle(dict(p, op="exec", argv=argv, timeout=remaining))
            except subprocess.TimeoutExpired:
                item = dict(rc=124, error="timeout")
            except OSError:
                item = dict(rc=126, error="exec_failed")
            results.append(dict(item, index=index, seconds=round(time.monotonic() - start, 4)))
            if item["rc"]:
                break
        return dict(rc=results[-1]["rc"], kernel_pid=os.getpid(), results=results,
                    skipped=len(p["commands"]) - len(results))
    if op == "exec":
        with tempfile.TemporaryFile() as f:
            result = subprocess.run(p["argv"], cwd=root, timeout=p["timeout"], stdin=subprocess.DEVNULL,
                                    stdout=f, stderr=subprocess.STDOUT)
            count = f.tell()
            f.seek(0)
            return {"rc": result.returncode, "text": f.read(65536).decode("utf8", "replace"),
                    "truncated": count > 65536}
    if op in ("submit", "status", "logs"):
        return job(root, p)
    path = child(root, p["path"]) if p["path"] else root
    if op == "ls":
        return {"names": sorted(x.name for x in path.iterdir())[:500]}
    if op == "stat":
        return info(path)
    if op == "read":
        with path.open("rb") as f:
            f.seek(p["offset"])
            return {"data": base64.b64encode(f.read(p["length"])).decode("ascii")}
    if p["path"].split("/")[0] == ".kitabridge" or path == root:
        raise ValueError
    partial = child(root, p["path"] + "." + p["sha256"] + ".part")
    if op == "prepare":
        if path.exists():
            current = info(path)
            if current["sha256"] == p["sha256"]:
                return dict(current, complete=True)
            if not p["replace"]:
                raise FileExistsError
        path.parent.mkdir(parents=True, exist_ok=True)
        partial.touch(mode=0o600, exist_ok=True)
        return info(partial)
    if op == "append":
        with partial.open("r+b") as f:
            if f.seek(0, 2) != p["offset"]:
                raise FileExistsError
            f.write(base64.b64decode(p["data"], validate=True))
            return {"size": f.tell()}
    if op == "commit":
        actual = info(partial)
        if actual != {"sha256": p["sha256"], "size": p["size"]}:
            raise ValueError
        if p["replace"]:
            partial.replace(path)
        else:
            os.link(partial, path)
            partial.unlink()
        return actual
    raise ValueError


def respond(request):
    try:
        return {"data": handle(request)}
    except FileExistsError:
        return {"error": "conflict"}
    except FileNotFoundError:
        return {"error": "not_found"}
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except (ValueError, KeyError, TypeError):
        return {"error": "invalid_request"}
    except OSError:
        return {"error": "io_error"}
