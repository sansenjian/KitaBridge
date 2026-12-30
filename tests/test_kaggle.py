"""Offline Kaggle contracts with synthetic notebook directories and a fake SDK."""
from contextlib import nullcontext, redirect_stdout
import io
import json
import os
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

    def batch(self, stages):
        self.meta.write_text(json.dumps(dict(id="example/demo", code_file="demo.ipynb", is_private=True,
                                             kernel_type="notebook", language="python", enable_gpu=True)))
        (self.spec / "demo.ipynb").write_text(json.dumps(dict(nbformat=4, nbformat_minor=5, metadata={}, cells=[
            dict(cell_type="code", source=["x = 1"], outputs=[{"old": True}], execution_count=1)])))
        (self.spec / "plan.json").write_text(json.dumps(dict(stages=stages)))
        return [*self.submit, "--batch", "plan.json"]

    def test_batch_one_push_no_run_and_failure_isolation(self):
        def task(key, **kwargs):
            return dict(id=key, script="demo.py", **kwargs)

        args = self.batch([[task("a", args=["ok"], outputs=["value"]), task("b", args=["fail"])],
                           [task("skip", needs=["b"])], [task("finish", needs=["a"], args=["ok"])],
                           [task("missing", args=["ok"], outputs=["not_created"])]])
        (self.spec / "demo.py").write_text(
            "import os, sys, pathlib\n"
            "pathlib.Path('value').write_text(os.getenv('CUDA_VISIBLE_DEVICES', 'both'))\n"
            "sys.exit(int(sys.argv[1]=='fail'))\n")
        notebook = {}

        def save(folder, no_run):
            self.assertTrue(no_run)
            notebook.update(json.loads((Path(folder) / "demo.ipynb").read_text()))
            return SimpleNamespace(error=None, ref="example/demo", version_number=4)

        self.sdk.kernels_push.side_effect = save
        preview = self.call(*args, "--no-run", "--dry-run")
        self.assertEqual(preview["stages"][0], ["a", "b"])
        self.assertFalse(self.sdk.mock_calls)
        self.assertEqual(self.call(*args, "--no-run")["state"], "saved")
        self.assertTrue(self.call(*args, "--no-run")["reused"])
        self.assertEqual(self.call("jobs", "status", "demo-1")["state"], "saved")
        self.call("jobs", "logs", "demo-1", error="saved_without_run")
        self.call("jobs", "fetch", "demo-1", "--dest", "unused", error="saved_without_run")
        self.sdk.kernels_status.assert_not_called()
        self.call(*args, error="request_conflict")
        self.sdk.kernels_push.assert_called_once()
        self.assertEqual(notebook["cells"][0]["outputs"], [])
        scope = {}
        with patch.object(Path, "cwd", return_value=self.root), redirect_stdout(io.StringIO()), \
                patch.dict(os.environ, CUDA_VISIBLE_DEVICES="3,4"):
            for cell in notebook["cells"]:
                exec("".join(cell["source"]), scope)
        root = scope["kb_batch"].root
        report = json.loads((root / "batch.json").read_bytes())
        self.assertEqual(report["state"], "partial")
        self.assertEqual([r["state"] for r in report["tasks"].values()],
                         ["completed", "failed", "skipped", "completed", "failed"])
        self.assertEqual((root / "a/value").read_text(), "3")
        self.assertEqual((root / "b/value").read_text(), "4")
        self.assertEqual((root / "finish/value").read_text(), "3,4")

    def test_quick_save_reconciles_only_matching_source(self):
        args = [*self.batch([[dict(id="a", script="demo.py")]]), "--no-run"]
        response = SimpleNamespace(metadata=SimpleNamespace(
            ref="example/demo", is_private=True, enable_gpu=True, enable_internet=True, current_version_number=2),
            blob=SimpleNamespace(source='{"cells":[]}'))
        api_module = SimpleNamespace(ApiGetKernelRequest=SimpleNamespace)
        self.enterContext(patch.dict(sys.modules, {"kagglesdk.kernels.types.kernels_api_service": api_module}))
        client = Mock()
        client.kernels.kernels_api_client.get_kernel.return_value = response
        self.sdk.build_kaggle_client.return_value = nullcontext(client)
        sent = []

        def save(folder, no_run):
            sent.append((Path(folder) / "demo.ipynb").read_bytes())
            return SimpleNamespace(error=None, ref="", version_number=0)

        self.sdk.kernels_push.side_effect = save
        self.call(*args, error="outcome_unknown")
        response.blob.source = sent[0]
        self.assertEqual(self.call(*args)["version"], 2)
        self.sdk.kernels_push.assert_called_once()

    def test_fetch_reports_partial_batch(self):
        args = self.batch([[dict(id="a", script="demo.py")], [dict(id="b", script="demo.py")]])
        self.sdk.kernels_push.return_value = SimpleNamespace(error=None, ref="example/demo", version_number=7)
        self.call(*args)

        def download(ref, folder, quiet):
            path = Path(folder) / "kitabridge-0123456789ab" / "batch.json"
            path.parent.mkdir()
            path.write_text(json.dumps(dict(state="partial", tasks={"a": {"state": "timeout"},
                                                                     "b": {"state": "skipped"}})))
            return [str(path)], None

        self.sdk.kernels_output.side_effect = download
        fetched = self.call("jobs", "fetch", "demo-1", "--dest", str(self.root / "out"))
        self.assertEqual(fetched["batch"], {"state": "partial", "tasks": {"a": "timeout", "b": "skipped"}})

    def test_batch_invalid_before_authentication(self):
        a = dict(id="a", script="demo.py")
        for tasks, error in [([[a, a]], "duplicate_or_invalid_id"),
                             ([[dict(a, needs=["later"])]], "invalid_dependency"),
                             ([[dict(a, script="../escape.py")]], "invalid_path"),
                             ([[dict(a, timeout=-1)]], "invalid_timeout")]:
            self.call(*self.batch(tasks), error=error)
        self.assertFalse(self.sdk.mock_calls)

    def test_logs_and_errors(self):
        self.sdk.kernels_logs.return_value = "token=private-value\nkeep this"
        data = self.call("jobs", "logs", "example/demo/2")
        self.assertNotIn("private-value", data["text"])
        self.assertIn("keep this", data["text"])
        self.assertNotIn("note", data)
        self.sdk.kernels_logs.return_value = '[{"stream_name":"stderr","data":"[NbConvertApp] Converting notebook x.ipynb to html"}]'
        self.assertEqual(self.call("jobs", "logs", "example/demo/2")["note"], "nbconvert_only_no_cell_stdout")
        self.sdk.kernels_status.side_effect = ValueError("SDK details")
        self.call("jobs", "status", "example/demo", error="kaggle_operation_failed")
        self.sdk.kernels_status.side_effect = ValueError("Cannot access kernel 'example/missing' (not found)")
        self.call("jobs", "status", "example/missing", error="not_found")
        self.sdk.kernels_status.side_effect = ValueError("HTTP 429 Too Many Requests")
        self.call("jobs", "status", "example/demo", error="rate_limited")
        self.sdk.kernels_status.side_effect = TimeoutError("slow")
        self.call("jobs", "status", "example/demo", error="timeout")

    def test_status_pinned_note_and_failure_message(self):
        self.sdk.kernels_status.return_value = SimpleNamespace(
            status=SimpleNamespace(name="COMPLETE"), failure_message=None
        )
        self.assertEqual(self.call("jobs", "status", "example/demo/3")["note"], "verify_outputs_with_fetch")
        self.assertNotIn("note", self.call("jobs", "status", "example/demo"))
        self.sdk.kernels_status.return_value = SimpleNamespace(
            status=SimpleNamespace(name="ERROR"), failure_message="token=secret boom"
        )
        data = self.call("jobs", "status", "example/demo")
        self.assertEqual(data["state"], "failed")
        self.assertNotIn("secret", data["failure"])
        self.assertIn("token=[redacted]", data["failure"])

    def test_batch_rejects_known_single_gpu_shape(self):
        a = dict(id="a", script="demo.py")
        b = dict(id="b", script="demo.py")
        args = self.batch([[a, b]])
        meta = json.loads(self.meta.read_text())
        meta["machine_shape"] = "NvidiaTeslaP100"
        self.meta.write_text(json.dumps(meta))
        self.call(*args, "--dry-run", error="dual_gpu_required")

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
