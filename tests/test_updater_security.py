# -*- coding: utf-8 -*-
"""Standalone security tests for the Update Panel / updater (stdlib only).

No Flask, no pytest, no production access. Works on the Windows source copy;
POSIX-only checks report NOT RUN there.

Run from the project root:
    python tests/test_updater_security.py
"""

import ast
import json
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from updater.queue import (  # noqa: E402
    parse_version,
    submit_update_request,
    validate_queue_request,
)

QUEUE_URL = "https://github.com/owner/repo/releases/download/v9.0.0/relay-manager-9.0.0.tar.gz"
CHECKSUM = "a" * 64
COMMIT_SHA = "b" * 40


def _request(**overrides):
    data = {
        "target_version": "v9.0.0",
        "asset_url": QUEUE_URL,
        "checksum": CHECKSUM,
        "commit_sha": COMMIT_SHA,
        "mode": "release",
        "timestamp": int(time.time()),
    }
    data.update(overrides)
    return data


class TestQueueSecrets(unittest.TestCase):
    """Fix 5: no secrets / no restart command in the queue file."""

    def test_no_auth_header_or_token_stored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = submit_update_request(
                target_version="v9.0.0",
                asset_url=QUEUE_URL,
                mode="release",
                restart_command="sudo systemctl restart relay-manager.service",
                auth_header="token ghp_SECRET123456",
                shared_dir=tmpdir,
            )
            self.assertTrue(result["ok"], result)

            with open(os.path.join(tmpdir, "update-queue.json"), encoding="utf-8") as f:
                raw = f.read()
            data = json.loads(raw)

            self.assertNotIn("auth_header", data)
            self.assertNotIn("restart_command", data)
            self.assertNotIn("ghp_", raw)
            self.assertNotIn("SECRET", raw)
            self.assertNotIn("systemctl", raw)

    def test_only_expected_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            submit_update_request(
                target_version="v9.0.0",
                asset_url=QUEUE_URL,
                mode="release",
                restart_command=None,
                auth_header=None,
                shared_dir=tmpdir,
            )
            with open(os.path.join(tmpdir, "update-queue.json"), encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(
                set(data.keys()),
                {"target_version", "asset_url", "asset_name", "checksum", "commit_sha", "mode", "timestamp"},
            )

    @unittest.skipUnless(os.name == "posix", "POSIX file modes (NOT RUN on Windows source)")
    def test_queue_file_permissions_0600(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            submit_update_request(
                target_version="v9.0.0",
                asset_url=QUEUE_URL,
                mode="release",
                restart_command=None,
                auth_header=None,
                shared_dir=tmpdir,
            )
            mode = os.stat(os.path.join(tmpdir, "update-queue.json")).st_mode & 0o777
            self.assertEqual(mode, 0o600, oct(mode))


class TestQueueRobustness(unittest.TestCase):
    """Fix 6: atomic writes, concurrency, bad inputs."""

    def test_overwrite_is_atomic_and_no_temp_left(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for version in ("v9.0.0", "v9.0.1"):
                url = f"https://github.com/owner/repo/archive/{version}.tar.gz"
                result = submit_update_request(
                    target_version=version,
                    asset_url=url,
                    mode="release",
                    restart_command=None,
                    auth_header=None,
                    shared_dir=tmpdir,
                )
                self.assertTrue(result["ok"], result)

            files = os.listdir(tmpdir)
            self.assertEqual(files, ["update-queue.json"], files)
            with open(os.path.join(tmpdir, "update-queue.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["target_version"], "v9.0.1")

    def test_concurrent_submissions_yield_valid_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            errors = []

            def worker(i):
                try:
                    submit_update_request(
                        target_version=f"v9.0.{i}",
                        asset_url=f"https://github.com/owner/repo/archive/v9.0.{i}.tar.gz",
                        mode="release",
                        restart_command=None,
                        auth_header=None,
                        shared_dir=tmpdir,
                    )
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            with open(os.path.join(tmpdir, "update-queue.json"), encoding="utf-8") as f:
                data = json.load(f)  # must still be valid JSON
            self.assertIn("target_version", data)

    def test_missing_shared_dir_returns_error(self):
        missing = os.path.join(tempfile.gettempdir(), "no-such-dir-relay-test")
        result = submit_update_request(
            target_version="v9.0.0",
            asset_url=QUEUE_URL,
            mode="release",
            restart_command=None,
            auth_header=None,
            shared_dir=missing,
        )
        self.assertFalse(result["ok"])
        self.assertIn("message", result)


class TestValidation(unittest.TestCase):
    """Fix 6: downgrade, replay, URL and format validation."""

    def test_downgrade_rejected(self):
        ok, err = validate_queue_request(
            _request(target_version="v8.9.9",
                     asset_url="https://github.com/o/r/archive/v8.9.9.tar.gz"),
            current_version="v9.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("downgrade", err.lower())

    def test_same_version_rejected(self):
        ok, _ = validate_queue_request(_request(target_version="v9.0.0"),
                                       current_version="v9.0.0")
        self.assertFalse(ok)

    def test_upgrade_allowed(self):
        ok, err = validate_queue_request(_request(target_version="v9.1.0"),
                                         current_version="v9.0.0")
        self.assertTrue(ok, err)

    def test_expired_request_rejected(self):
        ok, err = validate_queue_request(
            _request(timestamp=int(time.time()) - 600), current_version="v9.0.0")
        self.assertFalse(ok)
        self.assertIn("expired", err.lower())

    def test_future_timestamp_rejected(self):
        ok, err = validate_queue_request(
            _request(timestamp=int(time.time()) + 120), current_version="v9.0.0")
        self.assertFalse(ok)
        self.assertIn("future", err.lower())

    def test_non_github_url_rejected(self):
        ok, err = validate_queue_request(
            _request(asset_url="https://evil.example/malware.tar.gz"),
            current_version="v8.0.0",
        )
        self.assertFalse(ok)
        self.assertIn("github", err.lower())

    def test_path_traversal_url_rejected(self):
        ok, err = validate_queue_request(
            _request(asset_url="https://github.com/o/../../../etc/passwd"),
            current_version="v8.0.0",
        )
        self.assertFalse(ok)

    def test_malformed_version_rejected(self):
        ok, err = validate_queue_request(
            _request(target_version="v9.0.0; rm -rf /"), current_version="v8.0.0")
        self.assertFalse(ok)
        self.assertIn("invalid version", err.lower())

    def test_invalid_mode_rejected(self):
        ok, err = validate_queue_request(_request(mode="shell"), current_version="v8.0.0")
        self.assertFalse(ok)
        self.assertIn("mode", err.lower())

    def test_missing_fields_rejected(self):
        ok, err = validate_queue_request({"target_version": "v9.0.0"},
                                         current_version="v8.0.0")
        self.assertFalse(ok)
        self.assertIn("missing", err.lower())

    def test_parse_version(self):
        self.assertEqual(parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("v8.9.9.65"), (8, 9, 9, 65))
        self.assertGreater(parse_version("v9.0.0"), parse_version("v8.9.9"))
        # Unparseable versions return () so is_newer/same_version fail closed.
        self.assertEqual(parse_version("no-digits"), ())


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestRouteUsesQueue(unittest.TestCase):
    """Fix 1: POST /update/apply submits to the queue (static AST check)."""

    def test_apply_route_calls_submit_update_request(self):
        tree = ast.parse(_read("app/update_panel.py"))
        apply_fn = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "apply":
                apply_fn = node
                break
        self.assertIsNotNone(apply_fn, "apply() route not found")

        called = set()
        for node in ast.walk(apply_fn):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    called.add(func.id)
                elif isinstance(func, ast.Attribute):
                    called.add(func.attr)

        self.assertIn("submit_update_request", called)
        self.assertNotIn("apply_update", called,
                         "apply() still calls the blocking apply_update()")


class TestSystemdHardening(unittest.TestCase):
    """Fix 4: least privilege, no CAP_SYS_ADMIN."""

    def test_no_cap_sys_admin(self):
        content = _read("scripts/relay-updater.service")
        active = [
            line for line in content.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        joined = "\n".join(active)
        self.assertNotIn("CAP_SYS_ADMIN", joined)
        # NoNewPrivileges=true is REMOVED due to conflict with sudo NOPASSWD
        # (NoNewPrivileges blocks ALL privilege escalation, including sudo)
        # The daemon needs sudo to restart relay-manager.service via sudoers
        self.assertIn("ProtectSystem=strict", content)
        self.assertIn("sudoers", content.lower())


class TestMigrationScript(unittest.TestCase):
    """Fix 2/3: no .git/VERSION assumption, no git pull, data preserved."""

    def test_no_git_pull(self):
        content = _read("scripts/migrate_to_updater.sh").lower()
        self.assertNotIn("git pull", content)

    def test_does_not_require_version_file(self):
        content = _read("scripts/migrate_to_updater.sh")
        self.assertNotIn('die "$APP_DIR/VERSION not found"', content)

    def test_stops_service_and_backs_up(self):
        content = _read("scripts/migrate_to_updater.sh")
        self.assertIn("systemctl stop relay-manager.service", content)
        self.assertIn("tar -czf", content)

    def test_handles_sqlite_wal(self):
        content = _read("scripts/migrate_to_updater.sh")
        self.assertIn("wal_checkpoint", content)
        self.assertIn("integrity_check", content)

    def test_rollback_documented(self):
        content = _read("scripts/migrate_to_updater.sh").lower()
        self.assertIn("rollback", content)


class TestHealthCheck(unittest.TestCase):
    """Fix 7: health check verifies version and PID, not just HTTP 200."""

    def test_verifies_version_and_pid(self):
        content = _read("updater/deploy.py")
        idx = content.find("def health_check")
        self.assertGreater(idx, -1)
        body = content[idx:idx + 2500]
        self.assertIn('data.get("version")', body)
        self.assertIn("pid", body)
        self.assertIn('data.get("service")', body)


class TestDocsNoGitPull(unittest.TestCase):
    """Fix 9: deployment docs must not assume git pull / .git."""

    def test_docs_have_no_git_pull(self):
        offenders = []
        for name in os.listdir(ROOT):
            if not name.lower().endswith(".md"):
                continue
            content = _read(name).lower()
            if "git pull" in content:
                offenders.append(name)
        self.assertEqual(offenders, [], f"docs still contain 'git pull': {offenders}")


# ---------------------------------------------------------------------------
# Runner with PASS / FAIL / NOT RUN report
# ---------------------------------------------------------------------------

def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def run_report():
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    individual = sorted(_flatten(suite), key=lambda t: t.id())

    results = []
    for test in individual:
        result = unittest.TestResult()
        test(result)
        name = test.id().split(".", 1)[1] if "." in test.id() else test.id()
        if result.skipped:
            results.append((name, "NOT RUN", result.skipped[0][1]))
        elif result.failures:
            results.append((name, "FAIL", result.failures[0][1].strip().splitlines()[-1]))
        elif result.errors:
            results.append((name, "FAIL", result.errors[0][1].strip().splitlines()[-1]))
        else:
            results.append((name, "PASS", ""))

    print()
    print("=" * 78)
    print("RELAY MANAGER — UPDATE PANEL SECURITY TESTS")
    print("=" * 78)
    for name, status, detail in results:
        mark = {"PASS": "[PASS]", "FAIL": "[FAIL]", "NOT RUN": "[NOT RUN]"}[status]
        line = f"{mark:10} {name}"
        if detail:
            line += f"\n           {detail}"
        print(line)

    passed = sum(1 for _, s, _ in results if s == "PASS")
    failed = sum(1 for _, s, _ in results if s == "FAIL")
    not_run = sum(1 for _, s, _ in results if s == "NOT RUN")
    print("-" * 78)
    print(f"TOTAL {len(results)}: {passed} PASS, {failed} FAIL, {not_run} NOT RUN")
    print("=" * 78)
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if run_report() else 1)
