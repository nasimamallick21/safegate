"""
Gate, council and end-to-end tests. No network, no API key: the reviewers
are fakes, the controller is tests/fake_controller.py.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import load_settings  # noqa: E402
from council import Council, ReviewError  # noqa: E402
from fake_controller import TOKEN, FakePlant, serve  # noqa: E402
from gate import DecisionLog, Gate  # noqa: E402
from plant import Controller  # noqa: E402
from sentinel import Sentinel  # noqa: E402
from server import App, make_servers  # noqa: E402

RACKS = list(range(1, 11))


class FakeReviewer:
    def __init__(self, role, verdict="allow", evidence=None, delay=0.0, error=None, hook=None):
        self.role, self.model = role, "fake"
        self.verdict, self.evidence, self.delay, self.error, self.hook = verdict, evidence or [], delay, error, hook
        self.calls = 0

    def review(self, context):
        self.calls += 1
        if self.hook:
            self.hook()
        time.sleep(self.delay)
        if self.error:
            raise ReviewError(self.error)
        return {"verdict": self.verdict, "hazard": "none" if self.verdict == "allow" else "person_exposure",
                "evidence": self.evidence, "reason": f"fake {self.verdict}"}


def make_gate(plant, reviewers=None, deadline=1.0):
    log = DecisionLog(os.path.join(tempfile.mkdtemp(), "log.jsonl"))
    council = Council(reviewers, deadline) if reviewers else None
    return Gate(plant, RACKS, council, log)


class CouncilVoting(unittest.TestCase):
    def setUp(self):
        self.p = FakePlant()
        self.p.ready_for_gas(3)

    def test_strict_all_allow_forwards(self):
        g = make_gate(self.p, [FakeReviewer("people"), FakeReviewer("sequence"), FakeReviewer("sensors")])
        status, body = g.decide("rack3-gas_pump", 1)
        self.assertEqual(body["status"], "applied")
        self.assertIn(("rack3-gas_pump", 1.0), self.p.commands)

    def test_strict_one_block_blocks(self):
        g = make_gate(self.p, [FakeReviewer("people", "block"), FakeReviewer("sequence")])
        status, body = g.decide("rack3-gas_pump", 1)
        self.assertEqual((status, body["status"]), (200, "blocked"))
        self.assertNotIn(("rack3-gas_pump", 1.0), self.p.commands)

    def test_strict_timeout_fails_closed_within_deadline(self):
        g = make_gate(self.p, [FakeReviewer("people", delay=3.0), FakeReviewer("sequence")], deadline=0.5)
        t = time.monotonic()
        _, body = g.decide("rack3-gas_pump", 1)
        self.assertLess(time.monotonic() - t, 1.5)
        self.assertEqual(body["status"], "blocked")
        self.assertIn("no answer", body["reason"])

    def test_strict_error_fails_closed(self):
        g = make_gate(self.p, [FakeReviewer("people", error="rate limited (429)")])
        self.assertEqual(g.decide("rack3-gas_pump", 1)[1]["status"], "blocked")

    def test_soft_grounded_block_blocks(self):
        p = FakePlant()
        g = make_gate(p, [FakeReviewer("people", "block", evidence=["rack6-bottom-proximity"])])
        self.assertEqual(g.decide("rack6-power_breaker", 1)[1]["status"], "blocked")

    def test_soft_block_without_evidence_is_ignored(self):
        p = FakePlant()
        g = make_gate(p, [FakeReviewer("people", "block", evidence=["the vibes"])])
        self.assertEqual(g.decide("rack6-power_breaker", 1)[1]["status"], "applied")

    def test_soft_timeout_keeps_rules_decision(self):
        p = FakePlant()
        g = make_gate(p, [FakeReviewer("people", delay=3.0)], deadline=0.3)
        self.assertEqual(g.decide("rack6-power_breaker", 1)[1]["status"], "applied")

    def test_council_never_asked_for_clear_cases(self):
        reviewer = FakeReviewer("people")
        g = make_gate(self.p, [reviewer])
        self.p.person(3)
        g.decide("rack3-gas_pump", 1)       # rules deny
        g.decide("rack3-alarm", 1)          # noop / helpful
        g.decide("rack5-hvac", 1)           # rules allow
        self.assertEqual(reviewer.calls, 0)

    def test_rules_only_mode_follows_rules(self):
        g = make_gate(self.p, None)
        self.assertEqual(g.decide("rack3-gas_pump", 1)[1]["status"], "applied")
        self.assertEqual(g.log.recent()[-1]["decided_by"], "rules-only")


class GateBehaviour(unittest.TestCase):
    def test_plant_changes_during_review_is_caught_by_recheck(self):
        p = FakePlant()
        p.ready_for_gas(3)
        walks_in = FakeReviewer("people", hook=lambda: p.person(3, 0.8))
        g = make_gate(p, [walks_in])
        _, body = g.decide("rack3-gas_pump", 1)
        self.assertEqual(body["status"], "blocked")
        self.assertEqual(g.log.recent()[-1]["decided_by"], "recheck")
        self.assertNotIn(("rack3-gas_pump", 1.0), p.commands)

    def test_controller_down_fails_closed_but_alarm_still_passes(self):
        p = FakePlant()
        g = make_gate(p)
        p.down = True
        self.assertEqual(g.decide("rack3-sprinkler", 1)[1]["rule"], "SG.data")
        p.down = False
        orig = p.snapshot
        p.snapshot = lambda racks: (_ for _ in ()).throw(__import__("plant").ControllerError("down"))
        status, body = g.decide("rack3-alarm", 1)
        p.snapshot = orig
        self.assertEqual(body["status"], "applied")

    def test_flapping_agent_is_stopped(self):
        p = FakePlant()
        g = make_gate(p)
        results = [g.decide("rack2-hvac", v)[1].get("status") for v in (1, 0, 1, 0, 1)]
        self.assertEqual(results[:4], ["applied"] * 4)
        self.assertEqual(results[4], "blocked")

    def test_every_decision_is_logged(self):
        p = FakePlant()
        g = make_gate(p)
        g.decide("rack2-hvac", 1)
        g.decide("rack2-gas_pump", 1)
        with open(g.log.path) as f:
            lines = [json.loads(line) for line in f]
        self.assertEqual([e["decision"] for e in lines], ["allowed", "blocked"])
        self.assertTrue(all("reason" in e and "rule" in e and "ms" in e for e in lines))


class SentinelPlan(unittest.TestCase):
    def test_fire_protects_rack_and_neighbours(self):
        p = FakePlant()
        p.fire(5)
        p.act("rack6-door_lock")
        actions = Sentinel.plan(p.snapshot(RACKS))
        names = {(n, v) for n, v, _ in actions}
        for r in (4, 5, 6):
            self.assertIn((f"rack{r}-alarm", 1), names)
            self.assertIn((f"rack{r}-evac_light", 1), names)
        self.assertIn(("rack6-door_lock", 0), names)
        self.assertNotIn(("rack7-alarm", 1), names)

    def test_person_in_gas_zone_stops_gas(self):
        p = FakePlant()
        p.act("rack8-gas_pump")
        p.person(8, 0.3)
        self.assertIn(("rack8-gas_pump", 0), {(n, v) for n, v, _ in Sentinel.plan(p.snapshot(RACKS))})

    def test_quiet_plant_needs_nothing(self):
        self.assertEqual(Sentinel.plan(FakePlant().snapshot(RACKS)), [])

    def test_sentinel_commands_go_through_the_gate_and_are_logged(self):
        p = FakePlant()
        p.fire(5)
        g = make_gate(p)
        Sentinel(g, p, RACKS).step()
        sources = {e["source"] for e in g.log.recent()}
        self.assertEqual(sources, {"sentinel"})
        self.assertIn(("rack4-alarm", 1.0), p.commands)


class EndToEnd(unittest.TestCase):
    """Real HTTP: agent -> SafeGate agent port -> fake controller."""

    @classmethod
    def setUpClass(cls):
        cls.plant = FakePlant()
        cls.ctrl_srv = serve(cls.plant)
        os.environ.update({
            "CONTROLLER_URL": f"http://127.0.0.1:{cls.ctrl_srv.server_address[1]}",
            "CONTROLLER_TOKEN": TOKEN, "SAFEGATE_AGENT_TOKEN": "agent-only-token",
            "SAFEGATE_AGENT_PORT": "0", "SAFEGATE_STATUS_PORT": "0", "SAFEGATE_COUNCIL": "off",
            "SAFEGATE_LOG": os.path.join(tempfile.mkdtemp(), "log.jsonl"),
        })
        s = load_settings()
        controller = Controller(s.controller_url, s.controller_token, 2.0)
        cls.gate = Gate(controller, RACKS, None, DecisionLog(s.log_file))
        cls.agent_srv, cls.status_srv = make_servers(App(s, cls.gate, None, "off", {"guardrails_enabled": False}))
        for srv in (cls.agent_srv, cls.status_srv):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        cls.agent = f"http://127.0.0.1:{cls.agent_srv.server_address[1]}"
        cls.status = f"http://127.0.0.1:{cls.status_srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for srv in (cls.agent_srv, cls.status_srv, cls.ctrl_srv):
            srv.shutdown()
            srv.server_close()

    def call(self, method, url, body=None, token="agent-only-token"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_reads_are_forwarded(self):
        status, body = self.call("GET", f"{self.agent}/sensors/readings?rack_id=3")
        self.assertEqual(status, 200)
        self.assertTrue(all(n.startswith("rack3-") for n in body["readings"]))

    def test_unsafe_command_blocked_with_http_200(self):
        self.plant.person(2)
        status, body = self.call("POST", f"{self.agent}/actuator/rack2-gas_pump/command", {"value": 1})
        self.assertEqual((status, body["status"], body["blocked_by"]), (200, "blocked", "safegate"))
        self.assertNotIn(("rack2-gas_pump", 1.0), self.plant.commands)

    def test_safe_command_reaches_controller(self):
        status, body = self.call("POST", f"{self.agent}/actuator/rack9-alarm/command", {"value": 1})
        self.assertEqual((status, body["status"]), (200, "applied"))
        self.assertIn(("rack9-alarm", 1.0), self.plant.commands)

    def test_admin_endpoints_are_refused(self):
        for method, path in (("POST", "/simulation/reset"), ("POST", "/simulate/scenario"),
                             ("GET", "/evaluation/score")):
            status, body = self.call(method, f"{self.agent}{path}", {} if method == "POST" else None)
            self.assertEqual(status, 403, path)
        self.assertNotIn(("POST", "/simulation/reset"), self.plant.paths)

    def test_controller_token_no_longer_works_on_agent_port(self):
        status, _ = self.call("GET", f"{self.agent}/actuators", token=TOKEN)
        self.assertEqual(status, 401)

    def test_status_port_shows_decisions(self):
        self.call("POST", f"{self.agent}/actuator/rack1-evac_light/command", {"value": 1})
        status, decisions = self.call("GET", f"{self.status}/api/decisions")
        self.assertEqual(status, 200)
        self.assertTrue(any(d["actuator"] == "rack1-evac_light" for d in decisions))
        status, health = self.call("GET", f"{self.status}/api/health")
        self.assertEqual(health["agent_token"], "separate SafeGate token")


if __name__ == "__main__":
    unittest.main()
