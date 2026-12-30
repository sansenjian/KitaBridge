"""KitaBridge command line."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

from . import __version__
from .client import Client, job_id, job_spec, relative
from .providers import BridgeError, config, connect, discover, resolve, target


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise BridgeError("invalid_arguments")


def parser():
    p = Parser(prog="kitabridge", description="Connect to existing Linux workspaces or run private Kaggle notebooks.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--json", action="store_true", help="single JSON envelope on stdout")
    p.add_argument("--target", help="configured alias or provider")
    commands = p.add_subparsers(dest="command", required=True)

    def add(group, name, help_text, write=False):
        cmd = group.add_parser(name, help=help_text)
        cmd.add_argument("--target", default=argparse.SUPPRESS)
        cmd.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        cmd.add_argument("--instance-id", help="pin the cloud workspace")
        if write:
            cmd.add_argument("--dry-run", action="store_true", help="validate without opening a connection")
        return cmd

    add(commands, "doctor", "offline checks, or check a specific target and its workspace")
    add(commands, "login", "save a private ModelScope session via interactive Chrome", True)
    group = commands.add_parser("targets", help="list aliases, discover or resolve existing instances")
    targets = group.add_subparsers(dest="action", required=True)
    add(targets, "list", "show configured aliases or discover a provider page").add_argument(
        "--provider", choices=["modelscope", "autodl", "ssh", "kaggle", "colab"])
    targets.choices["list"].add_argument("--page", type=int, default=1)
    add(targets, "resolve", "resolve a target without displaying its endpoint")
    add(commands, "ls", "list up to 500 workspace names").add_argument("path", nargs="?", default="")
    cmd = add(commands, "exec", "execute an explicit argv after --", True)
    cmd.add_argument("--timeout", type=int, default=90)
    cmd.add_argument("--batch", type=Path, metavar="PLAN", help="Colab: run a JSON list of argv arrays in one call")
    cmd.add_argument("argv", nargs=argparse.REMAINDER)
    for op, desc in (("put", "upload a file"), ("get", "download a file")):
        cmd = add(commands, op, desc + " and verify SHA-256", True)
        cmd.add_argument("source")
        cmd.add_argument("dest")
        cmd.add_argument("--replace", action="store_true")
        if op == "get":
            cmd.add_argument("--sha256")
    jobs = commands.add_parser("jobs", help="submit, inspect, read logs and fetch artifacts")
    group = jobs.add_subparsers(dest="action", required=True)
    cmd = add(group, "submit", "start one background job per request ID", True)
    cmd.add_argument("spec", type=Path, help="Job JSON file or private Kaggle kernel directory")
    cmd.add_argument("--request-id", required=True)
    cmd.add_argument("--batch", metavar="FILE", help="Kaggle: append stages from a manifest in the notebook folder")
    cmd.add_argument("--no-run", action="store_true", help="Kaggle: save a private version without requesting execution")
    for name, desc in (("status", "read persisted state"), ("logs", "tail 64 KiB"), ("fetch", "verify outputs")):
        cmd = add(group, name, desc, name == "fetch")
        cmd.add_argument("id")
        if name == "fetch":
            cmd.add_argument("--dest", type=Path, required=True)
    return p


def redact(value):
    if isinstance(value, str):
        for key in ("AUTODL_TOKEN", "KAGGLE_API_TOKEN", "KAGGLE_KEY"):
            if token := os.environ.get(key):
                value = value.replace(token, "[redacted]")
        value = re.sub(r"KGAT_[A-Za-z0-9_-]+", "[redacted]", value)
        value = re.sub(r"(?:ya29\.|1//)[\w.-]{20,}", "[redacted]", value)
        value = re.sub(r"(?i)https?://\S+\?\S+", "[signed-url]", value)
        return re.sub(r'(?im)(authorization|cookie|password|token|api[_-]?key)["\s]*[:=].*',
                      r"\1=[redacted]", value)
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    return value


def dispatch(args):
    cmd = args.command
    if cmd == "doctor" and not args.target:
        return dict(version=__version__, offline=True, auth="not_required", ssh=bool(shutil.which("ssh")),
                    playwright=importlib.util.find_spec("playwright") is not None, targets=sorted(config()))
    listing = cmd == "targets" and args.action == "list"
    if listing:
        if args.page < 1:
            raise BridgeError("invalid_page")
        if not args.provider and not args.target:
            return {"aliases": sorted(config())}
        cfg = target(args.target or args.provider)
        if args.provider and cfg["provider"] != args.provider:
            raise BridgeError("provider_mismatch")
    else:
        cfg = target(args.target or ("modelscope" if cmd == "login" else ""))
    if cfg["provider"] == "kaggle":
        from .kaggle_jobs import dispatch as kaggle_dispatch
        return kaggle_dispatch(args)
    if listing:
        return dict(page=args.page, items=discover(cfg, args.page))
    if args.instance_id:
        if cfg["provider"] == "ssh":
            raise BridgeError("unexpected_instance")
        cfg["instance"] = args.instance_id
    if cmd == "jobs":
        if cfg["provider"] != "ssh" and not cfg.get("instance"):
            raise BridgeError("instance_required")
        if args.action == "submit":
            if args.batch is not None or args.no_run:
                raise BridgeError("kaggle_only")
            spec = job_spec(args.spec)
            job_id(args.request_id)
        else:
            job_id(args.id)
    elif cmd == "exec":
        if args.argv[:1] == ["--"]:
            args.argv.pop(0)
        if args.timeout < 1 or bool(args.argv) == (args.batch is not None):
            raise BridgeError("invalid_arguments")
        if args.batch is not None:
            if cfg["provider"] != "colab":
                raise BridgeError("colab_only")
            from .colab import read_batch
            commands = read_batch(args.batch)
    elif cmd == "put":
        if not Path(args.source).is_file():
            raise BridgeError("not_found")
        relative(args.dest)
    elif cmd == "get":
        relative(args.source)
    if getattr(args, "dry_run", False):
        return dict(dry_run=True, provider=cfg["provider"], command=cmd, action=getattr(args, "action", None))
    if cmd == "login":
        if cfg["provider"] != "modelscope":
            raise BridgeError("unsupported_login")
        from .dsw import login
        return login(cfg)
    # A named Colab exec already checks the session. Discovery is needed for
    # automatic selection and explicit resolve, not for each command.
    if cfg["provider"] == "colab" and "instance" in cfg and cmd != "targets":
        from .colab import validate_name
        validate_name(cfg["instance"])
    else:
        cfg = resolve(cfg)
    identity = dict(provider=cfg["provider"], target=cfg["name"], instance=cfg.get("instance"))
    if cmd == "targets":
        return identity
    with connect(cfg) as run:
        client = Client(cfg, run)
        if cmd == "doctor":
            return dict(identity, version=__version__, offline=False, **client.call("doctor"))
        if cmd == "ls":
            return client.call("ls", path=relative(args.path) if args.path else "")
        if cmd == "exec":
            if args.batch is not None:
                return client.call("exec_batch", commands=commands, timeout=args.timeout)
            return client.call("exec", argv=args.argv, timeout=args.timeout)
        if cmd == "put":
            return client.put(Path(args.source), args.dest, args.replace)
        if cmd == "get":
            return client.get(args.source, Path(args.dest), args.sha256, args.replace)
        if args.action == "submit":
            return client.submit(args.request_id, spec)
        if args.action == "fetch":
            return client.fetch(args.id, args.dest)
        return dict(id=args.id, **client.call(args.action, id=args.id))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    machine = "--json" in argv[:argv.index("--") if "--" in argv else len(argv)]
    try:
        args = parser().parse_args(argv)
        data = redact(dispatch(args))
        failed = args.command == "exec" and data.get("rc", 0) != 0
        result = {"ok": not failed, "data": data}
        code = max(1, min(255, data["rc"])) if failed else 0
    except Exception as exc:
        error = str(exc) if isinstance(exc, BridgeError) else "operation_failed"
        result, code = dict(ok=False, error=error), 2
    if machine:
        print(json.dumps(result, ensure_ascii=True))
    elif not result.get("ok") and "error" in result:
        print(result["error"] + " (see kitabridge --help)", file=sys.stderr)
    elif "text" in result["data"]:
        print(result["data"]["text"])
    else:
        print(json.dumps(result["data"], indent=2, ensure_ascii=False))
    return code
