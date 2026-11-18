"""Returns stay numeric when WRDS data arrives with an all-missing FX column (object dtype)."""

import numpy as np
import pandas as pd

from aimargin.factors.descriptors import market_return
from aimargin.factors.returns import to_wide, total_returns


def test_object_fx_column_keeps_returns_numeric():
    dates = pd.to_datetime(["2026-11-12", "2026-11-13", "2026-11-16"])
    prices = pd.DataFrame({
        "gvkey": ["000001"] * 3 + ["000002"] * 3, "iid": ["01"] * 6, "date": list(dates) * 2,
        "currency": ["USD"] * 3 + ["EUR"] * 3, "price": [10.0, 10.5, 11.0, 20.0, 19.0, 19.5],
        "adj": [1.0] * 6, "trfd": [1.0] * 6, "shares": [100.0] * 6,
    })
    fx = pd.DataFrame({"USD": [1.0, 1.0, 1.0], "EUR": [1.1, 1.1, 1.1], "JPY": [None, None, None]},
                      index=dates).astype({"JPY": object})
    returns = total_returns(prices, fx)
    assert returns["ret_usd"].dtype == float
    primary = pd.DataFrame({"gvkey": ["000001", "000002"], "iid": ["01", "01"], "issuer_id": ["A", "B"]})
    wide = to_wide(returns, primary, "ret_usd")
    assert all(dtype == float for dtype in wide.dtypes)
    np.log1p(wide)  # failed with "loop of ufunc does not support argument 0 of type float"
    caps = to_wide(returns.assign(cap_usd=returns["usd_price"] * returns["shares"]), primary, "cap_usd")
    assert market_return(wide, caps.astype(object), ["A", "B"]).dtype == float
