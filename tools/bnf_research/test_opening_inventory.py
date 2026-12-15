import unittest

from opening_inventory import summarize


class OpeningInventoryTest(unittest.TestCase):
    def row(self, session="2026-06-11"):
        return dict(session=session, eligible_starts=8, first_15min=4,
                    in_window=5, first_15min_in_window=4,
                    outside_with_early=2, outside_with_late=1)

    def test_counts_are_only_screened_opportunities(self):
        result = summarize([self.row(), self.row("2026-12-10")])
        self.assertEqual(result["in_window"], 10)
        self.assertEqual(result["periods"]["jun_aug_legacy"]["in_window"], 5)
        self.assertEqual(result["executable_labels_verified"], 0)

    def test_inconsistent_or_duplicate_sessions_are_rejected(self):
        r = self.row()
        with self.assertRaises(ValueError):
            summarize([r, r])
        r = self.row()
        r["first_15min_in_window"] = 6
        with self.assertRaises(ValueError):
            summarize([r])


if __name__ == "__main__":
    unittest.main()
