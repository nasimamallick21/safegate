"""
Regression tests for the safety logic. Standard library only:

    python -m unittest discover tests
"""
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


if __name__ == "__main__":
    unittest.main()
