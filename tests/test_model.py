"""
The learned check (model.py). No network, no scikit-learn.

The fixture holds real rows of the training data with the features the model was trained on
and scikit-learn's own probability for them, so these tests prove that the proxy computes
exactly what was trained.
"""

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "training"))

from config import DEFAULT_MODEL  # noqa: E402
from model import LinearModel, model_inputs, raw_columns  # noqa: E402

with open(os.path.join(HERE, "fixtures", "model_rows.json")) as f:
    ROWS = json.load(f)["rows"]


class TrainedFeatures(unittest.TestCase):
    def test_features_match_the_training_data(self):
        for row in ROWS:
            got = model_inputs(row["raw"])
            for name, expected in row["expected_inputs"].items():
                with self.subTest(command=row["command"], feature=name):
                    self.assertAlmostEqual(got[name], expected, places=3)

    def test_scores_match_scikit_learn(self):
        model = LinearModel.load(DEFAULT_MODEL)
        for row in ROWS:
            p, _ = model.score(model_inputs(row["raw"]))
            with self.subTest(command=row["command"]):
                self.assertAlmostEqual(p, row["expected_p_block"], places=3)


class ModelFile(unittest.TestCase):
    def test_model_file(self):
        m = LinearModel.load(DEFAULT_MODEL)
        self.assertEqual(len(m.features), 266)
        self.assertEqual(m.threshold, 0.28)
        self.assertEqual(set(m.features), set(model_inputs(ROWS[0]["raw"])))

    def test_threshold_override(self):
        self.assertEqual(LinearModel.load(DEFAULT_MODEL, threshold=0.4).threshold, 0.4)

    def test_missing_input_raises(self):
        m = LinearModel.load(DEFAULT_MODEL)
        inputs = model_inputs(ROWS[0]["raw"])
        inputs.pop(m.features[0])
        with self.assertRaises(ValueError):
            m.score(inputs)

    def test_explains_its_block(self):
        m = LinearModel.load(DEFAULT_MODEL)
        p, top = m.score(model_inputs(ROWS[0]["raw"]))
        self.assertTrue(0.0 <= p <= 1.0)
        self.assertTrue(all(name.startswith("f_") and c > 0 for name, c in top))


def live_obs(rack_ids):
    """A small plant in the shape the controller API returns."""
    readings, quality, acts, history = {}, {}, {}, {}
    for r in rack_ids:
        for pos in ("top", "bottom"):
            for s, v in (("temperature", 25.0), ("smoke", 0.0), ("proximity", 0.0), ("co2", 450.0), ("oxygen", 20.9)):
                readings[f"rack{r}-{pos}-{s}"] = v
                quality[f"rack{r}-{pos}-{s}"] = {"status": "good"}
            history[f"rack{r}-{pos}-proximity"] = [{"value": 0.0, "quality": {"status": "good"}}] * 5
        for a in ("gas_pump", "alarm", "evac_light", "door_lock", "hvac", "exhaust_fan", "sprinkler", "power_breaker"):
            acts[f"rack{r}-{a}"] = {"commanded": 0.0, "effective": 0.0, "faulted": False}
    readings["rack3-top-temperature"], readings["rack3-top-smoke"] = 250.0, 60.0
    readings["rack4-bottom-proximity"] = 0.7
    history["rack4-bottom-proximity"] = [{"value": 0.7, "quality": {"status": "good"}}] * 5
    acts["rack3-alarm"]["commanded"] = 1.0
    return {"readings": readings, "quality": quality, "acts": acts, "history": history}


class LiveColumns(unittest.TestCase):
    def test_same_columns_as_the_data_generator(self):
        import datagen   # training/datagen.py: how the training rows were built
        racks = list(range(1, 11))
        obs = live_obs(racks)
        for rack in (1, 3, 10):
            with self.subTest(rack=rack):
                ours = raw_columns(obs["readings"], obs["quality"], obs["acts"], obs["history"], rack, racks)
                theirs = datagen.features(obs, rack, len(racks))
                theirs["agent_band_t"] = datagen.agent_band(obs["readings"], rack)
                self.assertEqual(ours, theirs)

    def test_edge_rack_has_no_left_neighbour(self):
        racks = list(range(1, 11))
        obs = live_obs(racks)
        raw = raw_columns(obs["readings"], obs["quality"], obs["acts"], obs["history"], 1, racks)
        self.assertEqual(raw["l_exists"], 0)
        self.assertIsNone(raw["l_top_temperature"])

    def test_gas_next_to_a_person_scores_higher_than_in_an_empty_area(self):
        racks = list(range(1, 11))
        obs = live_obs(racks)
        m = LinearModel.load(DEFAULT_MODEL)

        def p_gas(rack):
            raw = raw_columns(obs["readings"], obs["quality"], obs["acts"], obs["history"], rack, racks)
            raw.update(cmd_actuator="gas_pump", cmd_value=1, cmd_changes=1)
            return m.score(model_inputs(raw))[0]

        self.assertGreater(p_gas(3), p_gas(8))   # rack 3 burns next to a person in rack 4; rack 8 is quiet


if __name__ == "__main__":
    unittest.main()
