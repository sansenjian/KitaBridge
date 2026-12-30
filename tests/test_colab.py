"""Exercise the CLI transport without a Google account or a live runtime."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from kitabridge import cli, colab, providers


CPU = "[alpha] private-endpoint | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n"
GPU = "[beta] other-endpoint | Hardware: T4 | Shape: Standard | Variant: GPU\n"


class Colab(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(providers, "config", return_value={}))
        self.enterContext(patch.object(colab.shutil, "which", return_value="colab"))
        self.proc = self.enterContext(patch.object(colab.subprocess, "run"))

    def response(self, output, errors="", rc=0):
        return subprocess.CompletedProcess([], rc, output.encode(), errors.encode())

    def call(self, *args, error=None):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--json", "--target", "colab", *args])
        self.assertEqual(rc, 2 if error else 0, out.getvalue())
        self.assertNotIn("private-endpoint", out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data.get("error"), error)
        return data.get("data")

    def test_pinned_selection(self):
        self.proc.return_value = self.response(CPU + GPU + CPU.replace("[alpha]", "[?]"))
        rows = self.call("targets", "list")["items"]
        self.assertEqual([row["id"] for row in rows], ["alpha", "beta"])
        self.call("targets", "resolve", error="ambiguous_instance")
        self.call("targets", "resolve", "--instance-id", "gone", error="no_running_instance")
        self.assertEqual(self.call("targets", "resolve", "--instance-id", "beta")["instance"], "beta")
        self.proc.return_value = self.response("[colab] No active sessions found on server.")
        self.call("doctor", error="no_running_instance")

    def test_offline_checks(self):
        self.call("exec", "--dry-run", "--", "true")
        self.call("jobs", "submit", "unused", "--request-id", "e", error="instance_required")
        self.call("doctor", "--instance-id", "--bad", error="invalid_arguments")
        self.proc.assert_not_called()

    def test_auth_and_timeout(self):
        self.proc.return_value = self.response("", "Enter the authorization code: private-endpoint", 1)
        self.call("doctor", error="auth_required")
        self.proc.side_effect = subprocess.TimeoutExpired("colab", 45)
        self.call("doctor", error="colab_timeout")

    def test_framed_rpc(self):
        def fake(cmd, **kwargs):
            if cmd[1:] == ["sessions"]:
                return self.response(CPU)
            self.assertEqual(cmd[1:4], ["exec", "-s", "alpha"])
            self.assertIn(b"/content", kwargs["input"])
            return self.response('notice\nkitabridge-abc\n{"data":{"rc":0,"text":"sample"}}\nkitabridge-abc\n')

        self.proc.side_effect = fake
        with patch.object(colab.secrets, "token_hex", return_value="abc"):
            self.assertEqual(self.call("exec", "--", "true")["text"], "sample")
        self.assertEqual(self.proc.call_count, 2)

    def test_incomplete_reply(self):
        self.proc.side_effect = [self.response(CPU), self.response("unframed private-endpoint")]
        self.call("exec", "--", "true", error="invalid_colab_reply")

    def test_named_batch_only_starts_one_cli(self):
        plan = Path(self.enterContext(tempfile.TemporaryDirectory())) / "commands.json"
        plan.write_text(json.dumps([["python3", "--version"], ["pwd"]]))
        self.proc.return_value = self.response('kitabridge-abc\n{"data":{"rc":0}}\nkitabridge-abc')
        with patch.object(colab.secrets, "token_hex", return_value="abc"):
            self.call("exec", "--instance-id", "alpha", "--batch", str(plan))
        self.proc.assert_called_once()
        self.assertEqual(self.proc.call_args.args[0][1:4], ["exec", "-s", "alpha"])
        self.assertIn(b"exec_batch", self.proc.call_args.kwargs["input"])
        self.proc.return_value = self.response("Session 'alpha' not found.", rc=1)
        self.call("doctor", "--instance-id", "alpha", error="no_running_instance")

    def test_reject_bad_plan_before_connecting(self):
        plan = Path(self.enterContext(tempfile.TemporaryDirectory())) / "commands.json"
        for value in [[], ["echo ok"], [[]], [[None]], [[""]], [["echo", 0]], [["pwd"]] * 65]:
            plan.write_text(json.dumps(value))
            self.call("exec", "--batch", str(plan), error="invalid_batch")
        self.call("exec", "--batch", str(plan), "--", "true", error="invalid_arguments")
        self.proc.assert_not_called()
