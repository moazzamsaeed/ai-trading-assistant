"""Stock-options engine: long calls/puts on the equities watchlist, entry decisions
from the user's self-hosted LLM, everything else (contract, size, exits, risk) in
code. Own $10k paper pool, fully separate from the SPY condor."""

STRATEGY_CALL = "stock_opt_call"
STRATEGY_PUT = "stock_opt_put"
STRATEGIES = (STRATEGY_CALL, STRATEGY_PUT)
