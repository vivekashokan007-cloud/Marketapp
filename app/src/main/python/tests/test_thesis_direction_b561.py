import unittest
import bnf_paper_entry_v1 as entry

class ThesisDirectionTest(unittest.TestCase):
    def test_forecast_direction_uses_signed_forward_move(self):
        for move, text in [(-1.25, 'fall about 1.2'), (3.5, 'rise about 3.5'),
                           (0, 'remain unchanged'), (None, 'unavailable')]:
            with self.subTest(move=move):
                contract = {'thesis': {'direction_sign': 1, 'expected_forward_move_pts': move},
                            'initial_outlook_ms': 1796977232031,
                            'deadline_ist': '2026-12-29T15:15:00'}
                self.assertIn(text, entry.thesis_text(contract, {'horizon': '120m'}))

if __name__ == '__main__':
    unittest.main()
