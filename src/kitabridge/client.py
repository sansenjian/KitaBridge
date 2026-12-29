"""Shared RPC protocol, resumable single-file transfers and idempotent jobs."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re

from .providers import BridgeError

CHUNK = 512 * 1024
REMOTE = Path(__file__).with_name("_remote.py").read_text(encoding="utf8")


def relative(name):
    if not isinstance(name, str) or any(p in ("", ".", "..") or "\\" in p or ":" in p
                                       or "\0" in p for p in name.split("/")):
        raise BridgeError("invalid_path")
    return name


def checksum(path, length=None):
    h = hashlib.sha256()
    with path.open("rb") as f:
        while length is None or length > 0:
            data = f.read(CHUNK if length is None else min(CHUNK, length))
            if not data:
                break
            h.update(data)
            if length is not None:
                length -= len(data)
    return h.hexdigest()


def job_id(value):
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", value):
        raise BridgeError("invalid_id")
    return value


def job_spec(path):
    data = json.loads(path.read_text(encoding="utf8"))
    if not isinstance(data, dict) or set(data) - {"argv", "cwd", "outputs", "timeout"}:
        raise BridgeError("invalid_job")
    argv = data.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and "\0" not in x for x in argv):
        raise BridgeError("invalid_argv")
    if "cwd" in data:
        relative(data["cwd"])
    if "timeout" in data and (type(data["timeout"]) is not int or data["timeout"] < 1):
        raise BridgeError("invalid_timeout")
    outputs = data.get("outputs")
    if not isinstance(outputs, list) or not outputs or len(set(map(relative, outputs))) != len(outputs):
        raise BridgeError("invalid_outputs")
    return data


def safe_output(base, name):
    base = base.resolve()
    dest = base / relative(name)
    if base not in dest.resolve().parents or dest.is_symlink():
        raise BridgeError("invalid_path")
    return dest


class Client:
    def __init__(self, cfg, run):
        self.run, self.root = run, cfg["root"]
        if not self.root.startswith("/") or not self.root.strip("/") or ".." in self.root.split("/"):
            raise BridgeError("workspace_required")
        identity = [cfg["provider"], cfg["name"], self.root, cfg.get("user"), cfg.get("instance")]
        if cfg["provider"] == "ssh":
            identity.extend([cfg["host"], cfg.get("port")])
        self.target = hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def call(self, op, **params):
        wire = json.dumps(dict(params, root=self.root, op=op, target=self.target))
        source = REMOTE + "\nprint(json.dumps(respond(json.loads(" + repr(wire) + "))))\n"
        try:
            result = self.run(source, params.get("timeout", 150) + 15)
        except BridgeError:
            if op == "submit":
                raise BridgeError("outcome_unknown") from None
            raise
        if "error" in result:
            raise BridgeError(result["error"])
        return result["data"]

    def put(self, local, remote, replace=False):
        params = dict(path=relative(remote), sha256=checksum(local), replace=replace)
        head = self.call("prepare", **params)
        if head.get("complete"):
            return head
        offset = head["size"]
        if offset > local.stat().st_size or checksum(local, offset) != head["sha256"]:
            raise BridgeError("wrong_partial")
        with local.open("rb") as f:
            f.seek(offset)
            while chunk := f.read(CHUNK):
                reply = self.call("append", **params, offset=f.tell() - len(chunk),
                                  data=base64.b64encode(chunk).decode())
                if reply["size"] != f.tell():
                    raise BridgeError("upload_incomplete")
        return self.call("commit", **params, size=local.stat().st_size)

    def get(self, remote, dest, expected=None, replace=False):
        remote = relative(remote)
        meta = self.call("stat", path=remote)
        sha, size = meta["sha256"], meta["size"]
        if not re.fullmatch("[0-9a-f]{64}", sha) or size < 0 or (expected and expected != sha):
            raise BridgeError("digest_mismatch")
        if dest.is_symlink():
            raise BridgeError("invalid_path")
        if dest.exists():
            if checksum(dest) == sha:
                return meta
            if not replace:
                raise BridgeError("conflict")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + "." + sha + ".part")
        if part.is_symlink():
            raise BridgeError("invalid_path")
        with part.open("ab") as f:
            while f.tell() < size:
                n = min(CHUNK, size - f.tell())
                block = self.call("read", path=remote, offset=f.tell(), length=n)
                chunk = base64.b64decode(block["data"], validate=True)
                if len(chunk) != n:
                    raise BridgeError("download_incomplete")
                f.write(chunk)
        if part.stat().st_size != size or checksum(part) != sha:
            part.unlink()
            raise BridgeError("digest_mismatch")
        if replace:
            part.replace(dest)
        else:
            os.link(part, dest)
            part.unlink()
        return meta

    def submit(self, key, spec):
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        worker = Path(__file__).with_name("_worker.py").read_text(encoding="utf8")
        return dict(id=key, **self.call("submit", id=job_id(key), spec=spec, digest=digest, worker=worker))

    def fetch(self, key, dest):
        status = self.call("status", id=job_id(key))
        if status["state"] != "completed" or not status.get("outputs"):
            raise BridgeError("job_incomplete")
        for item in status["outputs"]:
            name = relative(item["name"])
            if not re.fullmatch("[0-9a-f]{64}", item["sha256"]):
                raise BridgeError("invalid_manifest")
            meta = self.get(f".kitabridge/jobs/{key}/out/{name}", safe_output(dest, name), item["sha256"])
            if meta["size"] != item["size"]:
                raise BridgeError("size_mismatch")
        return dict(id=key, verified=status["outputs"])
