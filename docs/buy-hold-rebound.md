# Growth red rebound display
No change to V1 actions, thresholds, holdings, gates, budget or Telegram.
Only the existing authenticated card can temporarily show rebound orange while V1 remains red.
After seven complete red sessions, two consecutive closes must be 6% above an unchanged
10-session rolling closing low. Freeze that low on activation. Return to red on a closing
break below the low, or two consecutive closes below low +4%. Resume the underlying display
if the formal V1 light independently changes. The current close is never read from the archive.

The market-only TAIEX archive spans 2024-01 to 2026-12-22, obtained from FinMind
TaiwanStockPrice. Compare a minimum of 20 common sessions against validated live history,
require exact common trading dates and allow only one cent of rounding. Recent close
38,667.49 matches TWSE. Refresh archive before 2027-10; if overlap/provider validation
fails the private card silently retains the formal V1 light. Do not alter the settlement
or notification workflow for refresh.
