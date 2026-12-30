"""Resolve existing workspaces. No API in this module provisions or releases a VM."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import tomllib
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class BridgeError(Exception):
    """Report a stable code, never a raw credential, HTTP body or login link."""


DEFAULT_ROOTS = {"ssh": "", "autodl": "/root/autodl-tmp", "modelscope": "/mnt/workspace", "kaggle": "",
                 "colab": "/content"}
HOME = Path.home() / ".kitabridge"


def config():
    path = Path(os.getenv("KITABRIDGE_CONFIG", HOME / "config.toml")).expanduser()
    if not path.is_file():
        if "KITABRIDGE_CONFIG" in os.environ:
            raise BridgeError("missing_config")
        return {}
    return tomllib.loads(path.read_text(encoding="utf8")).get("targets", {})


def target(name):
    cfg = config().get(name, {})
    provider = cfg.get("provider", name)
    if provider not in DEFAULT_ROOTS:
        raise BridgeError("unknown_target")
    if provider == "kaggle" and set(cfg) - {"provider"}:
        raise BridgeError("invalid_config")
    if provider == "colab" and set(cfg) - {"provider", "instance", "root"}:
        raise BridgeError("invalid_config")
    if set(cfg) - {"provider", "root", "host", "port", "user", "key", "instance", "storage", "cookie_file"}:
        raise BridgeError("invalid_config")
    cfg = dict(cfg, provider=provider, name=name, root=cfg.get("root", DEFAULT_ROOTS[provider]))
    if provider == "autodl":
        for k in ("instance", "user", "key"):
            env = "AUTODL_INSTANCE_ID" if k == "instance" else "AUTODL_" + k.upper()
            if os.getenv(env):
                cfg.setdefault(k, os.environ[env])
        cfg.setdefault("user", "root")
    if provider == "modelscope":
        cfg["storage"] = os.getenv("MS_GATEWAY_STORAGE", cfg.get("storage", str(HOME / "gateway.json")))
        cfg["cookie_file"] = os.getenv("MS_COOKIE_FILE", cfg.get("cookie_file", str(HOME / "cookie.txt")))
        if os.getenv("MS_INSTANCE_ID"):
            cfg["instance"] = os.environ["MS_INSTANCE_ID"]
    return cfg


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api(url, headers, data=None):
    req = Request(url, headers={**headers, "Content-Type": "application/json"},
                  data=json.dumps(data).encode() if data is not None else None)
    try:
        with build_opener(NoRedirect).open(req, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        raise BridgeError("auth_required" if exc.code in (401, 403) else "api_error") from None
    except (OSError, ValueError):
        raise BridgeError("api_unavailable") from None


def autodl(path, payload=None):
    token = os.getenv("AUTODL_TOKEN")
    if not token:
        raise BridgeError("auth_required")
    body = api("https://api.autodl.com/api/v1/dev/instance/pro/" + path, {"Authorization": token}, payload)
    if body.get("code") != "Success":
        raise BridgeError("autodl_error")
    return body.get("data")


def notebooks(cfg, page=1):
    cookie = Path(cfg["cookie_file"]).expanduser()
    if not cookie.is_file():
        raise BridgeError("auth_required")
    query = urlencode(dict(Channel="dsw", PageSize=20, PageNumber=page))
    body = api("https://modelscope.cn/api/v1/notebooks/all?" + query, {
        "Cookie": cookie.read_text(encoding="utf8").strip(),
        "Origin": "https://modelscope.cn", "Referer": "https://modelscope.cn/my/mynotebook",
        "User-Agent": "Mozilla/5.0",
    })
    result = ((body.get("Data") or {}).get("Notebooks") or {}).get("NotebookList")
    if not isinstance(result, list):
        raise BridgeError("auth_required")
    return result


def discover(cfg, page):
    if cfg["provider"] == "colab":
        from .colab import sessions
        return sessions() if page == 1 else []
    if cfg["provider"] == "kaggle":
        raise BridgeError("notebook_jobs_only")
    if cfg["provider"] == "ssh":
        return [{"target": n} for n, t in config().items() if t.get("provider") == "ssh"]
    if cfg["provider"] == "modelscope":
        return [dict(id=r["InstanceId"], state=r.get("Status"), accelerator=r.get("AcceleratorType"),
                     remaining_seconds=r.get("RemainingQuota")) for r in notebooks(cfg, page)]
    data = autodl("list", {"page_index": page, "page_size": 20})
    if isinstance(data, dict):
        data = next((data[k] for k in ("list", "rows", "items", "instances") if isinstance(data.get(k), list)), None)
    if not isinstance(data, list):
        raise BridgeError("unexpected_list")
    return [dict(id=r.get("instance_uuid") or r.get("uuid"), state=r.get("status")) for r in data]


def select_dsw(cfg):
    wanted = cfg.get("instance")
    found = []
    for page in range(1, 21):
        rows = notebooks(cfg, page)
        for row in rows:
            if row.get("Status") == "Running":
                if wanted == row["InstanceId"]:
                    return row
                if not wanted:
                    found.append(row)
        if len(found) > 1:
            raise BridgeError("ambiguous_instance")
        if len(rows) < 20:
            break
    else:
        raise BridgeError("discovery_limit")
    if not found:
        raise BridgeError("no_running_instance")
    return found[0]


def resolve(cfg):
    kind = cfg["provider"]
    if kind == "colab":
        from .colab import select
        return dict(cfg, instance=select(cfg.get("instance")))
    if kind == "kaggle":
        raise BridgeError("notebook_jobs_only")
    if kind == "modelscope":
        row = select_dsw(cfg)
        return dict(cfg, instance=row["InstanceId"], url=row["Url"]["JupyterlabUrl"])
    if kind == "autodl":
        if not cfg.get("instance"):
            raise BridgeError("missing_instance")
        snap = autodl("snapshot?" + urlencode({"instance_uuid": cfg["instance"]})) or {}
        if not snap.get("proxy_host") or not snap.get("ssh_port"):
            raise BridgeError("ssh_not_ready")
        if snap.get("instance_uuid", cfg["instance"]) != cfg["instance"]:
            raise BridgeError("instance_mismatch")
        cfg = dict(cfg, host=snap["proxy_host"], port=int(snap["ssh_port"]))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", cfg.get("host", "")):
        raise BridgeError("invalid_host")
    if "user" in cfg and not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", cfg["user"]):
        raise BridgeError("invalid_user")
    if not 0 < int(cfg.get("port", 22)) <= 65535:
        raise BridgeError("invalid_port")
    return cfg


def ssh_args(cfg):
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=15"]
    if cfg.get("key"):
        args.extend(["-o", "IdentitiesOnly=yes", "-i", str(Path(cfg["key"]).expanduser())])
    if cfg.get("user"):
        args += ["-l", cfg["user"]]
    if "port" in cfg:
        args += ["-p", str(cfg["port"])]
    # One stream per invocation, even for a multi-chunk upload. Only the
    # constant runner is an SSH command. User input stays on stdin.
    loop = "python3 -I -u -c 'import sys,json\nfor line in sys.stdin: exec(json.loads(line),{})'"
    return [*args, "--", cfg["host"], loop]


@contextmanager
def connect(cfg):
    if cfg["provider"] == "colab":
        from .colab import executor
        yield executor(cfg["instance"])
        return
    if cfg["provider"] == "modelscope":
        from .dsw import session
        with session(cfg) as run:
            yield run
        return

    try:
        proc = subprocess.Popen(ssh_args(cfg), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        raise BridgeError("missing_ssh") from None
    with proc:
        def run(source, timeout):
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            try:
                proc.stdin.write(json.dumps(source).encode() + b"\n")
                proc.stdin.flush()
                reply = proc.stdout.readline()
                if not reply:
                    raise BridgeError("ssh_disconnected")
                return json.loads(reply)
            except (OSError, ValueError):
                raise BridgeError("outcome_unknown") from None
            finally:
                timer.cancel()

        try:
            yield run
        finally:
            try:
                proc.stdin.close()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
