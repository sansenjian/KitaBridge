"""A private Chrome context and a short-lived Jupyter kernel per CLI invocation."""
import ast
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit

from .providers import BridgeError


def trusted(url):
    u = urlsplit(url)
    return (u.scheme == "https" and u.hostname and not u.username
            and any(u.hostname == d or u.hostname.endswith("." + d)
                    for d in ("aliyun.com", "aliyuncs.com", "modelscope.cn")))


def gateway_route(url):
    """The platform ID is opaque. Pin the numeric route from that notebook's URL."""
    u = urlsplit(url)
    if u.hostname in ("account.aliyun.com", "login.aliyun.com"):
        raise BridgeError("auth_required")
    match = re.match(r"^/(dsw-\d+)/lab(?:/|$)", u.path)
    if not trusted(url) or not match:
        raise BridgeError("unexpected_gateway")
    return match[1]


def browser_api():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise BridgeError("install_modelscope_extra") from None
    return sync_playwright()


def save_private(path, content):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    os.replace(tmp.name, path)


def login(cfg):
    if not sys.stdin.isatty():
        raise BridgeError("interactive_login_required")
    with browser_api() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=False)
        ctx = browser.new_context()
        ctx.new_page().goto("https://modelscope.cn/my/mynotebook", wait_until="domcontentloaded")
        print("Sign in, open your running JupyterLab and finish verification, then press Enter.", file=sys.stderr)
        input()
        if not any(trusted(p.url) and re.match(r"^/dsw-\d+/lab", urlsplit(p.url).path) for p in ctx.pages):
            raise BridgeError("open_jupyterlab")
        cookies = ctx.cookies("https://modelscope.cn/api/v1/notebooks/all")
        if not cookies:
            raise BridgeError("auth_required")
        save_private(cfg["storage"], json.dumps(ctx.storage_state()))
        save_private(cfg["cookie_file"], "; ".join(c["name"] + "=" + c["value"] for c in cookies))
        browser.close()
    return {"saved": True}


# user_expressions keeps transport data separate from arbitrary IOPub output.
EXECUTE = r"""({path, source, timeout}) => new Promise((resolve, reject) => {
    const id = crypto.randomUUID(), session = crypto.randomUUID();
    const ws = new WebSocket('wss://' + location.host + path + '/channels?session_id=' + session);
    const timer = setTimeout(() => { reject(Error("timeout")); ws.close(); }, timeout * 1000);
    ws.onclose = () => { clearTimeout(timer); reject(Error("closed")); };
    ws.onerror = () => reject(Error("socket"));
    ws.onopen = () => ws.send(JSON.stringify({
        header: {msg_id:id, session, msg_type:"execute_request", version:"5.3",
                 username:"kitabridge", date:new Date().toISOString()},
        channel:"shell", parent_header:{}, metadata:{}, buffers:[],
        content:{code:source, user_expressions:{result:"kb_result"}, silent:false,
                 store_history:false, allow_stdin:false, stop_on_error:true}
    }));
    ws.onmessage = e => {
        if (typeof e.data !== "string") return;
        const msg = JSON.parse(e.data);
        if (msg.parent_header?.msg_id !== id || msg.header?.msg_type !== "execute_reply") return;
        const value = msg.content?.user_expressions?.result?.data?.["text/plain"];
        if (typeof value === "string") resolve(value);
        else reject(Error("kernel"));
        ws.close();
    };
})"""


@contextmanager
def session(cfg):
    storage = Path(cfg["storage"]).expanduser()
    if not storage.is_file():
        raise BridgeError("auth_required")
    expected_route = gateway_route(cfg["url"])
    with browser_api() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        try:
            ctx = browser.new_context(storage_state=str(storage))
            page = ctx.new_page()
            page.goto(cfg["url"], wait_until="domcontentloaded", timeout=60000)
            page.wait_for_url(re.compile(r"^https://(?:[^/]+/dsw-\d+/lab|(?:login|account)\.aliyun\.com/)"),
                              timeout=30000)
            url = urlsplit(page.url)
            instance = gateway_route(page.url)
            if instance != expected_route:
                raise BridgeError("instance_mismatch")
            api = f"https://{url.netloc}/{instance}/api"
            status = ctx.request.get(api + "/status", max_redirects=0)
            if not status.ok or not ({"started", "version"} & status.json().keys()):
                raise BridgeError("auth_required")
            xsrf = next((c["value"] for c in ctx.cookies(api + "/kernels") if c["name"] == "_xsrf"), "")
            headers = {"X-XSRFToken": xsrf, "Origin": "https://" + url.netloc}
            resp = ctx.request.post(api + "/kernels", headers=headers, data={"name": "python3"}, max_redirects=0)
            if not resp.ok:
                raise BridgeError("kernel_unavailable")
            kernel = resp.json()["id"]
            if not re.fullmatch("[a-zA-Z0-9-]+", kernel):
                raise BridgeError("invalid_kernel")
        except BridgeError:
            browser.close()
            raise
        except Exception:
            browser.close()
            raise BridgeError("gateway_unavailable") from None

        def run(source, timeout):
            try:
                # Isolate remote helper globals from IPython history and output handling.
                code = ("import subprocess as kb_sub, sys as kb_sys\n"
                        "kb_result = kb_sub.check_output([kb_sys.executable, '-I', '-'], input="
                        + repr(source.encode()) + ").decode('utf8')")
                value = page.evaluate(EXECUTE, dict(path=f"/{instance}/api/kernels/{kernel}",
                                                    source=code, timeout=timeout))
                return json.loads(ast.literal_eval(value))
            except Exception:
                raise BridgeError("outcome_unknown") from None

        try:
            yield run
        finally:
            try:
                cleanup = ctx.request.delete(api + "/kernels/" + kernel, headers=headers, max_redirects=0, timeout=10000)
                if not cleanup.ok:
                    print("kernel cleanup unconfirmed", file=sys.stderr)
            except Exception:
                print("kernel cleanup unconfirmed", file=sys.stderr)
            browser.close()
