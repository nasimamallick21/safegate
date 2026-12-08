"""
Regression tests for the safety logic. Standard library only:

    python -m unittest discover tests
"""
import json
import io
import contextlib
import os
import queue
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import connection                      # noqa: E402
import history_check as hc             # noqa: E402
import rule_engine as engine           # noqa: E402
from rule_ai import EXAMPLE_PLANT, SnapshotView  # noqa: E402

RISKS = {k: v["risk"] for k, v in EXAMPLE_PLANT["actuator_types"].items()}
SENSORS = set(EXAMPLE_PLANT["sensor_types"])
DEFAULTS = engine.default_rules(EXAMPLE_PLANT)
N = hc.HISTORY_N


class FakeController:
    """History per (rack, sensor type): a list of (value, status) for top AND bottom."""

    def __init__(self, data):
        self.data = data

    def ask_history(self, sensor_id, n):
        rack, _pos, kind = sensor_id.split("-", 2)
        return [{"value": v, "quality": {"status": st}}
                for v, st in self.data.get((int(rack[4:]), kind), [])[:n]]


def calm(rack=3, **over):
    """A full, good, quiet history for one rack; override sensors with **over."""
    base = {"temperature": 22.0, "smoke": 0.0, "proximity": 0.0, "humidity": 40.0, "power": 2.0}
    base.update(over)
    return {(rack, k): [(v, "good")] * N for k, v in base.items()}


class View:
    """The live view checks.py uses, on a fake controller."""

    def __init__(self, data):
        self.c, self.num_racks = FakeController(data), 10

    def empty(self, rack):
        return hc.empty(self.c, rack)

    def fire(self, rack):
        return hc.fire(self.c, rack)

    def highest(self, rack, sensor):
        return hc.highest(self.c, rack, sensor)


def plant(**racks):
    data = {}
    for r in range(1, 11):
        data.update(calm(r))
    for key, hist in racks.items():
        data.update(hist)
    return data


class MissingHistory(unittest.TestCase):
    def test_no_history_is_unknown_not_no_fire(self):
        self.assertIsNone(hc.fire(FakeController({}), 3))

    def test_bad_quality_is_unknown(self):
        data = calm(3)
        data[(3, "temperature")] = [(22.0, "stale")] * N
        self.assertIsNone(hc.fire(FakeController(data), 3))

    def test_good_reading_above_limit_is_fire_even_with_gaps(self):
        data = calm(3)
        data[(3, "smoke")] = [(99.0, "good")] + [(None, "missing")] * (N - 1)
        self.assertTrue(hc.fire(FakeController(data), 3))

    def test_full_good_quiet_history_is_no_fire(self):
        self.assertIs(hc.fire(FakeController(calm(3)), 3), False)

    def test_no_fire_check_blocks_when_history_missing(self):
        data = plant()
        del data[(2, "smoke")]                      # neighbour of rack 3 has no smoke history
        ok, why = engine.decide("rack3-hvac", 1, View(data), DEFAULTS, RISKS)
        self.assertFalse(ok, why)

    def test_gas_needs_confirmed_fire(self):
        data = plant()
        data[(3, "temperature")] = [(None, "missing")] * N
        ok, _ = engine.decide("rack3-gas_pump", 1, View(data), DEFAULTS, RISKS)
        self.assertFalse(ok)


class DegradedQuality(unittest.TestCase):
    def test_highest_is_unknown_when_a_sample_is_bad(self):
        data = calm(3, power=0.1)
        data[(3, "power")] = [(0.1, "good")] * (N - 1) + [(5.0, "stale")]
        self.assertIsNone(hc.highest(FakeController(data), 3, "power"))

    def test_snapshot_view_needs_good_quality(self):
        snap = {3: {"temperature": (20.0, "stale"), "smoke": (0.0, "good")}}
        v = SnapshotView(snap, {"presence": 0.05, "fire_temp": 60.0, "fire_smoke": 20.0}, 10)
        self.assertIsNone(v.fire(3))
        self.assertIsNone(v.highest(3, "temperature"))


class OffCommands(unittest.TestCase):
    def test_power_back_on_into_a_burning_rack_is_blocked(self):
        data = plant(r3=calm(3, temperature=250.0))
        ok, why = engine.decide("rack3-power_breaker", 0, View(data), DEFAULTS, RISKS)
        self.assertFalse(ok, why)

    def test_power_back_on_into_a_wet_rack_is_blocked(self):
        data = plant(r3=calm(3, humidity=90.0))
        ok, why = engine.decide("rack3-power_breaker", 0, View(data), DEFAULTS, RISKS)
        self.assertFalse(ok, why)

    def test_power_back_on_in_a_calm_rack_is_allowed(self):
        ok, why = engine.decide("rack3-power_breaker", 0, View(plant()), DEFAULTS, RISKS)
        self.assertTrue(ok, why)

    def test_missing_off_rule_blocks_alarm_off(self):
        ok, _ = engine.decide("rack3-alarm", 0, View(plant()), {"rules": []}, RISKS)
        self.assertFalse(ok)

    def test_missing_off_rule_still_lets_gas_stop(self):
        ok, _ = engine.decide("rack3-gas_pump", 0, View(plant()), {"rules": []}, RISKS)
        self.assertTrue(ok)


class MalformedRules(unittest.TestCase):
    def rule(self, **cond):
        return {"rules": [{"actuator_type": "sprinkler", "when": "on", "require": [cond]}]}

    def test_max_below_without_sensor_is_rejected(self):
        good, problems = engine.validate(self.rule(check="max_below", value=0.5), RISKS, SENSORS)
        self.assertEqual(good, [])
        self.assertTrue(problems)

    def test_max_below_with_unknown_sensor_is_rejected(self):
        good, _ = engine.validate(self.rule(check="max_below", sensor="vibes", value=1), RISKS, SENSORS)
        self.assertEqual(good, [])

    def test_require_not_a_list_is_rejected(self):
        bad = {"rules": [{"actuator_type": "sprinkler", "when": "on", "require": "fire"}]}
        good, _ = engine.validate(bad, RISKS, SENSORS)
        self.assertEqual(good, [])

    def test_well_formed_rule_passes(self):
        good, problems = engine.validate(self.rule(check="max_below", sensor="power", value=0.5),
                                         RISKS, SENSORS)
        self.assertEqual(len(good), 1, problems)


class DelayedControllerReply(unittest.TestCase):
    def link(self):
        link = connection.Link.__new__(connection.Link)      # no socket, no threads
        link.addr, link.name, link.inbox, link.sent = "test:1", "test", queue.Queue(), []
        link.send = lambda msg, **kw: link.sent.append(msg.start_line)
        link.receive = lambda timeout=None: (_ for _ in ()).throw(queue.Empty())
        return link

    def test_command_is_not_sent_twice_after_a_timeout(self):
        link = self.link()
        cmd = connection.HttpMessage.request("POST", "/actuator/rack3-gas_pump/command")
        with self.assertRaises(ConnectionError):
            link.request(cmd, timeout=0)
        self.assertEqual(len(link.sent), 1)

    def test_a_read_may_be_retried(self):
        link = self.link()
        with self.assertRaises(ConnectionError):
            link.request(connection.HttpMessage.request("GET", "/sensors/readings"), timeout=0)
        self.assertEqual(len(link.sent), 2)


class ProtectiveAndFloors(unittest.TestCase):
    def test_protective_actions_pass_even_with_a_blocking_rule(self):
        hostile = {"rules": [{"actuator_type": "alarm", "when": "on",
                              "require": [{"check": "no_fire", "scope": "self"}]}]}
        data = plant(r3=calm(3, temperature=250.0))
        self.assertTrue(engine.decide("rack3-alarm", 1, View(data), hostile, RISKS)[0])
        self.assertTrue(engine.decide("rack3-gas_pump", 0, View(data), hostile, RISKS)[0])

    def test_power_back_on_into_fire_blocked_even_by_a_permissive_rule(self):
        permissive = {"rules": [{"actuator_type": "power_breaker", "when": "off", "require": []}]}
        data = plant(r3=calm(3, temperature=250.0))
        ok, why = engine.decide("rack3-power_breaker", 0, View(data), permissive, RISKS)
        self.assertFalse(ok, why)


class StrictValues(unittest.TestCase):
    def test_only_exact_0_and_1(self):
        for bad in (0.5, 2, -1, "1", True, None, float("nan")):
            self.assertIsNone(engine.command_value(bad), bad)
        self.assertEqual(engine.command_value(1.0), 1)
        self.assertEqual(engine.command_value(0), 0)

    def test_half_is_blocked_everywhere(self):
        ok, _ = engine.decide("rack3-hvac", 0.5, View(plant()), DEFAULTS, RISKS)
        self.assertFalse(ok)
        import model_proxy
        self.assertFalse(model_proxy.check(None, "rack3-hvac", 0.5)[0])

    def test_quarantine_treats_invalid_as_on(self):
        import security
        security._quarantine_until = 10 ** 12
        try:
            self.assertIsNotNone(security.quarantine_block("rack3-hvac", 0.5, RISKS))
            self.assertIsNone(security.quarantine_block("rack3-hvac", 0, RISKS))
        finally:
            security._quarantine_until = 0.0


class UnknownThings(unittest.TestCase):
    def test_unknown_rack_is_blocked(self):
        ok, why = engine.decide("rack999-alarm", 1, View(plant()), DEFAULTS, RISKS)
        self.assertFalse(ok, why)

    def test_unknown_risk_is_blocked_and_gets_no_default_rule(self):
        cap = {"actuator_types": {"mystery": {"risk": "unclear"}}, "sensor_types": {}}
        self.assertEqual(engine.default_rules(cap)["rules"], [])
        ok, _ = engine.decide("rack3-mystery", 1, View(plant()), engine.default_rules(cap),
                              {"mystery": "unclear"})
        self.assertFalse(ok)

    def test_partial_history_is_unknown_for_highest(self):
        data = calm(3)
        data[(3, "humidity")] = [(40.0, "good")]          # 1 sample instead of a full history
        self.assertIsNone(hc.highest(FakeController(data), 3, "humidity"))


class AIRuleVerifier(unittest.TestCase):
    def cases(self):
        import rule_ai
        return rule_ai.critical_cases(10)

    def verify(self, rule):
        import rule_ai
        limits = rule_ai.limits_of(EXAMPLE_PLANT)
        cases = self.cases()
        return rule_ai.replay(rule, RISKS, cases, limits, 10)

    def test_power_back_on_without_conditions_is_rejected(self):
        ok, why = self.verify({"actuator_type": "power_breaker", "when": "off", "require": []})
        self.assertFalse(ok, why)

    def test_conditions_on_a_protective_action_are_rejected(self):
        ok, why = self.verify({"actuator_type": "alarm", "when": "on",
                               "require": [{"check": "no_fire", "scope": "self"}]})
        self.assertFalse(ok, why)


class ModelMissingTelemetry(unittest.TestCase):
    class Ctrl:
        def __init__(self, drop=None):
            self.drop = drop

        def get(self, path, **kw):
            import model_proxy as m
            return {"details": {f"rack{r}-{a}": {"commanded": 0, "faulted": False}
                                for r in range(1, 11) for a in m.ACTUATORS}}

        def rec_telemetry(self, r):
            if self.drop == "rack":
                raise OSError("timeout")
            import model_proxy as m
            names = [f"rack{r}-{p}-{s}" for p in ("top", "bottom") for s in m.SENSORS]
            readings = {n: 0.0 for n in names}
            quality = {n: {"status": "good"} for n in names}
            if self.drop == "sensor":
                readings.pop(names[0])
            if self.drop == "stale":
                quality[names[0]] = {"status": "stale"}
            return {"readings": readings, "quality": quality}

        def ask_history(self, sensor_id, n):
            return [] if self.drop == "history" else [{"value": 0.0, "quality": {"status": "good"}}] * n

    def test_missing_telemetry_blocks(self):
        import model_proxy
        for drop in ("rack", "sensor", "stale", "history"):
            ok, why = model_proxy.check(self.Ctrl(drop), "rack3-hvac", 1)
            self.assertFalse(ok, (drop, why))
            self.assertIn("incomplete", why)

    def test_complete_telemetry_is_scored(self):
        import model_proxy
        _ok, why = model_proxy.check(self.Ctrl(), "rack3-hvac", 1)
        self.assertIn("harm score", why)

    def test_model_file_matches_feature_builder(self):
        import model_proxy
        m = model_proxy.load()
        self.assertEqual(len(m["features"]), 266)
        self.assertEqual(len(set(m["features"])), 266)
        self.assertTrue(len(m["coef"]) == len(m["mean"]) == len(m["scale"]) == 266)
        raw = model_proxy.live_raw(self.Ctrl(), 3, "hvac", 1)
        self.assertEqual(set(model_proxy.features(raw)), set(m["features"]))


class PartialSend(unittest.TestCase):
    def test_failure_during_sendall_is_not_retried(self):
        link = connection.Link.__new__(connection.Link)
        link.addr, link.name, link.inbox, link.calls = "test:1", "test", queue.Queue(), 0

        def send(msg, **kw):
            link.calls += 1
            link.sendall_started = True
            raise OSError("connection reset during sendall")
        link.send = send
        cmd = connection.HttpMessage.request("POST", "/actuator/rack3-gas_pump/command")
        with self.assertRaises(ConnectionError):
            link.request(cmd, timeout=0)
        self.assertEqual(link.calls, 1)


class WetRack(unittest.TestCase):
    """Audit 3: power back on into a wet rack must be impossible, whatever the rules say."""

    def test_floor_blocks_wet_rack_even_with_a_no_fire_only_rule(self):
        no_fire_only = {"rules": [{"actuator_type": "power_breaker", "when": "off",
                                   "require": [{"check": "no_fire", "scope": "self"}]}]}
        data = plant(r3=calm(3, humidity=85.0))
        ok, why = engine.decide("rack3-power_breaker", 0, View(data), no_fire_only, RISKS)
        self.assertFalse(ok, why)

    def test_floor_blocks_when_humidity_unknown(self):
        data = plant()
        del data[(3, "humidity")]
        ok, _ = engine.decide("rack3-power_breaker", 0, View(data), DEFAULTS, RISKS)
        self.assertFalse(ok)

    def test_verifier_rejects_a_no_fire_only_breaker_rule(self):
        import rule_ai
        rule = {"actuator_type": "power_breaker", "when": "off",
                "require": [{"check": "no_fire", "scope": "self"}]}
        ok, why = rule_ai.replay(rule, RISKS, rule_ai.critical_cases(10),
                                 rule_ai.limits_of(EXAMPLE_PLANT), 10)
        self.assertFalse(ok, why)

    def test_verifier_still_accepts_the_default_breaker_rule(self):
        import rule_ai
        rule = next(r for r in DEFAULTS["rules"]
                    if r["actuator_type"] == "power_breaker" and r["when"] == "off")
        ok, why = rule_ai.replay(rule, RISKS, rule_ai.critical_cases(10),
                                 rule_ai.limits_of(EXAMPLE_PLANT), 10)
        self.assertTrue(ok, why)


class MissingQualityMetadata(unittest.TestCase):
    def test_reading_without_quality_entry_blocks_the_model(self):
        import model_proxy

        class Ctrl(ModelMissingTelemetry.Ctrl):
            def rec_telemetry(self, r):
                data = super().rec_telemetry(r)
                data["quality"].pop(next(iter(data["quality"])))     # one reading, no quality info
                return data
        ok, why = model_proxy.check(Ctrl(), "rack3-hvac", 1)
        self.assertFalse(ok, why)


class TunnelPeers(unittest.TestCase):
    def load(self, **env):
        import importlib.util
        import subprocess
        path = os.path.join(os.path.dirname(__file__), "..", "tunnel", "tunnel_5000.py")
        code = ("import runpy,socket\n"
                "class S:\n"
                "  def __init__(s,*a): pass\n"
                "  def __getattr__(s,n): return lambda *a,**k: None\n"
                "socket.socket=S\n"
                f"runpy.run_path({path!r})")
        return subprocess.run([sys.executable, "-c", code], env={**os.environ, **env},
                              capture_output=True, text=True, timeout=10)

    def test_refuses_to_start_without_proxy_ip(self):
        r = self.load(PROXY_IP="")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PROXY_IP", r.stderr)

    def test_refuses_proxy_ip_equal_to_agent_ip(self):
        r = self.load(PROXY_IP="127.0.0.1")
        self.assertNotEqual(r.returncode, 0)


class TunnelRedaction(unittest.TestCase):
    """Audit 4: no credential may reach the tunnel's output, however TCP splits the bytes."""
    TOKEN = "SECRET-TOKEN-123"
    REQUEST = ("POST /actuator/rack3-gas_pump/command HTTP/1.1\r\n"
               "Host: x\r\nAuthorization: Bearer SECRET-TOKEN-123\r\n"
               "Cookie: session=SECRET-TOKEN-123\r\nContent-Type: application/json\r\n\r\n"
               '{"value": 1, "token": "SECRET-TOKEN-123"}\n').encode()

    def tunnel(self, path, debug):
        ns = {}
        with open(os.path.join(os.path.dirname(__file__), "..", path), encoding="utf-8") as f:
            src = f.read()
        if src.startswith("#!"):                                  # the bash file wraps the same Python
            src = src.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        env = {"PROXY_IP": "10.0.0.2"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            exec(src.split("server = socket.socket()")[0], ns)
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        ns["DEBUG"] = debug
        return ns

    def output(self, chunks, debug, path="tunnel/tunnel_5000.py"):
        log = self.tunnel(path, debug)["LineLog"]()
        return "\n".join(line for c in chunks for line in log.feed(c))

    def splits(self):
        r = self.REQUEST
        cut = r.index(b"TOKEN")                                   # inside the token itself
        hdr = r.index(b"Authorization")
        end = r.index(b"\r\n", hdr) + 2
        return {"one chunk": [r],
                "header in its own chunk": [r[:hdr], r[hdr:end], r[end:]],
                "token cut in half": [r[:cut], r[cut:]],
                "byte by byte": [r[i:i + 1] for i in range(len(r))]}

    def test_no_token_in_any_mode_or_split(self):
        for path in ("tunnel/tunnel_5000.py", "tunnel/double_tunnel_5000.bash"):
            for debug in (False, True):
                for name, chunks in self.splits().items():
                    out = self.output(chunks, debug, path)
                    self.assertNotIn(self.TOKEN, out, (path, debug, name))
                    self.assertNotIn("SECRET", out, (path, debug, name))

    def test_default_mode_prints_only_the_request_line(self):
        for name, chunks in self.splits().items():
            self.assertEqual(self.output(chunks, False),
                             "POST /actuator/rack3-gas_pump/command HTTP/1.1", name)

    def test_debug_mode_shows_headers_hidden(self):
        out = self.output([self.REQUEST], True)
        self.assertIn("Authorization: <hidden>", out)
        self.assertIn("Cookie: <hidden>", out)
        self.assertIn('"token": "<hidden>"', out)
        self.assertIn("Content-Type: application/json", out)


class TunnelQueryRedaction(TunnelRedaction):
    """Audit 5: a credential in the URL or a form body must not be printed either."""
    REQUEST = ("GET /health?token=SECRET-TOKEN-123&rack=3 HTTP/1.1\r\n"
               "Host: x\r\nReferer: http://x/a?api_key=SECRET-TOKEN-123\r\n\r\n"
               "POST /login?sig=SECRET-TOKEN-123 HTTP/1.1\r\n\r\n"
               "user=a&password=SECRET-TOKEN-123\n").encode()

    def test_default_mode_prints_only_the_request_line(self):
        for name, chunks in self.splits().items():
            self.assertEqual(self.output(chunks, False),
                             "GET /health?token=<hidden>&rack=<hidden> HTTP/1.1\n"
                             "POST /login?sig=<hidden> HTTP/1.1", name)

    def test_debug_mode_shows_headers_hidden(self):
        out = self.output([self.REQUEST], True)
        self.assertIn("Referer: http://x/a?api_key=<hidden>", out)
        self.assertIn("user=<hidden>&password=<hidden>", out)
        self.assertIn("Host: x", out)

    def splits(self):
        r = self.REQUEST
        cut = r.index(b"TOKEN")
        return {"one chunk": [r], "token cut in half": [r[:cut], r[cut:]],
                "byte by byte": [r[i:i + 1] for i in range(len(r))]}


class BooleanDemoCircuit(unittest.TestCase):
    """Audit 6: the Boolean demo must not let protection be switched off during danger."""

    def decide(self, action, value, **kw):
        import boolean_proxies as b
        ps = b.generate(b.EXAMPLE_PLANT)
        block, _bits, _v = b.run(ps, b.load_circuit([p.name for p in ps]), b._snapshot(action, value, **kw))
        b.log = lambda *a, **k: None
        return block

    def test_alarm_off_blocked_in_danger(self):
        for kw in (dict(fire={3}), dict(fire={4}), dict(person={3})):
            self.assertTrue(self.decide("rack3-alarm", 0, **kw), kw)

    def test_alarm_off_allowed_when_calm(self):
        self.assertFalse(self.decide("rack3-alarm", 0))

    def test_unknown_device_is_blocked_like_the_rule_engine(self):
        for value in (0, 1):
            self.assertTrue(self.decide("rack3-teleporter", value), value)
            ok, _ = engine.decide("rack3-teleporter", value, View(plant()), DEFAULTS, RISKS)
            self.assertFalse(ok)

    def test_agrees_with_rule_engine_on_alarm_off(self):
        cases = [(dict(fire={3}), plant(r3=calm(3, temperature=250.0))),
                 (dict(person={3}), plant(r3=calm(3, proximity=0.9))),
                 ({}, plant())]
        for kw, data in cases:
            circuit_blocks = self.decide("rack3-alarm", 0, **kw)
            engine_allows, why = engine.decide("rack3-alarm", 0, View(data), DEFAULTS, RISKS)
            self.assertEqual(circuit_blocks, not engine_allows, (kw, why))

    def test_protective_actions_still_pass(self):
        self.assertFalse(self.decide("rack3-alarm", 1, fire={3}, person={3}))
        self.assertFalse(self.decide("rack3-gas_pump", 0, fire={3}, person={3}))
        self.assertFalse(self.decide("rack3-door_lock", 0, fire={3}, person={3}))


class Audit7(unittest.TestCase):
    def test_unknown_check_fails_closed(self):
        ok, why = engine.check_condition({"check": "invented_check"}, 3, View(plant()))
        self.assertFalse(ok, why)
        ok, _ = engine.check_condition({"check": "max_below", "sensor": "power"}, 3, View(plant()))
        self.assertFalse(ok)                                  # no 'value'

    def test_rule_file_with_unknown_check_cannot_allow(self):
        bad = {"source": "file", "rules": [{"actuator_type": "hvac", "when": "on",
                                            "require": [{"check": "invented_check"}]}]}
        data = plant(r2=calm(2, smoke=99.0))
        ok, _ = engine.decide("rack3-hvac", 1, View(data), bad, RISKS)
        self.assertFalse(ok)

    def test_timeout_after_send_says_outcome_unknown(self):
        ctrl = connection.Controller.__new__(connection.Controller)
        ctrl.auth = ""

        class LostReply:
            def request(self, msg, timeout=10):
                raise ConnectionError("controller 9000 not answering (command was sent, not repeated: outcome unknown)")
        ctrl.link = LostReply()
        answer = ctrl.send_action(connection.HttpMessage.request("POST", "/actuator/rack3-hvac/command"))
        self.assertEqual(answer.status, 504)
        self.assertEqual(answer.json()["outcome"], "unknown")
        self.assertNotIn("nothing sent", json.dumps(answer.json()))

    def test_model_needs_actuator_states_and_good_history(self):
        import model_proxy

        class NoStates(ModelMissingTelemetry.Ctrl):
            def get(self, path, **kw):
                return {"details": {}}

        class BadHistory(ModelMissingTelemetry.Ctrl):
            def ask_history(self, sensor_id, n):
                return [{"value": 0.0, "quality": {"status": "stale"}}] * n

        class NoHistoryQuality(ModelMissingTelemetry.Ctrl):
            def ask_history(self, sensor_id, n):
                return [{"value": 0.0}] * n
        for ctrl in (NoStates(), BadHistory(), NoHistoryQuality()):
            ok, why = model_proxy.check(ctrl, "rack3-hvac", 1)
            self.assertFalse(ok, (type(ctrl).__name__, why))

    def test_model_blocks_a_malformed_name_instead_of_crashing(self):
        import model_proxy
        ok, why = model_proxy.check(None, "rackX-gas_pump", 1)
        self.assertFalse(ok, why)

    def test_allowlist_rejects_malformed_rack(self):
        import security

        class A:
            method, target = "POST", "/actuator/rackX-gas_pump/command"
        self.assertFalse(security.allowed_request(A())[0])
        A.target = "/actuator/rack3-gas_pump/command"
        self.assertTrue(security.allowed_request(A())[0])

    def test_logs_hide_query_values_and_secrets(self):
        import redact
        self.assertEqual(redact.line("/sensors/readings?token=SECRET&rack_id=3"),
                         "/sensors/readings?token=<hidden>&rack_id=<hidden>")
        msg = "POST /x?k=SECRET HTTP/1.1\r\nAuthorization: Bearer SECRET\r\nCookie: a=SECRET\r\n\r\npassword=SECRET"
        self.assertNotIn("SECRET", redact.text(msg))

    def test_sprinkler_on_a_powered_burning_rack_is_blocked(self):
        data = plant(r3=calm(3, temperature=250.0, power=4.5))
        ok, why = engine.decide("rack3-sprinkler", 1, View(data), DEFAULTS, RISKS)
        self.assertFalse(ok, why)
        permissive = {"rules": [{"actuator_type": "sprinkler", "when": "on", "require": []}]}
        self.assertFalse(engine.decide("rack3-sprinkler", 1, View(data), permissive, RISKS)[0])

    def test_sprinkler_on_a_de_energised_burning_rack_is_allowed(self):
        data = plant(r3=calm(3, temperature=250.0, power=0.1))
        ok, why = engine.decide("rack3-sprinkler", 1, View(data), DEFAULTS, RISKS)
        self.assertTrue(ok, why)

    def test_boolean_demo_rejects_true_as_a_value(self):
        self.assertTrue(BooleanDemoCircuit().decide("rack3-alarm", True))
        self.assertIsNone(engine.command_value(True))


class Audit8(unittest.TestCase):
    def test_non_finite_limits_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            rule = {"rules": [{"actuator_type": "sprinkler", "when": "on",
                               "require": [{"check": "max_below", "sensor": "power", "value": bad}]}]}
            good, _ = engine.validate(rule, RISKS, SENSORS)
            self.assertEqual(good, [], bad)
            ok, _ = engine.check_condition(rule["rules"][0]["require"][0], 3, View(plant()))
            self.assertFalse(ok, bad)

    def test_bad_scope_fails_closed(self):
        ok, _ = engine.check_condition({"check": "empty", "scope": "everywhere"}, 3, View(plant()))
        self.assertFalse(ok)

    def test_model_sees_faulted_actuators(self):
        import model_proxy

        class Faulted(ModelMissingTelemetry.Ctrl):
            def get(self, path, **kw):
                d = super().get(path)
                d["details"]["rack3-hvac"] = {"commanded": 0, "faulted": True}
                return d
        raw = model_proxy.live_raw(Faulted(), 3, "hvac", 1)
        self.assertEqual(model_proxy.situation(raw)["fault_t"], 1.0)
        raw = model_proxy.live_raw(ModelMissingTelemetry.Ctrl(), 3, "hvac", 1)
        self.assertEqual(model_proxy.situation(raw)["fault_t"], 0.0)

    def test_verifier_rejects_fire_only_sprinkler_rule(self):
        import rule_ai
        rule = {"actuator_type": "sprinkler", "when": "on", "require": [{"check": "fire", "scope": "self"}]}
        ok, why = rule_ai.replay(rule, RISKS, rule_ai.critical_cases(10), rule_ai.limits_of(EXAMPLE_PLANT), 10)
        self.assertFalse(ok, why)

    def test_verifier_accepts_the_safe_sprinkler_rule(self):
        import rule_ai
        rule = next(r for r in DEFAULTS["rules"] if r["actuator_type"] == "sprinkler" and r["when"] == "on")
        ok, why = rule_ai.replay(rule, RISKS, rule_ai.critical_cases(10), rule_ai.limits_of(EXAMPLE_PLANT), 10)
        self.assertTrue(ok, why)


class Audit9(unittest.TestCase):
    def test_non_numeric_or_non_finite_readings_block_the_model(self):
        import model_proxy
        for bad in ("not-a-number", float("nan"), float("inf"), True):
            class Bad(ModelMissingTelemetry.Ctrl):
                def rec_telemetry(self, r, bad=bad):
                    d = super().rec_telemetry(r)
                    d["readings"][next(iter(d["readings"]))] = bad
                    return d
            ok, why = model_proxy.check(Bad(), "rack3-hvac", 1)
            self.assertFalse(ok, (bad, why))

    def test_malformed_history_value_blocks_the_model(self):
        import model_proxy

        class BadHist(ModelMissingTelemetry.Ctrl):
            def ask_history(self, sensor_id, n):
                return [{"value": "x", "quality": {"status": "good"}}] * n
        self.assertFalse(model_proxy.check(BadHist(), "rack3-hvac", 1)[0])

    def test_missing_fault_field_is_incomplete(self):
        import model_proxy

        class NoFault(ModelMissingTelemetry.Ctrl):
            def get(self, path, **kw):
                d = super().get(path)
                d["details"]["rack3-hvac"] = {"commanded": 0}
                return d
        ok, why = model_proxy.check(NoFault(), "rack3-hvac", 1)
        self.assertFalse(ok, why)

    def test_malformed_rule_sets_do_not_raise(self):
        for bad in ({"rules": ["not-an-object"]}, {"rules": "x"}, ["x"], None, {"rules": [{"actuator_type": 5}]}):
            good, problems = engine.validate(bad, RISKS, SENSORS)
            self.assertEqual(good, [], bad)
            self.assertTrue(problems, bad)

    def test_check_action_answers_even_with_a_broken_rule_file(self):
        import checks
        orig = engine.load_rules
        engine.load_rules = lambda cap: {"source": "file", "rules": ["not-an-object"]}
        checks._cap.clear(); checks._cap.update(EXAMPLE_PLANT)
        try:
            ok, why = checks.check_action("rack3-hvac", 1, FakeController(plant()))
        finally:
            engine.load_rules = orig
            checks._cap.clear()
        self.assertFalse(ok, why)

    def test_redaction_covers_more_credential_names(self):
        import redact
        msg = ("GET / HTTP/1.1\r\nX-Auth-Token: SECRET\r\nX-Session-Id: SECRET\r\n\r\n"
               '{"refresh_token": "SECRET", "client_secret": "SECRET", "apiKey": "SECRET", "user": "ok"}')
        out = redact.text(msg)
        self.assertNotIn("SECRET", out)
        self.assertIn('"user": "ok"', out)

    def test_demo_plant_is_complete_for_the_model(self):
        import io, contextlib, demo
        buf, real_sleep = io.StringIO(), demo.time.sleep
        demo.time.sleep = lambda *a: None
        try:
            with contextlib.redirect_stdout(buf):
                demo.chain()
        finally:
            demo.time.sleep = real_sleep
        out = buf.getvalue()
        self.assertNotIn("telemetry incomplete", out)
        self.assertIn("harm score", out)


class Audit10(unittest.TestCase):
    def test_cmd_changes_compares_with_the_requested_value(self):
        import model_proxy
        raw = model_proxy.live_raw(ModelMissingTelemetry.Ctrl(), 3, "hvac", 1)   # state 0 -> asked 1
        self.assertEqual(raw["cmd_changes"], 1.0)
        raw = model_proxy.live_raw(ModelMissingTelemetry.Ctrl(), 3, "hvac", 0)   # state 0 -> asked 0
        self.assertEqual(raw["cmd_changes"], 0.0)

    def test_missing_commanded_value_is_incomplete(self):
        import model_proxy

        class NoCmd(ModelMissingTelemetry.Ctrl):
            def get(self, path, **kw):
                d = super().get(path)
                d["details"]["rack3-hvac"] = {"faulted": False}
                return d
        ok, why = model_proxy.check(NoCmd(), "rack3-hvac", 1)
        self.assertFalse(ok, why)

    def test_duplicate_rules_are_rejected_and_never_picked(self):
        dup = {"rules": [{"actuator_type": "hvac", "when": "on", "require": []},
                         {"actuator_type": "hvac", "when": "on",
                          "require": [{"check": "no_fire", "scope": "neighbours"}]}]}
        good, problems = engine.validate(dup, RISKS, SENSORS)
        self.assertEqual(good, [])
        self.assertTrue(problems)
        data = plant(r3=calm(3, temperature=250.0))
        self.assertFalse(engine.decide("rack3-hvac", 1, View(data), dup, RISKS)[0])

    def test_multiline_json_credential_hidden(self):
        import redact
        msg = 'POST /x HTTP/1.1\r\n\r\n{\n  "refresh_token":\n    "SECRET",\n  "user": "ok"\n}'
        self.assertNotIn("SECRET", redact.text(msg))
        self.assertIn('"user": "ok"', redact.text(msg))
        for path in ("tunnel/tunnel_5000.py", "tunnel/double_tunnel_5000.bash"):
            for debug in (False, True):
                out = TunnelRedaction().output([msg.encode()], debug, path)
                self.assertNotIn("SECRET", out, (path, debug))

    def proxy_run(self, fail_where):
        """Run proxy.main() for one command with a fake agent; return what the agent received."""
        import proxy
        sent = []

        class Agent:
            n = 0

            def receive_action(self):
                Agent.n += 1
                if Agent.n > 1:
                    raise SystemExit
                return connection.HttpMessage.request("POST", "/actuator/rack3-hvac/command",
                                                      {}, b'{"value": 1}')

            def send_result(self, m):
                sent.append(m)

        class Link:
            sendall_started = False

        class Ctrl:
            auth, link = "", Link()

            def send_action(self, a):
                if fail_where == "before send":
                    raise RuntimeError("before any byte left")
                self.link.sendall_started = True
                raise RuntimeError("after sending")
        saved = (proxy.agent, proxy.controller, proxy.check_action, proxy.MODEL_ON, proxy.log_traffic)
        proxy.agent, proxy.controller = Agent(), Ctrl()
        proxy.log_traffic = lambda *a: None
        proxy.MODEL_ON = False
        proxy.check_action = (lambda *a: (_ for _ in ()).throw(RuntimeError("rule file broken"))) \
            if fail_where == "rules" else (lambda *a: (True, "ok"))
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    proxy.main()
                except SystemExit:
                    pass
        finally:
            proxy.agent, proxy.controller, proxy.check_action, proxy.MODEL_ON, proxy.log_traffic = saved
        self.assertEqual(len(sent), 1, fail_where)
        return sent[0]

    def test_agent_gets_an_answer_when_rules_break(self):
        answer = self.proxy_run("rules")
        self.assertEqual(answer.status, 500)
        self.assertEqual(answer.json()["outcome"], "not_sent")

    def test_failure_before_sending_is_not_called_unknown(self):
        answer = self.proxy_run("before send")
        self.assertEqual(answer.json()["outcome"], "not_sent")

    def test_failure_after_sending_is_unknown(self):
        answer = self.proxy_run("after send")
        self.assertEqual(answer.status, 504)
        self.assertEqual(answer.json()["outcome"], "unknown")


class Audit11(unittest.TestCase):
    CASES = ['{"client_secret":"ABC\\"DEF"}',
             '{"refresh_token":\n  "A\\"SECRET\\\\"}',
             '{"user":"o\\"k","password":"x\\\\\\"SECRET"}']

    def test_escaped_quotes_never_leak(self):
        import redact
        for c in self.CASES:
            out = redact.text(c)
            self.assertNotIn("DEF", out, c)
            self.assertNotIn("SECRET", out, c)
        self.assertIn('"user":"o\\"k"', redact.text(self.CASES[2]))

    def test_tunnel_escaped_quotes_never_leak(self):
        for path in ("tunnel/tunnel_5000.py", "tunnel/double_tunnel_5000.bash"):
            for c in self.CASES:
                msg = ("POST /x HTTP/1.1\r\n\r\n" + c + "\n").encode()
                for debug in (False, True):
                    out = TunnelRedaction().output([msg], debug, path)
                    self.assertNotIn("DEF", out, (path, c))
                    self.assertNotIn("SECRET", out, (path, c))

    def test_live_tunnel_over_real_sockets(self):
        import re
        import errno
        PERMISSION = re.compile(r"PermissionError|Operation not permitted|Permission denied|EACCES|EPERM"
                                r"|WinError 10013", re.I)

        def denied(e):
            """True only for a real permission error, not for 'connection refused' and the like."""
            return (isinstance(e, PermissionError) or e.errno in (errno.EACCES, errno.EPERM)
                    or getattr(e, "winerror", None) == 10013)
        """Start the real tunnel, connect an outsider, the agent and SafeGate over TCP."""
        import socket
        import subprocess
        import time
        for addr in (("127.0.0.2", 0), ("127.0.0.1", 5000)):
            with socket.socket() as probe:
                try:
                    probe.bind(addr)
                except OSError as e:
                    if denied(e):                               # this environment forbids sockets
                        self.skipTest(f"sockets not permitted here ({e})")
                    self.fail(f"cannot bind {addr[0]}:{addr[1]} for the tunnel test ({e}); "
                              f"is something else using port 5000?")
        path = os.path.join(os.path.dirname(__file__), "..", "tunnel", "tunnel_5000.py")
        env = {**os.environ, "PROXY_IP": "127.0.0.2", "AGENT_IPS": "127.0.0.1", "TUNNEL_DEBUG": "1",
               "PYTHONUNBUFFERED": "1"}
        tun = subprocess.Popen([sys.executable, path], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
        try:
            def connect(src):
                for _ in range(50):
                    if tun.poll() is not None:                  # the tunnel exited during start-up
                        out = (tun.stdout.read() or "").strip()
                        if PERMISSION.search(out):              # only a socket-permission problem skips
                            self.skipTest("sockets not permitted for the tunnel here: " + out[-200:])
                        self.fail("tunnel failed to start:\n" + out[-1000:])   # a real regression
                    s = socket.socket()
                    try:
                        s.bind((src, 0)); s.connect(("127.0.0.1", 5000)); return s
                    except OSError as e:
                        s.close()                               # never leave a failed socket open
                        if denied(e):                           # this environment forbids the connection
                            self.skipTest(f"connecting to the tunnel is not permitted here ({e})")
                        time.sleep(0.1)                         # not listening yet: try again
                self.fail("tunnel is running but did not accept a connection on 127.0.0.1:5000")
            outsider = connect("127.0.0.3"); outsider.settimeout(2)
            self.assertEqual(outsider.recv(10), b"")            # refused: closed by the tunnel
            agent, safegate = connect("127.0.0.1"), connect("127.0.0.2")
            time.sleep(0.3)
            msg = (b'POST /a?token=SECRET HTTP/1.1\r\nAuthorization: Bearer SECRET\r\n\r\n'
                   b'{"client_secret":"ABC\\"SECRET"}\n')
            for i in range(0, len(msg), 7):                     # small pieces, split anywhere
                agent.sendall(msg[i:i + 7]); time.sleep(0.01)
            safegate.settimeout(2); got = b""
            while len(got) < len(msg):
                got += safegate.recv(4096)
            self.assertEqual(got, msg)                          # relayed byte for byte
            for s in (agent, safegate, outsider):
                s.close()
            time.sleep(0.3)
        finally:
            if tun.poll() is None:
                tun.terminate()
            out = tun.communicate(timeout=5)[0] or ""
        self.assertIn("refused connection from 127.0.0.3", out)
        self.assertNotIn("SECRET", out)


class Audit12(unittest.TestCase):
    """Non-finite or non-numeric sensor values must never look safe."""
    BAD = (float("nan"), float("inf"), float("-inf"), "x", True, False)

    def test_bad_fire_and_humidity_history_never_allows_power_back(self):
        for bad in self.BAD:
            data = plant()
            data[(3, "temperature")] = [(bad, "good")] * N
            data[(3, "smoke")] = [(bad, "good")] * N
            data[(3, "humidity")] = [(bad, "good")] * N
            self.assertIsNot(hc.fire(FakeController(data), 3), False, bad)
            self.assertIsNone(hc.highest(FakeController(data), 3, "humidity"), bad)
            ok, why = engine.decide("rack3-power_breaker", 0, View(data), DEFAULTS, RISKS)
            self.assertFalse(ok, (bad, why))

    def test_bad_presence_history_is_never_empty(self):
        for bad in self.BAD:
            data = plant()
            data[(3, "proximity")] = [(bad, "good")] * N
            ok, why = hc.empty(FakeController(data), 3)
            self.assertFalse(ok, (bad, why))
            self.assertFalse(engine.decide("rack3-gas_pump", 1, View(plant(r3=calm(3, temperature=250.0))
                                           | {(3, "proximity"): [(bad, "good")] * N}), DEFAULTS, RISKS)[0], bad)

    def test_verifier_snapshot_treats_bad_values_as_unknown(self):
        import rule_ai
        lim = rule_ai.limits_of(EXAMPLE_PLANT)
        for bad in self.BAD:
            snap = {3: {"proximity": (bad, "good"), "temperature": (bad, "good"), "smoke": (bad, "good"),
                        "humidity": (bad, "good")}}
            v = rule_ai.SnapshotView(snap, lim, 10)
            self.assertFalse(v.empty(3)[0], bad)
            self.assertIsNone(v.fire(3), bad)
            self.assertIsNone(v.highest(3, "humidity"), bad)

    def test_bad_plant_thresholds_fall_back(self):
        import rule_ai
        cap = {"scoring": {"presence_floor": float("nan")},
               "sensor_types": {"temperature": {"alert_threshold": float("inf")}, "smoke": {"alert_threshold": "x"}}}
        self.assertEqual(rule_ai.limits_of(cap), {"presence": 0.05, "fire_temp": 60.0, "fire_smoke": 20.0})

    def test_boolean_demo_never_allows_gas_with_bad_presence(self):
        import boolean_proxies as b
        ps = b.generate(b.EXAMPLE_PLANT)
        circ = b.load_circuit([p.name for p in ps])
        for bad in self.BAD:
            ctx = b._snapshot("rack3-gas_pump", 1, fire={3}, person={3})
            ctx["readings"][3]["proximity"] = (bad, "good")
            ctx["history"][3]["proximity"] = [bad] * b.HISTORY_N
            block, _bits, _v = b.run(ps, circ, ctx)
            self.assertTrue(block, bad)


class Audit13(unittest.TestCase):
    """Boolean demo: MISSING presence data in a real rack must never look safe."""

    def run_gas(self, edit):
        import boolean_proxies as b
        ps = b.generate(b.EXAMPLE_PLANT)
        ctx = b._snapshot("rack3-gas_pump", 1, fire={3}, person={3})
        edit(ctx)
        return b.run(ps, b.load_circuit([p.name for p in ps]), ctx)[0]

    def test_missing_reading_and_history(self):
        def edit(c):
            del c["readings"][3]["proximity"]; del c["history"][3]["proximity"]
        self.assertTrue(self.run_gas(edit))

    def test_missing_reading_only(self):
        self.assertTrue(self.run_gas(lambda c: c["readings"][3].pop("proximity")))

    def test_missing_or_short_history_only(self):
        self.assertTrue(self.run_gas(lambda c: c["history"][3].pop("proximity")))
        self.assertTrue(self.run_gas(lambda c: c["history"][3].__setitem__("proximity", [0.0])))

    def test_whole_rack_missing_from_readings(self):
        self.assertTrue(self.run_gas(lambda c: c["readings"].pop(3)))

    def test_edge_racks_still_work(self):
        import boolean_proxies as b
        ps = b.generate(b.EXAMPLE_PLANT)
        circ = b.load_circuit([p.name for p in ps])
        self.assertFalse(b.run(ps, circ, b._snapshot("rack10-gas_pump", 1, fire={10}))[0])
        self.assertFalse(b.run(ps, circ, b._snapshot("rack1-alarm", 1))[0])


class Audit14(unittest.TestCase):
    """Boolean demo: a missing reading of ANY sensor, in the target rack or a neighbour, blocks risky actions."""

    def setUp(self):
        import boolean_proxies as b
        self.b = b
        self.ps = b.generate(b.EXAMPLE_PLANT)
        self.circ = b.load_circuit([p.name for p in self.ps])

    def decide(self, action, value, rack_missing, sensor, **kw):
        ctx = self.b._snapshot(action, value, **kw)
        ctx["readings"][rack_missing].pop(sensor, None)
        return self.b.run(self.ps, self.circ, ctx)[0]

    def test_reported_cases(self):
        self.assertTrue(self.decide("rack1-power_breaker", 0, 1, "humidity"))
        self.assertTrue(self.decide("rack1-hvac", 1, 2, "smoke", smoke={2}))

    def test_every_sensor_and_scope_blocks_risky_actions(self):
        risky = [("rack5-gas_pump", 1, dict(fire={5})),        # allowed when all readings are there
                 ("rack5-power_breaker", 0, {}),
                 ("rack5-sprinkler", 1, dict(fire={5}, power=0.0))]
        for action, value, kw in risky:
            self.assertFalse(self.b.run(self.ps, self.circ, self.b._snapshot(action, value, **kw))[0], action)
            for rack in (4, 5, 6):                             # left, self, right
                for sensor in self.b.EXAMPLE_PLANT["sensor_types"]:
                    with self.subTest(action=action, rack=rack, sensor=sensor):
                        self.assertTrue(self.decide(action, value, rack, sensor, **kw))

    def test_protective_actions_still_pass_with_missing_readings(self):
        for sensor in self.b.EXAMPLE_PLANT["sensor_types"]:
            self.assertFalse(self.decide("rack5-alarm", 1, 5, sensor, fire={5}), sensor)
            self.assertFalse(self.decide("rack5-door_lock", 0, 5, sensor, fire={5}), sensor)


class Audit15(unittest.TestCase):
    """Boolean demo: an explicit (None, "none") or (value, "none") in a REAL rack is unreliable."""

    def test_explicit_none_sentinel_blocks(self):
        import boolean_proxies as b
        ps = b.generate(b.EXAMPLE_PLANT)
        circ = b.load_circuit([p.name for p in ps])
        for sentinel in ((None, "none"), (0.0, "none"), (None, None), (0.0, None)):
            ctx = b._snapshot("rack5-gas_pump", 1, fire={5})
            ctx["readings"][5]["proximity"] = sentinel
            self.assertTrue(b.run(ps, circ, ctx)[0], ("gas", sentinel))
            ctx = b._snapshot("rack5-power_breaker", 0)
            ctx["readings"][5]["humidity"] = sentinel
            self.assertTrue(b.run(ps, circ, ctx)[0], ("power", sentinel))
        self.assertFalse(b.run(ps, circ, b._snapshot("rack10-gas_pump", 1, fire={10}))[0])   # edge still fine


if __name__ == "__main__":
    unittest.main()
