import csv
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from buy_hold_policy import build_episode_policy
from buy_hold_rebound import ARCHIVE, build_rebound_display, replay_red_rebound
from public_site import write_public_site


class RedReboundTests(unittest.TestCase):
    def replay(self, values, base=None):
        return replay_red_rebound([101]*10+values, ["BLUE"]*10+(base or ["RED"]*len(values)))

    def test_first_seven_days_are_excluded_then_two_confirmations(self):
        p=[100]*7+[106,106]
        self.assertIsNone(self.replay(p[:-1])["locked"])
        self.assertEqual(self.replay(p)["locked"],100)

    def test_return_requires_two_closes_below_four_or_one_break_of_low(self):
        p=[100]*7+[106,107]
        self.assertEqual(self.replay(p+[103.99])["locked"],100)
        self.assertEqual(self.replay(p+[104,104])["locked"],100)
        self.assertIsNone(self.replay(p+[103.99,103.99])["locked"])
        self.assertEqual(self.replay(p+[99.99])["redSessions"],1)
        self.assertIsNone(self.replay(p+[99.99])["locked"])

    def test_alternating_or_new_reference_does_not_carry_confirmation(self):
        p=[100]*7+[106,99,106]
        self.assertIsNone(self.replay(p)["locked"])
        self.assertEqual(self.replay(p+[106])["locked"],99)
        self.assertIsNone(self.replay([100]*7+[106,105.99,106])["locked"])

    def test_real_completed_sessions_and_unavailable_path(self):
        with ARCHIVE.open() as f: rows=list(csv.DictReader(f))
        for asof, expected in (("2026-11-27", "REBOUND"),("2026-12-14","WAITING"),("2026-12-22","WAITING")):
            recent=[r for r in rows if r["date"]<=asof][-250:]
            clock=datetime.fromisoformat(asof+"T15:00:00+08:00")
            base=build_episode_policy(recent,as_of=clock)["light"]
            self.assertEqual(base["code"], "RED")
            market={"status":"READY","expectedLatestSessionDate":asof}
            c=build_rebound_display(recent,base,as_of=clock,market_data=market)
            self.assertEqual(c["status"],expected)
            self.assertEqual(c["signalDate"],asof)
            if expected=="REBOUND":
                self.assertEqual(c["displayCode"],"ORANGE")
            self.assertNotIn("recommendation",c)
            self.assertEqual(base["code"],"RED")
        test=build_rebound_display(recent,base,as_of=clock,market_data=market,reference_path=Path("/no/seed.csv"))
        self.assertEqual(test,{"status":"UNAVAILABLE"})

    @unittest.skipUnless(shutil.which("node"),"node required for Mini App renderer")
    def test_existing_private_card_only_updates_verified_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_public_site(tmp,"2026-12-22T15:00:00+08:00")
            public=(Path(tmp)/"index.html").read_text()
            private=(Path(tmp)/"private/index.html").read_text()
            self.assertNotIn("BEGIN PRIVATE RED REBOUND",public)
            self.assertNotIn("動態解讀",private)
            self.assertEqual(private.count('id="buyHoldMeaningText"'),1)
            js=private.split("// BEGIN PRIVATE RED REBOUND",1)[1].split("// END PRIVATE RED REBOUND",1)[0]
            code="""const assert=require('node:assert/strict');
function render(reboundDisplay,bhCode='RED'){
 const o={};const buyHold={reboundDisplay},bhLight={signalDate:'2026-12-22'},lightElement={};
 const metricsPanel=null,panelClassNames=[];
 const finiteNumber=(v)=>typeof v==='number'&&Number.isFinite(v);
 const setBuyHoldLamp=(e,k)=>{e.k=k;};const $=(id)=>o[id]??={};
 """+js+"""
 return [lightElement.k,o.buyHoldMeaningText?.textContent,o.buyHoldActionText?.textContent];
}
const payload={status:'REBOUND',baseCode:'RED',displayCode:'ORANGE',signalDate:'2026-12-22',failbackClose:37474.62};
assert.deepEqual(render(payload),['ORANGE','反彈確認','（原風控：紅燈）']);
assert.equal(render({...payload,signalDate:'2026-12-21'})[0],undefined);
assert.equal(render({},'RED')[0],undefined);
assert.equal(render(payload,'YELLOW')[0],undefined);
"""
            subprocess.run(["node","-e",code],check=True)

if __name__=="__main__":
    unittest.main()
