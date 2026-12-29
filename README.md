# KitaBridge

Connect to an existing ModelScope DSW notebook, AutoDL instance or Linux SSH host. Upload a file, submit a background job once, reconnect by ID and fetch verified outputs. MIT licensed. No machine learning stack required.

| Provider | Discovery | Execution | Requirements |
| --- | --- | --- | --- |
| ModelScope DSW | Running notebook ID | Jupyter REST and kernel channels, one temporary kernel per invocation | Local Chrome, Playwright, manual login |
| AutoDL | Instance list and snapshot | OpenSSH via current proxy host and port | API token and verified SSH access |
| SSH | Local aliases | OpenSSH with strict host key checks | Verified host and non-interactive key access |

Status: offline contract tests only. Live cloud compatibility is pending. No instance creation, automatic shutdown, release or billing operations. Client Python 3.11+, remote Linux with Python 3.9+ and a writable workspace. Browser automation is optional. The hosted notebook interface may change.

## Install

From a checkout, use one of the following. For development, keep the editable installation pointing to that checkout.

```sh
uv tool install --editable ".[modelscope]"
# or install the SSH and AutoDL client into a virtual environment
python -m pip install .
```

`kitabridge --json doctor` checks the local CLI without contacting a service. `kitabridge --help` lists commands. Configuration is read from `~/.kitabridge/config.toml` or the path in `KITABRIDGE_CONFIG`. Keep authentication files outside the repository.

```toml
[targets.lab]
provider = "ssh"
host = "lab-alias"
root = "/srv/workspace"

[targets.notebook]
provider = "modelscope"
instance = "REPLACE_WITH_NOTEBOOK_ID"
root = "/mnt/workspace"

[targets.gpu]
provider = "autodl"
instance = "REPLACE_WITH_INSTANCE_ID"
root = "/root/autodl-tmp"
```

Choose SSH connection options in your user SSH config or add `user`, `port` and `key` (path only) to the alias. Verify the host fingerprint separately before using the CLI. OpenSSH agent forwarding and port forwarding are disabled. The target's absolute workspace root must exist.

## Connect

**ModelScope.** Run `kitabridge login` in a local terminal. Complete login and any challenges yourself in Chrome, open the running notebook's JupyterLab and return to the prompt. Local files default to `~/.kitabridge/cookie.txt` and `~/.kitabridge/gateway.json`. The first contains the Cookie request header value and the second is Playwright storage state. Existing sessions can use `MS_COOKIE_FILE` and `MS_GATEWAY_STORAGE` paths. A new login overwrites those selected files. Use a dedicated, private directory. Browser cookies are never job inputs.

**AutoDL.** Supply `AUTODL_TOKEN` through the process environment or a secret manager. The token is sent only to the platform API. A snapshot supplies the current SSH endpoint. The default user is root. Set `AUTODL_KEY` for a specific private key path or configure your SSH agent. No passwords are extracted.

**Select a target.** List aliases locally with `kitabridge targets list`. Discover cloud instances by page (20 per page). The cloud provider name itself can be a target. Cloud jobs require an explicit ID in the alias, `--instance-id`, `MS_INSTANCE_ID` or `AUTODL_INSTANCE_ID`. A command-line ID wins. ModelScope refuses ambiguous automatic selection.

```sh
kitabridge --json targets list --provider modelscope
kitabridge --json targets list --provider autodl --page 1
kitabridge --json --target notebook targets resolve
kitabridge --json --target gpu doctor
kitabridge --json --target lab ls
kitabridge --json --target lab exec -- python3 --version
```

## Transfer and run

Remote paths are relative to the selected workspace. A partial file is keyed by the source digest. Transfer retries use 512 KiB chunks. Existing identical files are reused. Different content requires `--replace`. A damaged partial upload returns `wrong_partial`. Inspect that partial before removing it or choose a new destination. Supply `get --sha256` to verify against a separately known digest.

```sh
kitabridge --target lab put examples/demo.json demo.json --dry-run
kitabridge --target lab put examples/demo.json demo.json
kitabridge --target lab get demo.json ./received.json
kitabridge --target lab jobs submit examples/demo.json --request-id demo-001 --dry-run
kitabridge --target lab jobs submit examples/demo.json --request-id demo-001
kitabridge --target lab jobs status demo-001
kitabridge --target lab jobs logs demo-001
kitabridge --target lab jobs fetch demo-001 --dest ./results
```

[Example job](examples/demo.json) uses an argument array, optional relative `cwd`, optional timeout in seconds and a nonempty list of relative output files. The worker sets `KITABRIDGE_OUTPUT_DIR` for the process. Do not place secrets in arguments. The synchronous `exec` escape hatch accepts an explicit argv after `--`, returns the exit code and captures at most 64 KiB of combined output. Use a job for long work.

The remote directory `.kitabridge/jobs/<id>` records the target fingerprint, request digest, state, logs and output files. A duplicate request with the same identity returns the original state. A different request conflicts. This guarantee depends on preserving the same workspace and ID. After a timeout, query status there first. A missing record is `unknown`. Never infer success or retry under a fresh ID from a lost reply.

States include `submitted`, `running`, `completed`, `paused` (exit 75), `failed`, `timeout` and `unknown`. Job logs return the latest 64 KiB. Successful fetch verifies SHA-256 and size per file. Job execution and verified retrieval are separate events. Runtime timeouts cannot stop a cloud instance or a process that deliberately creates a new session.

## Automation

Use `--json` before commands. Success looks like `{"ok":true,"data":{"items":[],"page":1}}`. Failures such as `{"ok":false,"error":"auth_required"}` exit 2. A nonzero remote exit from `exec` returns `ok=false` with `data.rc` and captured output. Treat any output as private until reviewed. See [security](SECURITY.md), [development](CONTRIBUTING.md) and the [optional agent skill](skills/kitabridge/SKILL.md).

The client uses ModelScope's notebook listing and the selected signed IDE redirect, then the gateway's authenticated Jupyter status, kernel and WebSocket endpoints. Only filtered metadata leaves discovery. AutoDL requests use the instance list and snapshot APIs. Tests synthesize responses with no platform credentials.
