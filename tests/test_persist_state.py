"""Offline tests for scripts/persist_state.sh using a stub aws CLI."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "persist_state.sh"

# The stub logs every call and fails a configurable number of times per
# operation kind: "copy" (s3 -> s3 backup), "backup" (local -> history/),
# "live" (local -> live key). head-object prints FAKE_ETAG.
STUB = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    from pathlib import Path

    state = Path(os.environ["FAKE_STATE"])
    args = sys.argv[1:]
    with open(state / "calls.log", "a") as fh:
        fh.write(json.dumps(args) + "\\n")

    if args[:2] == ["s3api", "head-object"]:
        print(json.dumps({"ETag": os.environ.get("FAKE_ETAG", '"live-etag"')}))
        sys.exit(0)

    if args[:2] == ["s3", "cp"]:
        src, dst = args[2], args[3]
        if src.startswith("s3://"):
            kind = "copy"
        elif "/history/" in dst:
            kind = "backup"
        else:
            kind = "live"
        counter = state / f"{kind}.count"
        n = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(n + 1))
        if n < int(os.environ.get(f"FAIL_{kind.upper()}", "0")):
            print(f"upload failed: simulated {kind} failure", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    sys.exit(2)
    """
)


class PersistStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.stub = self.dir / "aws"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.db = self.dir / "fedpulse.db"
        self.db.write_bytes(b"new state")
        self.before = self.dir / "fedpulse.before.db"
        self.before.write_bytes(b"old state")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_script(self, restored_etag: str | None = '"live-etag"', **env: str):
        full_env = {
            "PATH": os.environ["PATH"],
            "AWS_CLI": str(self.stub),
            "FAKE_STATE": str(self.dir),
            "R2_BUCKET": "bucket",
            "R2_DB_KEY": "fedpulse.db",
            "R2_ENDPOINT": "https://example.invalid",
            "R2_RETRY_ATTEMPTS": "3",
            "R2_RETRY_DELAY": "0",
        }
        if restored_etag is not None:
            full_env["R2_RESTORED_ETAG"] = restored_etag
        full_env.update(env)
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.db), str(self.before)],
            env=full_env,
            capture_output=True,
            text=True,
        )

    def calls(self) -> list[list[str]]:
        log = self.dir / "calls.log"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def cp_calls(self) -> list[tuple[str, str]]:
        return [(c[2], c[3]) for c in self.calls() if c[:2] == ["s3", "cp"]]

    def test_unchanged_live_object_is_backed_up_server_side(self) -> None:
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        cps = self.cp_calls()
        self.assertEqual(len(cps), 2)
        self.assertEqual(cps[0][0], "s3://bucket/fedpulse.db")
        self.assertRegex(cps[0][1], r"^s3://bucket/history/\d{8}T\d{6}Z-pre-run\.db$")
        self.assertEqual(cps[1], (str(self.db), "s3://bucket/fedpulse.db"))

    def test_changed_live_object_falls_back_to_local_backup(self) -> None:
        result = self.run_script(FAKE_ETAG='"someone-else"')
        self.assertEqual(result.returncode, 0, result.stderr)
        cps = self.cp_calls()
        self.assertEqual(cps[0][0], str(self.before))
        self.assertIn("/history/", cps[0][1])
        self.assertEqual(cps[-1], (str(self.db), "s3://bucket/fedpulse.db"))

    def test_missing_restored_etag_uploads_local_backup(self) -> None:
        result = self.run_script(restored_etag=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cp_calls()[0][0], str(self.before))

    def test_transient_live_upload_failure_is_retried(self) -> None:
        result = self.run_script(FAIL_LIVE="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        live = [c for c in self.cp_calls() if c[1] == "s3://bucket/fedpulse.db"]
        self.assertEqual(len(live), 3)

    def test_failed_backup_still_persists_validated_state(self) -> None:
        # Nov 27 failure mode: the history backup dies and used to block the
        # live upload.
        result = self.run_script(FAIL_COPY="9", FAIL_BACKUP="9")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Pre-run backup", result.stdout)
        self.assertEqual(self.cp_calls()[-1], (str(self.db), "s3://bucket/fedpulse.db"))
        self.assertEqual(int((self.dir / "copy.count").read_text()), 3)
        self.assertEqual(int((self.dir / "backup.count").read_text()), 3)

    def test_failed_server_side_copy_falls_back_to_upload(self) -> None:
        result = self.run_script(FAIL_COPY="9")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(int((self.dir / "backup.count").read_text()), 1)
        self.assertNotIn("Pre-run backup", result.stdout)

    def test_persistent_live_upload_failure_fails_the_run(self) -> None:
        # Nov 22 failure mode, but on every attempt.
        result = self.run_script(FAIL_LIVE="9")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(int((self.dir / "live.count").read_text()), 3)

    def test_first_run_without_prior_state_skips_backup(self) -> None:
        self.before.unlink()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cp_calls(), [(str(self.db), "s3://bucket/fedpulse.db")])

    def test_missing_database_refuses_to_persist(self) -> None:
        self.db.unlink()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.cp_calls(), [])


class NightlyWorkflowWiringTests(unittest.TestCase):
    def test_workflow_uses_persist_script_and_retries(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "nightly.yml").read_text(encoding="utf-8")
        self.assertIn("bash scripts/persist_state.sh", workflow)
        self.assertIn('AWS_MAX_ATTEMPTS: "10"', workflow)
        self.assertIn("R2_RESTORED_ETAG=", workflow)
        self.assertNotIn('aws s3 cp data/fedpulse.before.db', workflow)


if __name__ == "__main__":
    unittest.main()
