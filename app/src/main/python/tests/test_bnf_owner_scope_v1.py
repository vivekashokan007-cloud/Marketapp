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
