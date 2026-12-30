"""Offline Kaggle contracts with synthetic notebook directories and a fake SDK."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from kitabridge import cli, kaggle_jobs, providers
from kitabridge.client import checksum


class Kaggle(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(providers, "HOME", self.root / "state"))
        self.enterContext(patch.object(providers, "config", return_value={}))
        self.sdk = Mock()
        self.enterContext(patch.dict(sys.modules, kaggle=SimpleNamespace(api=self.sdk)))
        self.spec = self.root / "spec"
        self.spec.mkdir()
        self.meta = self.spec / "kernel-metadata.json"
        self.meta.write_text(json.dumps(dict(id="example/demo", code_file="demo.py", is_private=True)))
        (self.spec / "demo.py").write_text("print(1)")
        self.submit = ["jobs", "submit", str(self.spec), "--request-id", "demo-1"]
        self.sdk.kernels_status.return_value.status.name = "COMPLETE"

    def call(self, *argv, error=None, target=True):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--json"] + (["--target", "kaggle"] if target else []) + list(argv))
        result = json.loads(out.getvalue())
        self.assertEqual(rc, 2 if error else 0, result)
        self.assertEqual(result.get("error"), error)
        return result.get("data")

    def test_discovery_and_auth(self):
        self.sdk.kernels_list.return_value = [SimpleNamespace(ref="example/demo", private="ignored")]
        data = self.call("targets", "list", "--provider", "kaggle", "--page", "2", target=False)
        self.assertEqual(data, {"items": [{"id": "example/demo"}], "page": 2})
        self.sdk.kernels_list.assert_called_once_with(mine=True, page=2)
        self.sdk.authenticate.side_effect = SystemExit(1)
        self.call("doctor", error="auth_required")

    def test_dry_run_and_private_only(self):
        self.assertTrue(self.call(*self.submit, "--dry-run")["dry_run"])
        self.call("jobs", "fetch", "example/demo/2", "--dest", "unused", "--dry-run")
        self.call("exec", "--", "true", error="notebook_jobs_only")
        self.call("doctor", "--instance-id", "other", error="unsupported_instance")
        meta = json.loads(self.meta.read_text())
        self.meta.write_text(json.dumps(dict(meta, is_private=False)))
        self.call(*self.submit, error="private_kernel_required")
        self.meta.write_text(json.dumps(dict(meta, code_file="../demo.py")))
        self.call(*self.submit, error="invalid_code_file")
        self.assertEqual(self.sdk.mock_calls, [])
        self.assertFalse(providers.HOME.exists())

    def test_submit_once_and_pin_version(self):
        (self.spec / "unrelated.txt").write_text("not part of the job")
        sent = []

        def push(folder):
            sent.extend(sorted(f.name for f in Path(folder).iterdir()))
            return SimpleNamespace(error=None, ref="example/demo", version_number=9)

        self.sdk.kernels_push.side_effect = push
        self.assertEqual(self.call(*self.submit)["version"], 9)
        self.assertEqual(sent, ["demo.py", "kernel-metadata.json"])
        self.assertTrue(self.call(*self.submit)["reused"])
        self.assertEqual(self.call("jobs", "status", "demo-1")["state"], "completed")
        self.sdk.kernels_status.assert_called_once_with("example/demo/9")
        (self.spec / "demo.py").write_text("print(2)")
        self.call(*self.submit, error="request_conflict")
        self.sdk.kernels_push.assert_called_once()

    def test_lost_ack(self):
        self.sdk.kernels_push.side_effect = TimeoutError
        for _ in range(2):
            self.call(*self.submit, error="outcome_unknown")
        self.sdk.kernels_push.assert_called_once()
        self.call("jobs", "status", "demo-1", error="outcome_unknown")

    def test_logs_and_errors(self):
        self.sdk.kernels_logs.return_value = "token=private-value\nkeep this"
        data = self.call("jobs", "logs", "example/demo/2")
        self.assertNotIn("private-value", data["text"])
        self.assertIn("keep this", data["text"])
        self.sdk.kernels_status.side_effect = ValueError("SDK details")
        self.call("jobs", "status", "example/demo", error="kaggle_operation_failed")

    def test_fetch(self):
        dest = self.root / "out"
        target = ["--dest", str(dest)]
        self.call("jobs", "fetch", "example/demo", *target, error="version_required")
        args = ["jobs", "fetch", "example/demo/2", *target]
        self.sdk.kernels_status.return_value.status.name = "RUNNING"
        self.call(*args, error="job_incomplete")
        self.sdk.kernels_output.assert_not_called()
        self.sdk.kernels_status.return_value.status.name = "COMPLETE"
        self.sdk.kernels_output.return_value = (["only.log"], None)
        self.call(*args, error="no_complete_outputs")
        self.sdk.kernels_output.side_effect = OSError("interrupted")
        self.call(*args, error="kaggle_operation_failed")
        self.assertFalse(dest.exists())

        def download(ref, folder, quiet):
            path = Path(folder) / "sample.txt"
            path.write_bytes(b"test")
            return [str(path)], None

        self.sdk.kernels_output.side_effect = download
        fetched = self.call(*args)
        self.assertEqual(fetched["downloaded"], [
            dict(name="sample.txt", size=4, sha256=checksum(dest / "sample.txt"))])
        self.call(*args, error="destination_exists")
