"""Owner isolation on account change: the plan store, the unsent outbox and the restore state follow their owner and are never shown to,
delivered for, or merged into another account."""
import json
import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_owner_scope_v1 as scope  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"


class OwnerScope(Base):
    def test_existing_single_owner_cache_is_adopted_by_the_first_signed_in_owner_and_said_so(self):
        self.cycle(T0, s=settings())
        r = scope.bind(self.root, A, T0)
        self.assertEqual((r["status"], r["adopted_existing_cache"]), ("BOUND", True))
        self.assertEqual(scope.bind(self.root, A, T0 + 1), {"status": "OK", "owner_id": A})
        self.assertEqual(len(self.overview()), 1)

    def test_account_switch_moves_stores_so_the_other_owner_sees_none_of_them_and_nothing_is_delivered_for_them(self):
        scope.bind(self.root, A, T0)
        self.cycle(T0, s=settings())
        did = self.overview()[0]["plan_id"]
        unsent = len(outbox.pending(self.root)["rows"])
        self.assertGreater(unsent, 0)
        r = scope.bind(self.root, B, T0 + 1000)
        self.assertEqual((r["status"], r["previous_owner_id"]), ("SWITCHED", A))
        self.assertEqual(self.overview(), [])                                          # B's brain has no A position
        self.assertEqual(outbox.pending(self.root)["rows"], [])                        # A's unsent events cannot upload as B
        self.assertTrue(restore.status(self.root, T0 + 1000)["gating"])                # B's empty cache must read B's remote events first
        self.assertEqual(restore.gate(self.root, {}).split(":")[0], "REMOTE_RESTORE_NOT_COMPLETED")
        self.assertTrue(os.path.isdir(os.path.join(self.root, "bnf_owners", A, "bnf_decision_v1")))
        # A returns: the same plan, the same unsent events, nothing lost or duplicated
        r2 = scope.bind(self.root, A, T0 + 2000)
        self.assertEqual(r2["status"], "SWITCHED")
        self.assertEqual([p["plan_id"] for p in self.overview()], [did])
        self.assertEqual(len(outbox.pending(self.root)["rows"]), unsent)

    def test_owner_b_activity_never_lands_in_owner_a_stores(self):
        scope.bind(self.root, A, T0)
        self.cycle(T0, s=settings())
        scope.bind(self.root, B, T0 + 1)
        restore.apply_rows(self.root, [], T0 + 2)                                       # B's (empty) readback completes
        self.cycle(T0 + 3000, s=settings())                                             # B admits its own position
        scope.bind(self.root, A, T0 + 4000)
        self.assertEqual(len(self.overview()), 1)                                       # A still has exactly A's one position
        kinds_a = sorted(r["kind"] for r in outbox.pending(self.root)["rows"])
        self.assertEqual(kinds_a, ["admission", "decision"])

    def test_invalid_owner_id_is_refused_and_changes_nothing(self):
        self.cycle(T0, s=settings())
        self.assertEqual(scope.bind(self.root, "not-a-uuid", T0)["status"], "REFUSED")
        self.assertIsNone(scope.current_owner(self.root))
        self.assertEqual(len(self.overview()), 1)


if __name__ == "__main__":
    unittest.main()


class OwnerSwitchJournal(unittest.TestCase):
    def test_interrupted_switch_resumes_after_every_rename_in_both_directions(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        for failure_at in range(1, 7):
            with self.subTest(failure_at=failure_at), tempfile.TemporaryDirectory() as root:
                r = Path(root)
                scope.bind(root, A, T0)
                for name in ("bnf_paper_card_v1.json", "bnf_admit_requests_v1.json", "bnf_close_requests_v1.json"):
                    (r / name).write_text("A:" + name)
                self.assertEqual(scope.bind(root, B, T0 + 1)["status"], "SWITCHED")
                for name in ("bnf_paper_card_v1.json", "bnf_admit_requests_v1.json", "bnf_close_requests_v1.json"):
                    (r / name).write_text("B:" + name)
                rename = os.rename
                moved = 0
                def interrupted(a, b):
                    nonlocal moved
                    rename(a, b)
                    moved += 1
                    if moved == failure_at:
                        raise OSError("simulated power loss")
                with patch.object(scope.os, "rename", interrupted):
                    self.assertEqual(scope.bind(root, A, T0 + 2)["status"], "REFUSED")
                self.assertIsNone(scope.current_owner(root))
                self.assertEqual(scope.bind(root, A, T0 + 3)["status"], "SWITCHED")
                for name in ("bnf_paper_card_v1.json", "bnf_admit_requests_v1.json", "bnf_close_requests_v1.json"):
                    self.assertEqual((r / name).read_text(), "A:" + name)
                    self.assertEqual((r / scope.ARCHIVE / B / name).read_text(), "B:" + name)
                self.assertFalse((r / scope.JOURNAL).exists())
                self.assertEqual(scope.bind(root, B, T0 + 4)["status"], "SWITCHED")
                self.assertEqual((r / "bnf_paper_card_v1.json").read_text(), "B:bnf_paper_card_v1.json")

    def test_conflicting_archive_refuses_before_moving_any_active_data(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            r = Path(root)
            scope.bind(root, A, T0)
            (r / "bnf_paper_card_v1.json").write_text("active")
            arch = r / scope.ARCHIVE / A
            arch.mkdir(parents=True)
            (arch / "bnf_paper_card_v1.json").write_text("archive")
            self.assertEqual(scope.bind(root, B, T0 + 1)["status"], "REFUSED")
            self.assertEqual((r / "bnf_paper_card_v1.json").read_text(), "active")
            self.assertEqual((arch / "bnf_paper_card_v1.json").read_text(), "archive")

    def test_malformed_journal_never_adopts_or_rebinds(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            scope.bind(root, A, T0)
            Path(root, scope.JOURNAL).write_text("{}")
            self.assertEqual(scope.bind(root, B, T0 + 1)["status"], "REFUSED")
            self.assertIsNone(scope.current_owner(root))
