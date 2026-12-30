"""Version-pinned private Kaggle notebook jobs. Import the SDK only for network operations."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from . import providers
from .client import checksum, job_id, relative, safe_output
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


def _batch(folder, manifest, code, meta):
    if meta.get("kernel_type") != "notebook" or meta.get("language") != "python":
        raise BridgeError("python_notebook_required")
    plan = json.loads(safe_output(folder, manifest).read_bytes())
    stages = plan.get("stages") if isinstance(plan, dict) else None
    if not isinstance(stages, list) or not stages or set(plan) != {"stages"}:
        raise BridgeError("invalid_batch")
    sources, seen, layout = {}, set(), []
    for stage in stages:
        if not isinstance(stage, list) or not 1 <= len(stage) <= 2:
            raise BridgeError("invalid_stage")
        if len(stage) == 2:
            shape = str(meta.get("machine_shape") or "")
            # Kaggle uses "NvidiaTeslaT4" for both T4x1 and T4x2, so reject known single-GPU/CPU shapes here
            # and verify actual CUDA slot count at runtime in _kaggle_batch.py.
            if meta.get("enable_gpu") is not True or shape in ("NvidiaTeslaP100", "P100", "None", "Cpu", "CPU"):
                raise BridgeError("dual_gpu_required")
        ids = []
        for task in stage:
            if not isinstance(task, dict) or set(task) - {"id", "script", "args", "timeout", "needs", "outputs"}:
                raise BridgeError("invalid_task")
            key = task.get("id")
            if not isinstance(key, str) or job_id(key) in seen or key in ids:
                raise BridgeError("duplicate_or_invalid_id")
            name = task.get("script")
            if not isinstance(name, str) or not name.endswith(".py"):
                raise BridgeError("invalid_script")
            for field in ("needs", "args", "outputs"):
                values = task.get(field, [])
                if not isinstance(values, list) or not all(isinstance(v, str) and "\0" not in v for v in values):
                    raise BridgeError("invalid_task")
            if not set(task.get("needs", [])) <= seen:
                raise BridgeError("invalid_dependency")
            for output in task.get("outputs", []):
                relative(output)
            if "timeout" in task and (type(task["timeout"]) is not int or task["timeout"] <= 0):
                raise BridgeError("invalid_timeout")
            if name not in sources:
                source = safe_output(folder, name).read_text(encoding="utf-8-sig")
                try:
                    compile(source, name, "exec")
                except SyntaxError:
                    raise BridgeError("invalid_script") from None
                sources[name] = source
            ids.append(key)
        seen.update(ids)
        layout.append(ids)

    notebook = json.loads(code)
    cells = notebook["cells"]
    if any(str(c.get("id", "")).startswith("kitabridge-") for c in cells):
        raise BridgeError("batch_already_attached")
    for cell in cells:
        if cell["cell_type"] == "code":
            cell.update(execution_count=None, outputs=[])

    def append(key, source):
        cells.append(dict(id="kitabridge-" + key, cell_type="code", metadata={}, execution_count=None,
                          outputs=[], source=source.splitlines(keepends=True)))

    runner = Path(__file__).with_name("_kaggle_batch.py").read_text(encoding="utf8")
    append("setup", runner + f"\nkb_batch = KaggleBatch({stages!r}, {sources!r})\n")
    for i, ids in enumerate(layout):
        append(f"stage-{i+1}", f"# Stage {i+1}: {', '.join(ids)}\nkb_batch.run({i})\n")
    return json.dumps(notebook, ensure_ascii=False).encode("utf8"), layout


def _readback(api, meta, code):
    """A quick save may return no version. Reconcile only an identical private notebook."""
    from kagglesdk.kernels.types.kernels_api_service import ApiGetKernelRequest

    request = ApiGetKernelRequest()
    request.user_name, request.kernel_slug = meta["id"].split("/")
    with api.build_kaggle_client() as client:
        result = client.kernels.kernels_api_client.get_kernel(request)
    remote = result.metadata
    if (remote.ref != meta["id"] or not remote.is_private or not remote.current_version_number
            or bool(remote.enable_gpu) != bool(meta.get("enable_gpu"))
            or bool(remote.enable_internet) != bool(meta.get("enable_internet", True))
            or (meta.get("machine_shape") and remote.machine_shape != meta["machine_shape"])):
        raise BridgeError("outcome_unknown")
    for kind in ("dataset", "kernel", "model", "competition"):
        if sorted(getattr(remote, kind + "_data_sources", None) or []) != sorted(meta.get(kind + "_sources", [])):
            raise BridgeError("outcome_unknown")

    def cells(source):
        return [(c["cell_type"], "".join(c["source"])) for c in json.loads(source)["cells"]]

    if cells(code) != cells(result.blob.source):
        raise BridgeError("outcome_unknown")
    return int(remote.current_version_number)


def _save_receipt(path, record, version):
    if version < 1:
        raise BridgeError("outcome_unknown")
    record.update(version=version, state="saved" if record.get("no_run") else "submitted")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as tmp:
        json.dump(record, tmp)
    Path(tmp.name).replace(path)
    return record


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
    layout = None
    if args.batch is not None:
        if not name.endswith(".ipynb"):
            raise BridgeError("python_notebook_required")
        code, layout = _batch(args.spec, args.batch, code, meta)
    # Keep existing receipts valid and distinguish a quick save from an execution.
    digest = hashlib.sha256(metadata + b"\0" + code + (b"\0no-run" if args.no_run else b"")).hexdigest()
    record = dict(id=args.request_id, kernel=ref, sha256=digest)
    if layout:
        record["stages"] = layout
    if args.no_run:
        record["no_run"] = True
    if args.dry_run:
        return dict(record, dry_run=True, code_file=name, accelerator=meta.get("machine_shape"),
                    datasets=meta.get("dataset_sources", []))
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf8"))
        if saved.get("sha256") != digest:
            raise BridgeError("request_conflict")
        if saved.get("version"):
            return dict(saved, reused=True)
        if args.no_run and name.endswith(".ipynb"):
            version = _readback(_api(), meta, code)
            return dict(_save_receipt(path, record, version), reused=True)
        raise BridgeError("outcome_unknown")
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
            result = api.kernels_push(folder, no_run=True) if args.no_run else api.kernels_push(folder)
            if result.error:
                raise BridgeError("submission_rejected")
            version = int(result.version_number or 0)
            if args.no_run and name.endswith(".ipynb") and (version < 1 or result.ref != ref):
                version = _readback(api, meta, code)
            elif result.ref and result.ref != ref:
                raise BridgeError("outcome_unknown")
            return _save_receipt(path, record, version)
        except BridgeError:
            raise
        except (Exception, SystemExit):
            raise BridgeError("outcome_unknown") from None


def _resolve(key):
    if "/" in key:
        if not re.fullmatch(REF + r"(/[1-9][0-9]*)?", key):
            raise BridgeError("invalid_kernel")
        return key, {}
    path = _receipt(key)
    if not path.is_file():
        raise BridgeError("unknown_request")
    saved = json.loads(path.read_text(encoding="utf8"))
    if not saved.get("version"):
        raise BridgeError("outcome_unknown")
    ref = f"{saved['kernel']}/{saved['version']}"
    if not re.fullmatch(REF + r"/[1-9][0-9]*", ref):
        raise BridgeError("invalid_receipt")
    return ref, saved


def _batch_status(folder, outputs, stages):
    reports = [item["name"] for item in outputs
               if re.fullmatch(r"kitabridge-[a-f0-9]{12}/batch\.json", item["name"])]
    if len(reports) != 1:
        return {"state": "unverified", "error": "batch_report_missing_or_ambiguous"}
    try:
        report = json.loads(safe_output(folder, reports[0]).read_bytes())
        tasks = report["tasks"]
        if stages and {key for stage in stages for key in stage} != set(tasks):
            raise ValueError
        states = {key: task["state"] for key, task in tasks.items()}
        if not states or any(s not in ("completed", "failed", "timeout", "skipped") for s in states.values()):
            raise ValueError
        complete = report["state"] == "completed" and all(s == "completed" for s in states.values())
        return {"state": "completed" if complete else "partial", "tasks": states}
    except (KeyError, TypeError, ValueError, AttributeError):
        return {"state": "unverified", "error": "invalid_batch_report"}


def _classify_error(exc):
    if isinstance(exc, TimeoutError):
        return "timeout"
    msg = str(exc).lower()
    if "404" in msg or "cannot access kernel" in msg or "not found" in msg:
        return "not_found"
    if "401" in msg or "403" in msg or "unauthorized" in msg or "forbidden" in msg:
        return "auth_required"
    if "429" in msg or "too many requests" in msg or "rate limit" in msg:
        return "rate_limited"
    if "timed out" in msg or "timeout" in msg:
        return "timeout"
    return "kaggle_operation_failed"


def dispatch(args):
    # Keep SDK prompts, raw HTTP failures and download progress out of JSON output.
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            return _run(args)
        except BridgeError:
            raise
        except SystemExit:
            raise BridgeError("kaggle_operation_failed") from None
        except Exception as exc:
            raise BridgeError(_classify_error(exc)) from None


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
    ref, receipt = _resolve(args.id)
    if receipt.get("no_run"):
        if args.action == "status":
            return dict(kernel=ref, state="saved", no_run=True)
        raise BridgeError("saved_without_run")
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
        text = tail.decode("utf8", "ignore")
        payload = dict(kernel=ref, text=text)
        # Interactive Quick Save logs only capture nbconvert stderr, not cell stdout.
        if "[NbConvertApp] Converting notebook" in text and '"stream_name":"stdout"' not in text:
            payload["note"] = "nbconvert_only_no_cell_stdout"
        return payload
    resp = api.kernels_status(ref)
    status = resp.status.name
    state = {"COMPLETE": "completed", "ERROR": "failed"}.get(status, status.lower())
    if args.action == "status":
        payload = dict(kernel=ref, state=state)
        if failure := getattr(resp, "failure_message", None):
            from .cli import redact
            payload["failure"] = redact(str(failure))[:512]
        if ref.count("/") == 2 and state == "completed":
            # Kaggle reports COMPLETE even for --no-run Quick Save versions; verify outputs via fetch.
            payload["note"] = "verify_outputs_with_fetch"
        return payload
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
        result = dict(kernel=ref, dest=str(dest), downloaded=outputs)
        if receipt.get("stages") or any(f["name"].startswith("kitabridge-") and
                                        f["name"].endswith("/batch.json") for f in outputs):
            result["batch"] = _batch_status(Path(tmp), outputs, receipt.get("stages"))
        Path(tmp).rename(dest)
    return result
