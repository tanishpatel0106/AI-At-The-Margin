"""The dashboard lists only models that ran, only in the stages they ran, with no placeholder prices."""

import json
from copy import deepcopy

from aimargin.collect.planner import plan_stage
from aimargin.dashboard.export import export
from aimargin.settings import Workspace
from aimargin.store.db import Store


def test_dashboard_shows_only_models_that_ran(config, tmp_path):
    config = deepcopy(config)
    # Make one run model carry an unverified (placeholder) price.
    for model in config.models["models"]:
        if model["id"] == "kimi-k2.6":
            model["price_verified"] = False
    ws = Workspace("test", tmp_path, tmp_path / "docs")
    store = Store(ws.db_path)
    try:
        rows = []
        for spec in plan_stage(config, "A", 1, roster="budget"):
            if spec.model_requested in ("gpt-oss-120b", "kimi-k2.6"):
                rows.append({**spec.as_dict(), "status": "completed", "est_cost_usd": 0.01})
            elif spec.model_requested == "gemini-3.6-flash":
                rows.append({**spec.as_dict(), "status": "error"})  # tried, never completed
        store.upsert("calls", rows)
        target = export(ws, config, store)
    finally:
        store.close()
    meta = json.loads((target / "meta.json").read_text())
    roster = {}
    for row in meta["roster"]:
        roster[row["id"]] = row
    assert set(roster) == {"gpt-oss-120b", "kimi-k2.6"}
    assert roster["gpt-oss-120b"]["stages"] == ["A"] and roster["gpt-oss-120b"]["calls_completed"] == {"A": 4}
    assert roster["kimi-k2.6"]["price_in_per_m"] is None and roster["kimi-k2.6"]["price_out_per_m"] is None
    assert meta["planned"] == {"A": 240}  # the full Stage A plan of the two models that ran, nothing else
    portfolios = json.loads((target / "portfolios.json").read_text())
    models = set()
    for row in portfolios:
        models.add(row["model_requested"])
        if row["model_requested"] == "kimi-k2.6":
            assert row["est_cost_usd"] is None  # cost from a placeholder price is not shown
    assert models == {"gpt-oss-120b", "kimi-k2.6"}
    status = json.loads((target / "status.json").read_text())
    assert status["budget"]["caps"] == {"A": 8.0, "B": 5.0, "C": 10.0}
    assert status["budget"]["unpriced_models"] == ["kimi-k2.6"]
    for text in ((target / "meta.json").read_text(), (target / "status.json").read_text()):
        assert "gemini-3.6-flash" not in text and "gpt-6-astra" not in text


def test_unreadable_security_master_falls_back(tmp_path, monkeypatch):
    import pandas as pd

    from aimargin import pipeline

    ws = Workspace("test", tmp_path, tmp_path / "docs")
    ws.processed.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame({"gvkey": ["001690"], "tic": ["AAPL"]})
    frame.to_parquet(ws.processed / "security_master.parquet", index=False)

    def broken(*args, **kwargs):
        raise OSError("Repetition level histogram size mismatch")

    monkeypatch.setattr(pipeline.pd, "read_parquet", broken)
    master = pipeline.load_master(ws)  # read through DuckDB instead
    assert master is not None and master["tic"].tolist() == ["AAPL"]
    (ws.processed / "security_master.parquet").write_bytes(b"not parquet")
    assert pipeline.load_master(ws) is None  # unreadable everywhere: warn and carry on unresolved
