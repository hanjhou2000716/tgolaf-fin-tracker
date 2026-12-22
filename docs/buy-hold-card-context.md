# Buy & Hold card context

This is a display-only read of the authenticated Growth Mini App's existing
market data. It does not replace the V1 lamp, risk gates, episode budget,
valuation, schedules, or notifications. It does not copy private data to the
public Demo. The archive has public TAIEX price-index closes only.

`config/taiex-card-history.csv` is dated 2019-01-02 to 2026-11-30. The data is
from FinMind `TaiwanStockPrice` / `TAIEX` and independently compared with
TWSE `MI_5MINS_HIST` (94 available month reports through the 2026-12-21
validation date; no differing dates or closes in those reports). The latest
daily close still comes from Growth's validated current-session result; the
archive must not substitute for a missing current quote. The archive and
live histories must overlap by at least 20 matching sessions.

The scale is the midrank of the current 240-session drawdown severity in
the previous five completed calendar years ending at the start of the
current month (60 complete months). In-month reference data is frozen;
only the current drawdown changes daily. If the archive has expired or fails
the overlap check, the UI shows the five-year measure as unavailable; V1
and the independently calculable five-session fields continue unchanged.
Refresh the archive as routine maintenance before 2027-10, using verified
completed TAIEX closes and checking the overlap; never adjust old data to match a wrong quote.

The five-session change in drawdown is split into the change due to the
index level and the change due to the rolling high. The displayed
downgrade threshold holds the current rolling high fixed, so the point
target can change when an old high leaves the window.
