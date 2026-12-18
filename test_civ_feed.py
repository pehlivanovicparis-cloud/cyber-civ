# Copyright (c) 2026 Paris Pehlivanovic. All rights reserved.
# PROPRIETARY — see LICENSE for terms.
"""Civ feed reader tests (Phase A+B). Synthetic key/feed in a temp dir only.

Run: python3 -m pytest test_civ_feed.py  (or python3 test_civ_feed.py)
"""
import hashlib
import hmac
import json
import os
import random
import tempfile
import unittest
from pathlib import Path

import cyber_civ as core

KEY = "synthetic-test-key-not-a-secret"


def make_record(seq, prev, kind="event", world="banking", risk=0.7,
                headline="detection lockout-burst x3 (broker)", key=KEY):
    rec = {"v": 1, "ts": "2026-12-17T20:42:00-05:00", "seq": seq,
           "prev_sha256": prev, "source_tool": "detection-rule-pack",
           "kind": kind, "world": world, "risk": risk, "severity": "high",
           "headline": headline, "evidence_ref": "test"}
    rec["sha256"] = hashlib.sha256(
        json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    rec["signature"] = hmac.new(key.encode(), rec["sha256"].encode(),
                                hashlib.sha256).hexdigest()
    return rec


class CivFeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.feed = d / "civ_feed.jsonl"
        self.state = d / "civ_feed_state.json"
        self.outbox = d / "sim_outbox.jsonl"
        os.environ["CYBER_CIV_FEED_FILE"] = str(self.feed)
        os.environ["CYBER_CIV_FEED_STATE_FILE"] = str(self.state)
        os.environ["CYBER_CIV_OUTBOX_FILE"] = str(self.outbox)
        os.environ["CYBER_CIV_FEED_KEY"] = KEY
        core._civ_feed_events_used = 0

    def tearDown(self):
        for k in ("CYBER_CIV_FEED_FILE", "CYBER_CIV_FEED_STATE_FILE",
                  "CYBER_CIV_OUTBOX_FILE", "CYBER_CIV_FEED_KEY"):
            os.environ.pop(k, None)
        core._civ_feed_events_used = 0
        self.tmp.cleanup()

    def write_feed(self, records):
        self.feed.write_text("".join(json.dumps(r) + "\n" for r in records))

    def test_no_key_fails_closed(self):
        self.write_feed([make_record(1, "")])
        del os.environ["CYBER_CIV_FEED_KEY"]
        self.assertIsNone(core._pop_civ_feed_event())

    def test_verified_event_pops_and_labels_source(self):
        r1 = make_record(1, "", kind="intel", world="network", risk=0.45)
        r2 = make_record(2, r1["sha256"])
        self.write_feed([r1, r2])
        ev = core._pop_civ_feed_event()
        self.assertIsNotNone(ev)
        self.assertEqual(ev.world, "banking")
        self.assertEqual(ev.source, "civ-feed:detection-rule-pack")
        st = json.loads(self.state.read_text())
        self.assertEqual((st["seq"], st["held"], st["dropped"]), (2, 1, 0))

    def test_tamper_poisons_remainder(self):
        r1 = make_record(1, "")
        r1["risk"] = 0.99  # tamper after signing
        r2 = make_record(2, r1["sha256"])
        self.write_feed([r1, r2])
        self.assertIsNone(core._pop_civ_feed_event())
        self.assertEqual(self.feed.read_text(), "")
        self.assertEqual(json.loads(self.state.read_text())["dropped"], 2)

    def test_wrong_key_refused(self):
        self.write_feed([make_record(1, "", key="other-key")])
        self.assertIsNone(core._pop_civ_feed_event())

    def test_secret_headline_refused(self):
        self.write_feed([make_record(1, "", headline="leak password=hunter2")])
        self.assertIsNone(core._pop_civ_feed_event())

    def test_empty_feed_degrades_to_random(self):
        self.feed.write_text("")
        ev = core.generate_event(random.Random(7))
        self.assertIn(ev.world, core.WORLDS)
        self.assertFalse(ev.source.startswith("civ-feed:"))

    def test_fed_run_invariants_and_outbox(self):
        records, prev = [], ""
        for i in range(1, 5):
            r = make_record(i, prev)
            records.append(r)
            prev = r["sha256"]
        self.write_feed(records)
        random.seed(42)
        state = core.default_state()
        for i, n in enumerate(core.SWARMS):
            state["swarms"][n]["civ_seed"] = 4200 + i
        rng = random.Random(42)
        d = Path(self.tmp.name)
        # Never consume the real world-events feed during tests.
        orig = core._pop_feed_event
        core._pop_feed_event = lambda: None
        try:
            for _ in range(16):
                state["generation"] += 1
                core.run_generation(state, rng, 0, d / "store.json", d / "history.jsonl")
        finally:
            core._pop_feed_event = orig
        for loss in state["loss_ledger"]:
            self.assertLessEqual(loss["recovered"], loss["frozen"] + 1e-9)
            self.assertLessEqual(loss["frozen"], loss["amount"] + 1e-9)
        self.assertGreaterEqual(state["recovery_pool"], 0)
        self.assertLessEqual(state["recovery_pool"], core.POOL_CAP + 1e-9)
        outbox = [json.loads(l) for l in self.outbox.read_text().splitlines()]
        self.assertEqual(len(outbox), 16)
        self.assertEqual(sum(1 for o in outbox if o["fed"]), 4)
        self.assertEqual(len(core.SWARMS), 5)
        self.assertIn("Aegis", core.SWARMS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
