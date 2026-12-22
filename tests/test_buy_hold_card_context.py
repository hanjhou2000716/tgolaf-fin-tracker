from datetime import date, datetime, timedelta, timezone
import csv
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from buy_hold_card_context import REFERENCE_PATH, build_buy_hold_card_context
from buy_hold_policy import build_episode_policy
from public_site import write_public_site

TZ = timezone(timedelta(hours=8))


def load_archive():
    with REFERENCE_PATH.open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def context_for(rows, *, expected=None, reference_path=REFERENCE_PATH, provider_status="READY", clock=None):
    as_of = clock or datetime.fromisoformat(rows[-1]["date"] + "T15:00:00+08:00")
    light = build_episode_policy(rows, as_of=as_of)["light"]
    return build_buy_hold_card_context(
        rows, light, as_of=as_of, reference_path=reference_path,
        market_data={"status": provider_status, "expectedLatestSessionDate": expected},
    )


class BuyHoldCardContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.history = load_archive()

    def test_archive_and_five_year_snapshot(self):
        data = self.history[-252:]
        result = context_for(data)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["referenceStatus"], "ready")
        self.assertEqual(result["referenceEndExclusive"], data[-1]["date"][:7] + "-01")
        self.assertGreater(result["referenceSampleCount"], 1100)
        self.assertGreaterEqual(result["percentile"], 0)
        self.assertLessEqual(result["percentile"], 100)
        self.assertAlmostEqual(
            result["fiveSession"]["drawdownChangePp"],
            result["fiveSession"]["priceContributionPp"] + result["fiveSession"]["referenceContributionPp"],
            places=1,
        )

    def test_future_and_current_month_do_not_train_percentile(self):
        data = self.history[-260:]
        today = data[-1]["date"]
        one_more = self.history[-260:-3]
        r = context_for(data)
        earlier = context_for(one_more)
        self.assertEqual(r["referenceStart"], earlier["referenceStart"])
        self.assertEqual(r["referenceSampleCount"], earlier["referenceSampleCount"])
        tomorrow = (date.fromisoformat(today) + timedelta(days=1)).isoformat()
        before_tomorrow_close = datetime.fromisoformat(tomorrow + "T11:00:00+08:00")
        polluted = context_for(data + [{"date": tomorrow, "close": 999999}], clock=before_tomorrow_close)
        self.assertEqual(polluted, r)

    def test_current_mismatch_or_missing_history_does_not_fabricate_percentile(self):
        data = [dict(r) for r in self.history[-260:]]
        data[-20]["close"] = "1"
        result = context_for(data)
        self.assertEqual(result["referenceStatus"], "sourceMismatch")
        self.assertNotIn("percentile", result)
        self.assertIn("fiveSession", result)
        with tempfile.TemporaryDirectory() as tmp:
            missing = context_for(self.history[-250:], reference_path=Path(tmp) / "absent.csv")
            self.assertEqual(missing["referenceStatus"], "insufficient")
            self.assertNotIn("percentile", missing)
        short = context_for(self.history[-240:])
        self.assertNotIn("fiveSession", short)

    def test_failed_or_stale_source_does_not_show_fresh_card(self):
        data = self.history[-250:]
        self.assertEqual(context_for(data, provider_status="UNAVAILABLE")["status"], "unavailable")
        r = context_for(data, expected="2026-12-01")
        self.assertEqual(r["status"], "stale")
        self.assertNotIn("percentile", r)
        self.assertNotIn("fiveSession", r)

    def test_red_recovery_counts_two_sessions_without_changing_red(self):
        rows = [{"date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(), "close": 100} for i in range(250)]
        for price in (79, 82, 85, 86):
            rows.append({"date": (date.fromisoformat(rows[-1]["date"])+timedelta(days=1)).isoformat(), "close":price})
        v1 = build_episode_policy(rows)["light"]
        self.assertEqual(v1["code"], "RED")
        output = context_for(rows)
        self.assertEqual(output["recovery"]["confirmedSessions"], 2)
        self.assertEqual(output["recovery"]["requiredSessions"], 3)
        self.assertEqual(output["recovery"]["targetClose"], 84.0)

    @unittest.skipUnless(shutil.which("node"), "node is required for private HTML display test")
    def test_actual_private_renderer_ready_old_stale_and_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_public_site(tmp, "2026-12-22T05:45:00+08:00")
            public = (Path(tmp) / "index.html").read_text()
            private = (Path(tmp) / "private/index.html").read_text()
            self.assertNotIn('id="buyHoldPercentile"', public)
            self.assertEqual(private.count('id="buyHoldPercentile"'), 1)
            code = private.split("// BEGIN BUYHOLD CARD CONTEXT", 1)[1].split("\n", 1)[1].split("// END BUYHOLD CARD CONTEXT",1)[0]
            data = self.history[-252:]
            ctx = context_for(data)
            script = """
              const assert = require('node:assert/strict');
              function render(buyHold,bhCode,bhLight){
                  const fields={};
                  const $=id=>fields[id]??=( {textContent:''} );
                  const finiteNumber=v=>v!==null&&v!==undefined&&v!==''&&Number.isFinite(Number(v));
              """ + code + """
                  return Object.fromEntries(Object.entries(fields).map(([id, field])=>[id,field.textContent]));
              }
              const ctx=__FIXTURE__;
              const light={signalDate:ctx.signalDate};
              const ready=render({cardContext:ctx},'RED',light);
              assert.equal(ready.buyHoldPercentile,ctx.percentile.toFixed(1)+' / 100');
              assert.match(ready.buyHoldRecentMove,/加權/);
              assert.match(ready.buyHoldDrawdownChange,/高點變動/);
              assert.equal(render({},'RED',light).buyHoldContextDate,'待新快照');
              assert.equal(render({cardContext:{...ctx,status:'stale'}},'RED',light).buyHoldPercentile,'—');
              assert.equal(render({cardContext:ctx},'UNAVAILABLE',light).buyHoldRecentMove,'—');
            """.replace("__FIXTURE__", json.dumps(ctx))
            subprocess.run(["node", "-e", script], check=True)


if __name__ == "__main__":
    unittest.main()
