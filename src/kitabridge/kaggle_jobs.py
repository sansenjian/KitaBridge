"""Version-pinned private Kaggle notebook jobs. Import the SDK only for network operations."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from . import providers
from .client import checksum, job_id, safe_output
from .providers import BridgeError


REF = r"[A-Za-z0-9][\w-]*/[A-Za-z0-9][\w-]*"


def _api():
    try:
        from kaggle import api
    except ImportError:
        raise BridgeError("install_kaggle") from None
    try:
        api.authenticate()
    except (Exception, SystemExit):
        raise BridgeError("auth_required") from None
    return api


def _receipt(key):
    return providers.HOME / "kaggle" / (job_id(key) + ".json")


def _submit(args):
    path = _receipt(args.request_id)
    metadata = safe_output(args.spec, "kernel-metadata.json").read_bytes()
    meta = json.loads(metadata)
    ref = meta.get("id", "")
    if not re.fullmatch(REF, ref) or meta.get("is_private") is not True or meta.get("id_no"):
        raise BridgeError("private_kernel_required")
    name = meta.get("code_file", "")
    if not isinstance(name, str) or Path(name).name != name or Path(name).suffix not in (".py", ".ipynb"):
        raise BridgeError("invalid_code_file")
    code = safe_output(args.spec, name).read_bytes()
    if not code.strip():
        raise BridgeError("empty_code_file")
    if name.endswith(".ipynb") and not json.loads(code).get("cells"):
        raise BridgeError("empty_notebook")
    digest = hashlib.sha256(metadata + b"\0" + code).hexdigest()
    record = dict(id=args.request_id, kernel=ref, sha256=digest)
    if args.dry_run:
        return dict(record, dry_run=True, code_file=name, accelerator=meta.get("machine_shape"),
                    datasets=meta.get("dataset_sources", []))
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf8"))
        if saved.get("sha256") != digest:
            raise BridgeError("request_conflict")
        if not saved.get("version"):
            raise BridgeError("outcome_unknown")
        return dict(saved, reused=True)
    api = _api()
    with tempfile.TemporaryDirectory() as folder:
        # Send just the validated pair, never the project or credential directory.
        (Path(folder) / "kernel-metadata.json").write_bytes(metadata)
        (Path(folder) / name).write_bytes(code)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="utf8") as out:
                json.dump(record, out)
        except FileExistsError:
            raise BridgeError("request_in_progress") from None
        try:
            result = api.kernels_push(folder)
            if result.error:
                raise BridgeError("submission_rejected")
            version = int(result.version_number)
            if version < 1 or (result.ref and result.ref != ref):
                raise BridgeError("outcome_unknown")
            record.update(version=version, state="submitted")
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record), encoding="utf8")
            tmp.replace(path)
        except BridgeError:
            raise
        except (Exception, SystemExit):
            raise BridgeError("outcome_unknown") from None
    return record


def _resolve(key):
    if "/" in key:
        if not re.fullmatch(REF + r"(/[1-9][0-9]*)?", key):
            raise BridgeError("invalid_kernel")
        return key
    path = _receipt(key)
    if not path.is_file():
        raise BridgeError("unknown_request")
    saved = json.loads(path.read_text(encoding="utf8"))
    if not saved.get("version"):
        raise BridgeError("outcome_unknown")
    ref = f"{saved['kernel']}/{saved['version']}"
    if not re.fullmatch(REF + r"/[1-9][0-9]*", ref):
        raise BridgeError("invalid_receipt")
    return ref


def dispatch(args):
    # Keep SDK prompts, raw HTTP failures and download progress out of JSON output.
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            return _run(args)
        except BridgeError:
            raise
        except (Exception, SystemExit):
            raise BridgeError("kaggle_operation_failed") from None


def _run(args):
    if args.instance_id:
        raise BridgeError("unsupported_instance")
    if args.command == "doctor":
        _api().kernels_list(mine=True, page_size=1)
        return dict(provider="kaggle", ready=True, mode="notebook")
    if args.command == "targets" and args.action == "list":
        rows = _api().kernels_list(mine=True, page=args.page)
        return dict(page=args.page, items=[{"id": row.ref} for row in rows or [] if row])
    if args.command != "jobs":
        raise BridgeError("notebook_jobs_only")
    if args.action == "submit":
        return _submit(args)
    ref = _resolve(args.id)
    if args.action == "fetch":
        if ref.count("/") != 2:
            raise BridgeError("version_required")
        if args.dry_run:
            return dict(kernel=ref, dest=str(args.dest), dry_run=True)
    api = _api()
    if args.action == "logs":
        log = api.kernels_logs(ref)
        from .cli import redact
        tail = redact(log).encode("utf8")[-65536:]
        return dict(kernel=ref, text=tail.decode("utf8", "ignore"))
    status = api.kernels_status(ref).status.name
    state = {"COMPLETE": "completed", "ERROR": "failed"}.get(status, status.lower())
    if args.action == "status":
        return dict(kernel=ref, state=state)
    if state != "completed":
        raise BridgeError("job_incomplete")
    dest = args.dest.resolve()
    if dest.exists():
        raise BridgeError("destination_exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        files, token = api.kernels_output(ref, tmp, quiet=True)
        if token or not files or not any(Path(f).suffix != ".log" for f in files):
            raise BridgeError("no_complete_outputs")
        outputs = []
        for file in files:
            name = Path(file).relative_to(tmp).as_posix()
            local = safe_output(Path(tmp), name)
            outputs.append(dict(name=name, size=local.stat().st_size, sha256=checksum(local)))
        Path(tmp).rename(dest)
    return dict(kernel=ref, dest=str(dest), downloaded=outputs)
