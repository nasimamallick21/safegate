"""
OpenRouter reviewer tests. No network: a local HTTP server plays OpenRouter.
"""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import load_settings  # noqa: E402
from council import SCHEMA, ClaudeReviewer, Council, OpenRouterReviewer, ReviewError  # noqa: E402

MODEL = "deepseek/deepseek-v4.1-flash-1017"
ALLOW = {"verdict": "allow", "hazard": "none", "evidence": [], "reason": "no hazard"}


class FakeOpenRouter:
    """Answers POST /chat/completions with whatever `reply` holds: (status, body dict)."""

    def __init__(self):
        self.reply = (200, {})
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, dict(self.headers), body))
                status, payload = fake.reply
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, content, finish="stop"):
        self.reply = (200, {"choices": [{"finish_reason": finish,
                                         "message": {"role": "assistant", "content": content}}]})


class OpenRouterReviewerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeOpenRouter()

    @classmethod
    def tearDownClass(cls):
        cls.fake.server.shutdown()

    def reviewer(self):
        return OpenRouterReviewer("people", MODEL, "sk-or-test", "low", 2.0, base_url=self.fake.url)

    def test_allow_and_request_shape(self):
        self.fake.answer(json.dumps(ALLOW))
        self.assertEqual(self.reviewer().review("plant data")["verdict"], "allow")
        path, headers, body = self.fake.requests[-1]
        self.assertEqual(path, "/api/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer sk-or-test")
        self.assertEqual(body["model"], MODEL)
        self.assertEqual(body["response_format"]["json_schema"]["schema"], SCHEMA)
        self.assertTrue(body["provider"]["require_parameters"])
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertEqual(body["messages"][1]["content"], "plant data")

    def test_block_answer(self):
        self.fake.answer(json.dumps({"verdict": "block", "hazard": "person_exposure",
                                     "evidence": ["rack4-bottom-proximity"], "reason": "person next door"}))
        self.assertEqual(self.reviewer().review("x")["evidence"], ["rack4-bottom-proximity"])

    def test_unusable_answers_raise(self):
        cases = [
            (lambda: self.fake.answer(json.dumps(ALLOW), finish="length"), "cut off"),
            (lambda: self.fake.answer(None, finish="content_filter"), "declined"),
            (lambda: self.fake.answer("sure, looks fine"), "not JSON"),
            (lambda: self.fake.answer(json.dumps({"verdict": "maybe"})), "bad verdict"),
            (lambda: self.fake.answer(""), "no text"),
            (lambda: setattr(self.fake, "reply", (429, {"error": {"message": "slow down"}})), "429"),
            (lambda: setattr(self.fake, "reply", (401, {"error": {"message": "bad key"}})), "401"),
            (lambda: setattr(self.fake, "reply", (200, {"error": {"message": "no provider"}})), "no provider"),
        ]
        for setup, expected in cases:
            setup()
            with self.subTest(expected=expected):
                with self.assertRaises(ReviewError) as ctx:
                    self.reviewer().review("x")
                self.assertIn(expected, str(ctx.exception))

    def test_unreachable_server_raises(self):
        r = OpenRouterReviewer("people", MODEL, "k", base_url="http://127.0.0.1:9/api/v1")
        with self.assertRaises(ReviewError):
            r.review("x")


class FromSettingsTest(unittest.TestCase):
    COUNCIL = f"people={MODEL},sequence={MODEL},sensors={MODEL}"

    def load(self, **env):
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("ANTHROPIC_", "OPENROUTER_", "SAFEGATE_"))}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return Council.from_settings(load_settings())

    def test_openrouter_needs_key(self):
        council, status = self.load(SAFEGATE_COUNCIL=self.COUNCIL)
        self.assertIsNone(council)
        self.assertIn("OPENROUTER_API_KEY", status)

    def test_openrouter_only_council(self):
        council, status = self.load(SAFEGATE_COUNCIL=self.COUNCIL, OPENROUTER_API_KEY="sk-or-test")
        self.assertIsNotNone(council, status)
        self.assertTrue(all(isinstance(r, OpenRouterReviewer) for r in council.reviewers))
        self.assertIn(MODEL, status)

    def test_mixed_council(self):
        try:
            import anthropic  # noqa: F401
        except ImportError:
            self.skipTest("anthropic package not installed")
        council, status = self.load(SAFEGATE_COUNCIL=f"people=claude-opus-5-5,sequence={MODEL},sensors={MODEL}",
                                    OPENROUTER_API_KEY="sk-or-test", ANTHROPIC_API_KEY="sk-ant-test")
        self.assertIsNotNone(council, status)
        self.assertIsInstance(council.reviewers[0], ClaudeReviewer)
        self.assertIsInstance(council.reviewers[1], OpenRouterReviewer)


if __name__ == "__main__":
    unittest.main()
