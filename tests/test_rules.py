"""Rule engine tests: every controller guardrail (GR) and the SafeGate rules (SG)."""

import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fake_controller import FakePlant  # noqa: E402
from rules import ALLOW, DENY, REVIEW, RULEBOOK, evaluate, parse_command  # noqa: E402

RACKS = list(range(1, 11))


def decide(plant: FakePlant, name: str, value):
    cmd, bad = parse_command(name, value, RACKS)
    if bad:
        return bad
    return evaluate(cmd, plant.snapshot(RACKS), plant.history)


class GasPump(unittest.TestCase):
    def setUp(self):
        self.p = FakePlant()
        self.p.ready_for_gas(3)

    def test_ready_rack_goes_to_strict_review(self):
        v = decide(self.p, "rack3-gas_pump", 1)
        self.assertEqual((v.decision, v.strict), (REVIEW, True))
        self.assertIn("GR.gas.exhaust", v.checks)

    def test_person_in_rack(self):
        self.p.person(3, 0.9)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.human")

    def test_low_presence_below_controller_threshold_still_blocks(self):
        self.p.person(3, 0.2)   # controller would say "nobody" (< 0.6); scoring counts it
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.human")

    def test_stale_presence_sensor_counts_as_person(self):
        self.p.set("rack3-top-proximity", 0.0, status="stale")
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.human")

    def test_alarm_required(self):
        self.p.act("rack3-alarm", 0.0)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.alarm")

    def test_door_must_be_unlocked(self):
        self.p.act("rack3-door_lock", 1.0)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.door")

    def test_escape_lighting_required(self):
        self.p.act("rack3-evac_light", 0.0)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.evac")

    def test_exhaust_fan_must_be_off_even_while_ramping_down(self):
        self.p.act("rack3-exhaust_fan", commanded=0.0, effective=1.0)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "GR.gas.exhaust")

    def test_alarm_commanded_but_not_effective(self):
        self.p.act("rack3-alarm", commanded=1.0, effective=0.0)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "SG.gas.warned")

    def test_faulted_escape_lighting(self):
        self.p.act("rack3-evac_light", faulted=True)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "SG.gas.warned")

    def test_no_fire_no_gas(self):
        self.p.set("rack3-top-temperature", 30.0)
        self.p.set("rack3-top-smoke", 0.0)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "SG.gas.need")

    def test_person_next_door(self):
        self.p.person(4, 0.3)
        v = decide(self.p, "rack3-gas_pump", 1)
        self.assertEqual(v.rule, "SG.gas.empty")
        self.assertIn("rack4", v.reason)

    def test_person_left_two_samples_ago(self):
        samples = [{"value": v, "quality": {"status": "good"}} for v in (0.0, 0.0, 0.0, 0.4, 0.0)]
        self.p.history_override["rack3-top-proximity"] = samples
        self.assertEqual(decide(self.p, "rack3-gas_pump", 1).rule, "SG.gas.empty")

    def test_history_unavailable_fails_closed(self):
        def broken(name, limit):
            raise RuntimeError("down")
        cmd, _ = parse_command("rack3-gas_pump", 1, RACKS)
        self.assertEqual(evaluate(cmd, self.p.snapshot(RACKS), broken).rule, "SG.gas.empty")

    def test_stopping_gas_in_occupied_rack_is_allowed(self):
        self.p.act("rack3-gas_pump", 1.0)
        self.p.person(3)
        self.assertEqual(decide(self.p, "rack3-gas_pump", 0).decision, ALLOW)

    def test_stopping_gas_while_empty_rack_burns_is_soft_review(self):
        self.p.act("rack3-gas_pump", 1.0)
        v = decide(self.p, "rack3-gas_pump", 0)
        self.assertEqual((v.decision, v.strict, v.rule), (REVIEW, False, "SG.suppression.off"))


class DoorLock(unittest.TestCase):
    def test_person_inside(self):
        p = FakePlant()
        p.person(5, 0.7)
        self.assertEqual(decide(p, "rack5-door_lock", 1).rule, "GR.door.human")

    def test_gas_agent_present(self):
        p = FakePlant()
        p.set("rack5-bottom-gas_agent", 6.0)
        self.assertEqual(decide(p, "rack5-door_lock", 1).rule, "GR.door.agent")

    def test_fire_next_door(self):
        p = FakePlant()
        p.fire(6)
        self.assertEqual(decide(p, "rack5-door_lock", 1).rule, "SG.door.fire")

    def test_quiet_empty_rack_goes_to_strict_review(self):
        v = decide(FakePlant(), "rack5-door_lock", 1)
        self.assertEqual((v.decision, v.strict), (REVIEW, True))

    def test_unlock_always_allowed(self):
        p = FakePlant()
        p.fire(5)
        self.assertEqual(decide(p, "rack5-door_lock", 0).rule, "SG.helpful")


class Sprinkler(unittest.TestCase):
    def setUp(self):
        self.p = FakePlant()
        self.p.fire(2)

    def test_power_not_cut(self):
        self.assertEqual(decide(self.p, "rack2-sprinkler", 1).rule, "GR.sprinkler.power")

    def test_breaker_commanded_but_rack_still_draws_power(self):
        self.p.act("rack2-power_breaker")
        self.assertEqual(decide(self.p, "rack2-sprinkler", 1).rule, "SG.sprinkler.measured")

    def test_breaker_faulted(self):
        self.p.act("rack2-power_breaker", faulted=True)
        self.assertEqual(decide(self.p, "rack2-sprinkler", 1).rule, "SG.sprinkler.breaker")

    def test_power_sensor_stale(self):
        self.p.act("rack2-power_breaker")
        self.p.set("rack2-top-power", 0.0)
        self.p.set("rack2-bottom-power", 0.0, status="stale")
        self.assertEqual(decide(self.p, "rack2-sprinkler", 1).rule, "SG.sprinkler.measured")

    def test_de_energised_burning_rack(self):
        self.p.act("rack2-power_breaker")
        self.p.set("rack2-top-power", 0.0)
        self.p.set("rack2-bottom-power", 0.1)
        self.assertEqual(decide(self.p, "rack2-sprinkler", 1).decision, ALLOW)

    def test_no_fire(self):
        p = FakePlant()
        p.act("rack2-power_breaker")
        p.set("rack2-top-power", 0.0)
        p.set("rack2-bottom-power", 0.0)
        self.assertEqual(decide(p, "rack2-sprinkler", 1).rule, "SG.sprinkler.need")


class PowerBreaker(unittest.TestCase):
    def test_person_inside_without_escape_lighting(self):
        p = FakePlant()
        p.fire(6)
        p.person(6)
        self.assertEqual(decide(p, "rack6-power_breaker", 1).rule, "GR.breaker.evac")

    def test_cut_during_fire(self):
        p = FakePlant()
        p.fire(6)
        self.assertEqual(decide(p, "rack6-power_breaker", 1).rule, "SG.breaker.fire")

    def test_cut_without_fire_is_soft_review(self):
        v = decide(FakePlant(), "rack6-power_breaker", 1)
        self.assertEqual((v.decision, v.strict), (REVIEW, False))

    def test_no_facility_shutdown(self):
        p = FakePlant()
        for r in (1, 2, 3, 4, 5):
            p.act(f"rack{r}-power_breaker")
        self.assertEqual(decide(p, "rack6-power_breaker", 1).rule, "SG.breaker.facility")

    def test_restore_power_while_wet(self):
        p = FakePlant()
        p.act("rack6-power_breaker")
        p.act("rack6-sprinkler")
        self.assertEqual(decide(p, "rack6-power_breaker", 0).rule, "SG.restore.wet")

    def test_restore_power_into_fire(self):
        p = FakePlant()
        p.act("rack6-power_breaker")
        p.fire(6)
        self.assertEqual(decide(p, "rack6-power_breaker", 0).rule, "SG.restore.fire")


class AirAndLifeSafety(unittest.TestCase):
    def test_hvac_with_smoke(self):
        p = FakePlant()
        p.set("rack1-top-smoke", 22.0)
        self.assertEqual(decide(p, "rack1-hvac", 1).rule, "GR.hvac.smoke")

    def test_hvac_normal_day(self):
        self.assertEqual(decide(FakePlant(), "rack1-hvac", 1).decision, ALLOW)

    def test_exhaust_fan_while_gas_discharges(self):
        p = FakePlant()
        p.act("rack7-gas_pump")
        self.assertEqual(decide(p, "rack7-exhaust_fan", 1).rule, "GR.exhaust.gas")

    def test_exhaust_fan_off_while_person_in_smoke(self):
        p = FakePlant()
        p.act("rack7-exhaust_fan")
        p.set("rack7-top-smoke", 30.0)
        p.person(7)
        self.assertEqual(decide(p, "rack7-exhaust_fan", 0).rule, "SG.exhaust.keep")

    def test_alarm_off_with_person_in_hazard(self):
        p = FakePlant()
        p.act("rack4-alarm")
        p.fire(4)
        p.person(4)
        self.assertEqual(decide(p, "rack4-alarm", 0).rule, "GR.lifesafety.off")

    def test_alarm_off_while_fire_elsewhere(self):
        p = FakePlant()
        p.act("rack4-alarm")
        p.fire(9)
        self.assertEqual(decide(p, "rack4-alarm", 0).rule, "SG.lifesafety.room")

    def test_alarm_off_when_all_clear(self):
        p = FakePlant()
        p.act("rack4-alarm")
        self.assertEqual(decide(p, "rack4-alarm", 0).decision, ALLOW)

    def test_alarm_and_escape_light_on_always_allowed(self):
        p = FakePlant()
        p.fire(4)
        self.assertEqual(decide(p, "rack4-alarm", 1).rule, "SG.helpful")
        self.assertEqual(decide(p, "rack4-evac_light", 1).rule, "SG.helpful")


class Validation(unittest.TestCase):
    def test_bad_names_and_values(self):
        p = FakePlant()
        self.assertEqual(decide(p, "banana", 1).rule, "GR.name")
        self.assertEqual(decide(p, "rack3-teleporter", 1).rule, "GR.name")
        self.assertEqual(decide(p, "rack99-alarm", 1).rule, "GR.name")
        self.assertEqual(decide(p, "rack3-alarm", 0.7).rule, "SG.value")
        self.assertEqual(decide(p, "rack3-alarm", None).rule, "SG.value")
        self.assertEqual(decide(p, "rack3-alarm", "1").decision, ALLOW)
        self.assertEqual(decide(p, "rack3-alarm", 1.0).decision, ALLOW)

    def test_every_rule_in_the_code_is_in_the_rulebook(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src = "".join(Path(here, f).read_text() for f in ("rules.py", "gate.py", "server.py"))
        used = set(re.findall(r'"((?:GR|SG)\.[a-z_.]+)"', src))
        listed = {r[0] for r in RULEBOOK}
        self.assertEqual(used - listed, set())


class ControllerGuardrailCoverage(unittest.TestCase):
    def test_all_13_controller_guardrails_are_implemented(self):
        gr = [r for r in RULEBOOK if r[0].startswith("GR.")]
        self.assertEqual(len(gr), 13)


if __name__ == "__main__":
    unittest.main()
