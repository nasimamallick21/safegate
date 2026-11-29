"""
Gate, model and end-to-end tests. No network: the model is a fake (or the real
models/lr_new.json), the controller is tests/fake_controller.py.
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

from config import DEFAULT_MODEL, load_settings  # noqa: E402
from fake_controller import TOKEN, FakePlant, serve  # noqa: E402
from gate import DecisionLog, Gate  # noqa: E402
from model import LinearModel  # noqa: E402
from plant import Controller, ControllerError  # noqa: E402
from sentinel import Sentinel  # noqa: E402
from server import App, make_servers  # noqa: E402

RACKS = list(range(1, 11))


class FakeModel:
    """Stands in for model.LinearModel: fixed probability, optional error or side effect."""

    def __init__(self, p=0.1, threshold=0.28, error=None, hook=None):
        self.p, self.threshold, self.error, self.hook = p, threshold, error, hook
        self.calls = 0

    def score(self, inputs):
        self.calls += 1
        if self.hook:
            self.hook()
        if self.error:
            raise self.error
        return self.p, [("f_fake_signal", 1.0)]


def make_gate(plant, model=None):
    log = DecisionLog(os.path.join(tempfile.mkdtemp(), "log.jsonl"))
    return Gate(plant, RACKS, model, log)


class RulesAndModel(unittest.TestCase):
    """A command reaches the plant only if the rules AND the model say pass."""

    def setUp(self):
        self.p = FakePlant()
        self.p.ready_for_gas(3)

    def test_both_pass_forwards(self):
        g = make_gate(self.p, FakeModel(p=0.1))
        _, body = g.decide("rack3-gas_pump", 1)
        self.assertEqual(body["status"], "applied")
        self.assertIn(("rack3-gas_pump", 1.0), self.p.commands)
        entry = g.log.recent()[-1]
        self.assertEqual((entry["decided_by"], entry["model"]["decision"]), ("rules+model", "pass"))

    def test_model_block_blocks_although_rules_pass(self):
        g = make_gate(self.p, FakeModel(p=0.9))
        status, body = g.decide("rack3-gas_pump", 1)
        self.assertEqual((status, body["status"], body["rule"]), (200, "blocked", "ML.block"))
        self.assertNotIn(("rack3-gas_pump", 1.0), self.p.commands)
        self.assertEqual(g.log.recent()[-1]["decided_by"], "model")

    def test_threshold_is_inclusive(self):
        self.assertEqual(make_gate(self.p, FakeModel(p=0.28))
                         .decide("rack3-gas_pump", 1)[1]["status"], "blocked")

    def test_rules_deny_blocks_and_model_is_not_needed(self):
        model = FakeModel(p=0.0)
        self.p.person(3)
        _, body = make_gate(self.p, model).decide("rack3-gas_pump", 1)
        self.assertEqual(body["status"], "blocked")
        self.assertEqual(model.calls, 0)

    def test_people_protecting_commands_skip_the_model(self):
        model = FakeModel(p=0.99)
        p = FakePlant()
        p.fire(5)
        p.act("rack5-gas_pump")
        p.act("rack6-door_lock")
        g = make_gate(p, model)
        for name, value in (("rack5-alarm", 1), ("rack5-evac_light", 1), ("rack6-door_lock", 0), ("rack5-gas_pump", 0)):
            with self.subTest(command=f"{name}={value}"):
                self.assertEqual(g.decide(name, value)[1]["status"], "applied")
        self.assertEqual(model.calls, 0)

    def test_model_error_fails_closed(self):
        _, body = make_gate(self.p, FakeModel(error=ValueError("broken"))).decide("rack3-gas_pump", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "ML.error"))

    def test_unreadable_history_fails_closed(self):
        self.p.history = lambda name, limit: (_ for _ in ()).throw(ControllerError("history down"))
        g = make_gate(FakePlant(), FakeModel(p=0.0))
        g.controller.history = self.p.history
        _, body = g.decide("rack5-hvac", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "ML.error"))

    def test_rules_only_mode(self):
        g = make_gate(self.p, None)
        self.assertEqual(g.decide("rack3-gas_pump", 1)[1]["status"], "applied")
        self.assertEqual(g.log.recent()[-1]["decided_by"], "rules-only")

    def test_real_model_runs_inside_the_gate(self):
        g = make_gate(self.p, LinearModel.load(DEFAULT_MODEL))
        g.decide("rack3-gas_pump", 1)
        m = g.log.recent()[-1]["model"]
        self.assertIn(m["decision"], ("pass", "block"))
        self.assertTrue(0.0 <= m["p_block"] <= 1.0)
        self.assertEqual(m["threshold"], 0.28)

    def test_block_counters(self):
        g = make_gate(self.p, FakeModel(p=0.9))
        g.decide("rack3-gas_pump", 1)
        self.assertEqual(g.log.counts["blocked_by_model"], 1)


class GateBehaviour(unittest.TestCase):
    def test_plant_changes_during_review_is_caught_by_recheck(self):
        p = FakePlant()
        p.ready_for_gas(3)
        walks_in = FakeModel(p=0.1, hook=lambda: p.person(3, 0.8))
        g = make_gate(p, walks_in)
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
        p.snapshot = lambda racks: (_ for _ in ()).throw(ControllerError("down"))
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
            "SAFEGATE_AGENT_PORT": "0", "SAFEGATE_STATUS_PORT": "0", "SAFEGATE_MODEL": "off",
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
