"""Use named sessions managed by Google's Colab CLI, with no local credential handling."""
import json
import os
import re
import secrets
import shutil
import subprocess

from .providers import BridgeError


NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*"
SESSION = re.compile(
    rf"\[(?P<id>{NAME}|\?)\] \S+ \| Hardware: (?P<accelerator>[^|]+?)"
    r" \| Shape: [^|]+ \| Variant: \w+"
)


def _cli(args, timeout, source=""):
    command = shutil.which("colab")
    if not command:
        raise BridgeError("install_colab_cli")
    try:
        proc = subprocess.run([command, *args], input=source.encode(), capture_output=True,
                              timeout=timeout, env=dict(os.environ, PYTHONIOENCODING="utf-8", NO_COLOR="1"))
    except subprocess.TimeoutExpired:
        raise BridgeError("colab_timeout") from None
    except OSError:
        raise BridgeError("colab_unavailable") from None
    # The CLI can prompt for OAuth on stderr even when the session list is empty.
    output = proc.stdout.decode("utf8", errors="replace")
    errors = proc.stderr.decode("utf8", errors="replace")
    if (re.search(r"(?i)authorization code|accounts\.google\.com/|invalid_grant|unauthorized", errors)
            or "Enter the authorization code:" in output):
        raise BridgeError("auth_required")
    if proc.returncode:
        if re.search(r"(?i)session .*(not found|appears to be lost)", output + errors):
            raise BridgeError("no_running_instance")
        raise BridgeError("colab_operation_failed")
    return output


def sessions():
    output = _cli(["sessions"], 45)
    rows = []
    for line in output.splitlines():
        match = SESSION.fullmatch(line.strip())
        if match:
            if match["id"] != "?":
                rows.append(dict(id=match["id"], accelerator=match["accelerator"], state="assigned"))
        elif line.strip() and not line.startswith(("[colab] Pruned ", "[colab] No active sessions found")):
            raise BridgeError("unexpected_session_list")
    if not output.strip():
        raise BridgeError("unexpected_session_list")
    return rows


def read_batch(path):
    try:
        commands = json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise BridgeError("invalid_batch") from None
    if (not isinstance(commands, list) or not 1 <= len(commands) <= 64
            or any(not isinstance(argv, list) or not argv or not argv[0]
                   or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
                   for argv in commands)):
        raise BridgeError("invalid_batch")
    return commands


def validate_name(name):
    if not isinstance(name, str) or not re.fullmatch(NAME, name):
        raise BridgeError("invalid_instance")


def select(wanted):
    if wanted is not None:
        validate_name(wanted)
    names = [row["id"] for row in sessions() if not wanted or row["id"] == wanted]
    if not names:
        raise BridgeError("no_running_instance")
    if len(names) != 1:
        raise BridgeError("ambiguous_instance")
    return names[0]


def executor(name):
    def run(source, timeout):
        # Execute in an isolated namespace and delimit the reply from notebook/CLI messages.
        marker = "kitabridge-" + secrets.token_hex(16)
        program = f"print({marker!r})\nexec({source!r}, {{}})\nprint({marker!r})\n"
        output = _cli(["exec", "-s", name, "--timeout", str(timeout)], timeout + 30, program)
        parts = output.split(marker)
        if len(parts) != 3:
            raise BridgeError("invalid_colab_reply")
        try:
            result = json.loads(parts[1])
        except ValueError:
            raise BridgeError("invalid_colab_reply") from None
        if not isinstance(result, dict) or set(result) not in ({"data"}, {"error"}):
            raise BridgeError("invalid_colab_reply")
        if "error" in result and not re.fullmatch(r"[a-z_]+", str(result["error"])):
            raise BridgeError("invalid_colab_reply")
        return result

    return run
