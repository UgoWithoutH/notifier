import unittest

from scripts.bilans_methodo import fingerprint, methodo_changes, snapshot


def methodo(scale, count=25):
    return {
        "criteria": [{"grid_label": "Société de prêt", "name": "Trésorerie", "weight": 10.0,
                      "measures": "Cash ?", "formula": "Trésorerie ÷ dettes", "explanation": "Pourquoi.",
                      "scale": scale}],
        "rules": [("Qui est noté ?", f"Marketplace | {count} plateformes")],
    }


def reference(data):
    return {key: [fingerprint(line) for line in lines] for key, lines in snapshot(data).items()}


class MethodoChangesTests(unittest.TestCase):
    def test_platform_counts_are_ignored(self):
        scale = [("10 % ou plus", "5/5")]
        self.assertEqual(methodo_changes(methodo(scale, 26), reference(methodo(scale))), [])

    def test_scale_change_is_reported_with_the_new_step(self):
        changes = methodo_changes(methodo([("10 % ou plus", "5/5")]),
                                  reference(methodo([("20 % ou plus", "5/5")])))
        self.assertEqual(len(changes), 1)
        self.assertIn("« Société de prêt / Trésorerie »", changes[0])
        self.assertIn("1 ligne(s) retirée(s)", changes[0])
        self.assertIn("Nouveau sur le site : 10 % ou plus → 5/5.", changes[0])


if __name__ == "__main__":
    unittest.main()
