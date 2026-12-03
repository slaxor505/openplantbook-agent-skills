#!/usr/bin/env python3
"""Tests for the Open Plantbook helper script. Standard library only.

Usage, from the repository root:
    python3 tools/test_helper.py

The tests start throwaway servers on 127.0.0.1 and never contact Open Plantbook.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import tempfile
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True  # keep __pycache__ out of the tree that tools/check.py scans

HELPER_PATH = Path(__file__).resolve().parent.parent / "skills" / "openplantbook" / "scripts" / "openplantbook_cli.py"


def load_helper():
    spec = importlib.util.spec_from_file_location("openplantbook_cli", HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._BUDGET.delay = 0  # tests must not sleep
    return module


class Server:
    """Tiny local HTTP server. `routes` maps a path to (status, headers, body)."""

    def __init__(self, routes):
        self.requests = []  # (path, Authorization header) for every request received
        self.calls = []  # (method, path, JSON body or None) for every request received
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.calls.append((self.command, self.path, json.loads(raw) if raw else None))
                status, headers, body = routes.get((self.command, self.path), routes.get(self.path, (404, {}, b"{}")))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_PATCH = do_DELETE = do_GET

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class RedirectTests(unittest.TestCase):
    """The Authorization header must never follow a redirect to another address."""

    def setUp(self):
        self.helper = load_helper()
        self.target = Server({"/stolen": (200, {}, b"{}")})
        self.addCleanup(self.target.close)

    def call(self, origin_base, path, **kwargs):
        with mock.patch.object(self.helper, "_api_base", return_value=origin_base):
            return self.helper._request_json("GET", path, headers={"Authorization": "Token test-value"}, **kwargs)

    def test_redirect_is_refused_and_header_not_forwarded(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                origin = Server({"/start": (code, {"Location": f"{self.target.base}/stolen"}, b"")})
                self.addCleanup(origin.close)
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                    self.call(origin.base, "/start")
                self.assertEqual(ctx.exception.code, 1)
                self.assertEqual(self.target.requests, [], "the redirect target must not receive any request")
                self.assertIn("redirect", stderr.getvalue().lower())

    def test_redirect_with_allow_http_error_still_not_followed(self):
        origin = Server({"/start": (302, {"Location": f"{self.target.base}/stolen"}, b"")})
        self.addCleanup(origin.close)
        status, _ = self.call(origin.base, "/start", allow_http_error=True, return_status=True)
        self.assertEqual(status, 302)
        self.assertEqual(self.target.requests, [])

    def test_normal_response_still_works(self):
        origin = Server({"/ok": (200, {}, json.dumps({"pid": "abelia chinensis"}).encode())})
        self.addCleanup(origin.close)
        self.assertEqual(self.call(origin.base, "/ok"), {"pid": "abelia chinensis"})
        self.assertEqual(origin.requests, [("/ok", "Token test-value")])


class OutputEncodingTests(unittest.TestCase):
    """Piped output on Windows uses a legacy code page. The helper must still print UTF-8."""

    SNIPPET = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('h', sys.argv[1])\n"
        "h = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(h)\n"
        "{setup}\n"
        "h._print_json({{'common_names': ['Монстера', 'مونستيرا']}})\n"
    )

    def run_snippet(self, setup):
        env = {key: value for key, value in os.environ.items() if key not in {"PYTHONUTF8", "PYTHONIOENCODING"}}
        env["PYTHONIOENCODING"] = "cp1252"  # what a piped stdout looks like on most Windows installs
        return subprocess.run(
            [sys.executable, "-B", "-c", self.SNIPPET.format(setup=setup), str(HELPER_PATH)],
            capture_output=True, env=env, timeout=30, check=False,
        )

    def test_control_legacy_code_page_really_fails(self):
        # Without the fix the print must fail. If this stops failing, the test below proves nothing.
        proc = self.run_snippet("pass")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"UnicodeEncodeError", proc.stderr)

    def test_prints_utf8_on_legacy_code_page(self):
        proc = self.run_snippet("h._configure_output()")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {"common_names": ["Монстера", "مونستيرا"]})

    def test_main_configures_output_first(self):
        helper = load_helper()
        with mock.patch.object(helper, "_configure_output") as configure, \
                mock.patch.object(sys, "argv", ["openplantbook_cli.py", "--help"]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            helper.main()
        configure.assert_called_once()


def run_command(helper, base, func, **kwargs):
    """Run a helper command against a local server; return (exit code, parsed stdout, stderr)."""
    args = argparse.Namespace(**kwargs)
    stdout, stderr = io.StringIO(), io.StringIO()
    code = 0
    with mock.patch.object(helper, "_api_base", return_value=base), \
            mock.patch.object(helper, "_auth_headers", return_value={"Authorization": "Token t"}), \
            mock.patch.object(helper, "_oauth_auth_headers", return_value={"Authorization": "Bearer t"}), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            asyncio.run(func(args))
        except SystemExit as exc:
            code = exc.code
    out = stdout.getvalue()
    return code, (json.loads(out) if out.strip() else None), stderr.getvalue()


def ok(data):
    return (200, {}, json.dumps(data).encode())


class BudgetTests(unittest.TestCase):
    """Issue #3: a run cannot make more calls than its budget, and pauses between calls."""

    def setUp(self):
        self.helper = load_helper()
        self.server = Server({"/x": ok({})})
        self.addCleanup(self.server.close)

    def call(self, **kwargs):
        with mock.patch.object(self.helper, "_api_base", return_value=self.server.base):
            return self.helper._request_json("GET", "/x", **kwargs)

    def test_stops_at_max_calls(self):
        self.helper._BUDGET.max_calls = 2
        self.call()
        self.call()
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as ctx:
            self.call()
        self.assertEqual(ctx.exception.code, 3)
        self.assertIn("budget", err.getvalue().lower())
        self.assertEqual(len(self.server.calls), 2, "the over-budget call must not reach the server")

    def test_budget_raises_in_raise_mode(self):
        self.helper._BUDGET.max_calls = 1
        self.call()
        with self.assertRaises(self.helper.BudgetExceeded):
            self.call(raise_errors=True)

    def test_delay_between_data_calls_not_after_token(self):
        self.helper._BUDGET.delay = 1.5
        with mock.patch.object(self.helper.time, "sleep") as sleep:
            self.call(token_request=True)
            self.call()
            self.assertEqual(sleep.call_count, 0, "no pause between the token request and the first call")
            self.call()
            sleep.assert_called_once_with(1.5)


class MultiDetailTests(unittest.TestCase):
    """Issue #3: several PIDs in one run; 404 continues, 429 stops with the rest skipped."""

    def setUp(self):
        self.helper = load_helper()

    def test_one_pid_keeps_old_output(self):
        server = Server({"/api/v1/plant/detail/a/": ok({"pid": "a"})})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._detail, plant=["a"], lang=None, include=None)
        self.assertEqual((code, out), (0, {"pid": "a"}))

    def test_404_continues_and_429_stops(self):
        server = Server({
            "/api/v1/plant/detail/a/": ok({"pid": "a"}),
            "/api/v1/plant/detail/b/": (404, {}, b'{"detail": "not found"}'),
            "/api/v1/plant/detail/c/": (429, {"Retry-After": "54000"}, b'{"errors": [{"code": "throttled"}]}'),
            "/api/v1/plant/detail/d/": ok({"pid": "d"}),
        })
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._detail,
                                   plant=["a", "b", "c", "d"], lang=None, include=None)
        self.assertEqual(code, 1)
        self.assertEqual(out["results"], {"a": {"pid": "a"}})
        self.assertEqual(out["not_found"], ["b"])
        self.assertEqual(out["stopped"]["status"], 429)
        self.assertEqual(out["stopped"]["retry_after"], "54000")
        self.assertEqual(out["stopped"]["skipped"], ["c", "d"])
        self.assertNotIn("/api/v1/plant/detail/d/", [path for _, path, _ in server.calls])

    def test_budget_stops_detail_loop(self):
        self.helper._BUDGET.max_calls = 2
        server = Server({f"/api/v1/plant/detail/{p}/": ok({"pid": p}) for p in "abc"})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._detail,
                                   plant=["a", "b", "c"], lang=None, include=None)
        self.assertEqual(code, 1)
        self.assertEqual(sorted(out["results"]), ["a", "b"])
        self.assertEqual(out["stopped"]["skipped"], ["c"])


class ListTests(unittest.TestCase):
    """Issue #3: `list` pages through all user plants with an empty search string."""

    def test_pages_until_no_next(self):
        helper = load_helper()
        server = Server({
            "/api/v1/plant/search?alias=&userplant=true&limit=2&offset=0":
                ok({"count": 3, "next": "page2", "results": [{"pid": "a"}, {"pid": "b"}]}),
            "/api/v1/plant/search?alias=&userplant=true&limit=2&offset=2":
                ok({"count": 3, "next": None, "results": [{"pid": "c"}]}),
        })
        self.addCleanup(server.close)
        code, out, _ = run_command(helper, server.base, helper._list, page_size=2)
        self.assertEqual(code, 0)
        self.assertEqual([p["pid"] for p in out["results"]], ["a", "b", "c"])
        self.assertEqual(out["count"], 3)


SCHEMA = {
    "components": {"schemas": {
        "PlantCreateRequest": {
            "required": ["display_pid"],
            "properties": {
                "pid": {"type": "string", "readOnly": True},
                "display_pid": {"type": "string", "maxLength": 100},
                "max_temp": {"type": "integer", "nullable": True, "minimum": -50, "maximum": 100},
            },
        },
        "PatchedPlantUpdateRequest": {
            "properties": {
                "pid": {"type": "string", "readOnly": True},
                "display_pid": {"type": "string", "maxLength": 100},
                "watering": {"type": "string", "maxLength": 10, "nullable": True},
            },
        },
    }},
}


class WriteTests(unittest.TestCase):
    """Issue #5: update and delete through the helper, with dry runs; read-only fields not sent."""

    def setUp(self):
        self.helper = load_helper()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write_json(self, data):
        path = Path(self.tmp.name) / "data.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_create_skips_read_only_pid(self):
        payload, report = self.helper._build_create_payload(
            {"pid": "x", "display_pid": "X", "max_temp": 30}, SCHEMA["components"]["schemas"]["PlantCreateRequest"],
            truncate=True)
        self.assertEqual(payload, {"display_pid": "X", "max_temp": 30})
        self.assertEqual(report["read_only_fields_not_sent"], ["pid"])

    def test_update_needs_pid_and_a_change(self):
        component = SCHEMA["components"]["schemas"]["PatchedPlantUpdateRequest"]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.helper._build_update_payload({"watering": "weekly"}, component, truncate=True)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.helper._build_update_payload({"pid": "x"}, component, truncate=True)
        payload, report = self.helper._build_update_payload(
            {"pid": "x", "watering": "every single day", "colour": "red"}, component, truncate=True)
        self.assertEqual(payload, {"pid": "x", "watering": "every sing"})
        self.assertEqual(report["ignored_fields"], ["colour"])

    def test_update_dry_run_sends_nothing_but_schema(self):
        server = Server({"/api/schema/": ok(SCHEMA)})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._update,
                                   from_json=self.write_json({"pid": "x", "display_pid": "Y"}),
                                   dry_run=True, no_truncate=False)
        self.assertEqual(code, 0)
        self.assertEqual(out["payload"], {"pid": "x", "display_pid": "Y"})
        self.assertEqual([method for method, _, _ in server.calls], ["GET"])

    def test_update_sends_patch(self):
        server = Server({"/api/schema/": ok(SCHEMA), ("PATCH", "/api/v1/plant/update"): ok({"pid": "x"})})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._update,
                                   from_json=self.write_json({"pid": "x", "display_pid": "Y"}),
                                   dry_run=False, no_truncate=False)
        self.assertEqual((code, out["status"]), (0, 200))
        self.assertIn(("PATCH", "/api/v1/plant/update", {"pid": "x", "display_pid": "Y"}), server.calls)

    def test_delete_dry_run_makes_no_call(self):
        server = Server({})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._delete, pid="abelia x", dry_run=True)
        self.assertEqual((code, out["payload"]), (0, {"pid": "abelia x"}))
        self.assertEqual(server.calls, [])

    def test_delete_sends_delete(self):
        server = Server({("DELETE", "/api/v1/plant/delete"): (204, {}, b"")})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._delete, pid="abelia x", dry_run=False)
        self.assertEqual((code, out["status"]), (0, 204))
        self.assertEqual(server.calls, [("DELETE", "/api/v1/plant/delete", {"pid": "abelia x"})])

    def test_schema_component(self):
        server = Server({"/api/schema/": ok(SCHEMA)})
        self.addCleanup(server.close)
        code, out, _ = run_command(self.helper, server.base, self.helper._schema, component="PlantCreateRequest")
        self.assertEqual(out["required"], ["display_pid"])


@unittest.skipUnless(os.name == "posix", "file ownership and mode checks are POSIX only")
class EnvFileTests(unittest.TestCase):
    """Issue #6: the env file must be a private, user-owned regular file."""

    def setUp(self):
        self.helper = load_helper()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "openplantbook.env"
        self.path.write_text("OPENPLANTBOOK_API_KEY=from-file\nOTHER_SECRET=no\n", encoding="utf-8")

    def load(self):
        env = {"OPENPLANTBOOK_ENV_FILE": str(self.path)}
        with mock.patch.dict(os.environ, env, clear=True):
            self.helper._load_private_env_file()
            return dict(os.environ)

    def test_private_file_is_loaded_and_only_known_names(self):
        self.path.chmod(0o600)
        env = self.load()
        self.assertEqual(env.get("OPENPLANTBOOK_API_KEY"), "from-file")
        self.assertNotIn("OTHER_SECRET", env)

    def test_readable_by_others_is_refused(self):
        self.path.chmod(0o644)
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as ctx:
            self.load()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("chmod 600", err.getvalue())

    def test_directory_is_refused(self):
        self.path = Path(self.tmp.name)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.load()

    def test_missing_file_is_refused(self):
        self.path = Path(self.tmp.name) / "missing.env"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.load()

    def test_other_owner_is_refused(self):
        self.path.chmod(0o600)
        with mock.patch.object(self.helper.os, "getuid", return_value=self.path.stat().st_uid + 1), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.load()


if __name__ == "__main__":
    unittest.main(verbosity=2)
