"""No credentials or network. The fixture runs the RPC stream on a temporary filesystem."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from kitabridge import cli, providers as p, dsw, _remote, _worker
from kitabridge.client import CHUNK, Client, checksum, job_spec, safe_output


class Workspace(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        cfg = dict(provider="ssh", name="fixture", host="example.invalid", root="/workspace")
        loop = shlex.split(p.ssh_args(cfg)[-1])
        with patch.object(p, "ssh_args", return_value=[sys.executable, *loop[1:]]):
            stream = self.enterContext(p.connect(cfg))
        self.client = Client(cfg, stream)
        self.client.root = str(self.root)

    def test_sequential_batch(self):
        commands = [[sys.executable, "-c", code] for code in (
            "open('checkpoint', 'w').write('first')",
            "print(open('checkpoint').read())",
            "raise SystemExit(7)",
            "open('unexpected', 'w').close()",
        )]
        report = self.client.call("exec_batch", commands=commands, timeout=20)
        self.assertEqual([item["rc"] for item in report["results"]], [0, 0, 7])
        self.assertEqual(report["results"][1]["text"].strip(), "first")
        self.assertEqual((report["rc"], report["skipped"]), (7, 1))
        self.assertFalse((self.root / "unexpected").exists())
        timed = self.client.call("exec_batch", commands=commands, timeout=0)
        self.assertEqual((timed["rc"], timed["skipped"]), (124, 3))

    def test_one_stream_exec_and_transfer(self):
        src = self.root / "file"
        src.write_bytes(b"abc" * CHUNK)
        result = self.client.call("exec", argv=[sys.executable, "-c", "print('ok'); exit(9)"], timeout=10)
        self.assertEqual((result["text"].strip(), result["rc"]), ("ok", 9))
        remote = "my dir/data"
        digest = checksum(src)
        (self.root / "my dir").mkdir()
        partial = self.root / f"{remote}.{digest}.part"
        partial.write_bytes(b"abc")
        self.assertEqual(self.client.put(src, remote)["sha256"], digest)
        self.assertFalse(partial.exists())
        self.assertTrue(self.client.put(src, remote)["complete"])
        dst = self.root / "received"
        dst.with_name(dst.name + "." + digest + ".part").write_bytes(b"abc")
        self.client.get(remote, dst, digest)
        self.assertEqual(checksum(dst), digest)
        with self.assertRaisesRegex(p.BridgeError, "digest_mismatch"):
            self.client.get(remote, dst, "f" * 64, True)
        self.assertEqual(checksum(dst), digest)
        src.write_bytes(b"new")
        with self.assertRaisesRegex(p.BridgeError, "conflict"):
            self.client.put(src, remote)

    def test_paths(self):
        for name in ("../escape", "dir/../../escape", "/tmp/path", r"C:\bad", ".", "a//b"):
            with self.assertRaises(p.BridgeError):
                safe_output(self.root, name)
            with self.assertRaises(p.BridgeError):
                self.client.call("stat", path=name)

    def wait(self, key):
        for _ in range(100):
            row = self.client.call("status", id=key)
            if row["state"] not in ("running", "unknown"):
                return row["state"]
            time.sleep(0.05)
        self.fail("worker did not finish")

    def test_lost_ack_and_artifacts(self):
        spec = job_spec(Path(__file__).resolve().parents[1] / "examples/demo.json")
        spec["argv"][0] = sys.executable
        spec["argv"][2] += "; open('counter', 'a').write('x')"
        send = self.client.run

        def lose_ack(source, timeout):
            send(source, timeout)
            raise p.BridgeError("ssh_disconnected")

        with patch.object(self.client, "run", side_effect=lose_ack):
            with self.assertRaisesRegex(p.BridgeError, "outcome_unknown"):
                self.client.submit("one", spec)
        self.assertNotEqual(self.client.submit("one", spec)["state"], "submitted")
        self.assertEqual(self.wait("one"), "completed")
        self.assertEqual((self.root / "counter").read_text(), "x")
        with self.assertRaisesRegex(p.BridgeError, "conflict"):
            self.client.submit("one", dict(spec, timeout=100))
        self.client.fetch("one", self.root / "results")
        self.assertEqual((self.root / "results/hello.txt").read_text(), "hello from KitaBridge")
        (self.root / ".kitabridge/jobs/one/out/hello.txt").write_text("changed")
        with self.assertRaisesRegex(p.BridgeError, "digest_mismatch"):
            self.client.fetch("one", self.root / "again")

    def test_paused_and_missing(self):
        for code, state in ((75, "paused"), (0, "failed")):
            spec = dict(argv=[sys.executable, "-c", f"exit({code})"], outputs=["missing"])
            self.client.submit(state, spec)
            self.assertEqual(self.wait(state), state)
            with self.assertRaisesRegex(p.BridgeError, "job_incomplete"):
                self.client.fetch(state, self.root / "no")


class Providers(unittest.TestCase):
    def test_windows_status_sharing_violation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, "platform", "win32"):
            root = Path(tmp)
            final = {"state": "paused"}
            with patch.object(Path, "replace", side_effect=[PermissionError(), None]) as replace:
                _worker.publish(root, final)
                self.assertEqual(replace.call_count, 2)
            with patch.object(Path, "read_text", side_effect=[PermissionError(), json.dumps(final)]):
                self.assertEqual(_remote.inspect_job(root), final)
            with patch.object(Path, "read_text", side_effect=PermissionError()), self.assertRaises(PermissionError):
                _remote.inspect_job(root)

    def test_only_safe_fields(self):
        with patch.dict(os.environ, {"AUTODL_TOKEN": "test-value"}):
            with patch.object(p, "api", return_value={"code": "Success", "data": {"list": [
                    {"instance_uuid": "a", "root_password": "private", "status": "running"}]}}) as api:
                self.assertEqual(p.discover({"provider": "autodl"}, 2), [dict(id="a", state="running")])
                self.assertEqual(api.call_args.args[2]["page_index"], 2)
            self.assertNotIn("test-value", cli.redact("ignored test-value"))
        with patch.object(p, "autodl", return_value=dict(proxy_host="example.invalid", ssh_port="22")):
            cfg = p.resolve(dict(provider="autodl", instance="a", user="root"))
            args = p.ssh_args(cfg)
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("BatchMode=yes", args)
            self.assertIn("example.invalid", args)
        with self.assertRaises(p.BridgeError):
            p.resolve(dict(provider="ssh", host="-option"))

    def test_modelscope_selection(self):
        rows = [dict(Status="Running", InstanceId=str(i), Url={"JupyterlabUrl": "private"}) for i in range(2)]
        with patch.object(p, "notebooks", return_value=rows):
            with self.assertRaisesRegex(p.BridgeError, "ambiguous_instance"):
                p.select_dsw({})
            self.assertEqual(p.select_dsw({"instance": "1"}), rows[1])
            self.assertNotIn("private", str(p.discover({"provider": "modelscope"}, 1)))
        with patch.object(p, "notebooks", side_effect=[rows * 10, [dict(rows[0], InstanceId="b")]]):
            self.assertEqual(p.select_dsw({"instance": "b"})["InstanceId"], "b")
        self.assertFalse(dsw.trusted("https://aliyun.com.example.invalid"))
        self.assertTrue(dsw.trusted("https://example.aliyun.com"))

    def test_mock_jupyter_cleanup(self):
        with patch.object(dsw, "browser_api") as pw:
            browser = pw.return_value.__enter__.return_value.chromium.launch.return_value
            ctx = browser.new_context.return_value
            page = ctx.new_page.return_value
            page.url = "https://example.aliyun.com/dsw-1/lab"
            ctx.request.get.return_value.json.return_value = {"started": True}
            ctx.request.post.return_value.json.return_value = {"id": "abc"}
            page.evaluate.return_value = repr('{"data":{"ready":true}}')
            with dsw.session(dict(instance="dsw-opaque", url=page.url, storage=__file__)) as run:
                self.assertTrue(run("pass", 5)["data"]["ready"])
                page.evaluate.side_effect = RuntimeError("private")
                with self.assertRaisesRegex(p.BridgeError, "outcome_unknown"):
                    run("pass", 1)
            ctx.request.delete.assert_called_once()
            browser.close.assert_called_once()

    def test_gateway_redirects(self):
        cfg = dict(instance="dsw-opaque", url="https://example.aliyun.com/dsw-1/lab", storage=__file__)
        for url, code in [("https://example.aliyun.com/dsw-2/lab", "instance_mismatch"),
                          ("https://login.aliyun.com/login", "auth_required")]:
            with patch.object(dsw, "browser_api") as pw:
                ctx = pw.return_value.__enter__.return_value.chromium.launch.return_value.new_context.return_value
                ctx.new_page.return_value.url = url
                with self.assertRaisesRegex(p.BridgeError, code), dsw.session(cfg):
                    self.fail("redirect should have been refused")
                ctx.request.post.assert_not_called()

    def test_dry_run(self):
        with patch.object(cli, "resolve", side_effect=AssertionError("network")), patch.object(cli, "config", return_value={}):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["--json", "--target", "modelscope", "exec", "--dry-run", "--", "true"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out.getvalue())["data"]["dry_run"])
