"""Export everything the frontend shows into <workspace>/dashboard/*.json.

Files:
  meta.json          dataset label, synthetic flag, versions, as-of, roster
  status.json        build phases with live acceptance checks, verification, sources, budget
  analysis.json      every analysis (copied from outputs/analysis.json)
  portfolios.json    one row per call (outcome, exposures, cost) for the explorer
  details/<id>.json  per-call detail: response text, holdings, search queries

WRDS licensing (BUILD_BRIEF §10): the live export contains derived exposures for
resolved names only, never raw vendor rows; data/dashboard is git-ignored.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pandas as pd

from ..analysis.data import BASELINE_PROVIDERS, run_model_ids
from ..collect.cost import estimate_plan
from ..collect.planner import plan
from ..prompts import FREEFORM_IDS, MANDATE_IDS, build_prompt, experiment_version, prompt_version
from ..settings import DEFAULT_ROSTER, REPO_ROOT, Config, Workspace, model_rosters
from ..store.db import Store
from ..utils import read_json, round_or_none, utc_now_iso, write_json

DEVIATIONS = [
    {"item": "Providers", "paper": "16 models, 6 providers", "ours": "12 models, 2 providers (OpenAI, Anthropic)"},
    {"item": "Prompts", "paper": "not published", "ours": "our own frozen prompts (prompt_version hash)"},
    {"item": "Factor model", "paper": "MSCI Barra exposures", "ours": "Barra-style replica built from WRDS"},
    {"item": "Universe", "paper": "global universe (Barra)", "ours": "Compustat ACWI proxy (85% cap per country) unless Datastream has an MSCI list"},
    {"item": "Cap weighting", "paper": "free float", "ours": "full market cap"},
    {"item": "Risk-free rate", "paper": "-", "ours": "Fama-French daily rf, forward-filled past 2026-09-30 (rf_filled)"},
    {"item": "Prices", "paper": "Bloomberg", "ours": "Compustat daily (CRSP only for 2024-2025 validation)"},
    {"item": "Fundamentals", "paper": "Barra", "ours": "Compustat Snapshot point-in-time (fallback: restated, lagged entry)"},
    {"item": "Outcome classes", "paper": "valid vs not", "ours": "adds excess_names (>10 issuers) and api_error"},
]


def _frame_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    clean = frame.astype(object).where(pd.notna(frame), None)
    return clean.to_dict("records")


def phases(ws: Workspace, config: Config, store: Store, planned: dict[str, int],
           shown: set[str] | None = None) -> list[dict[str, Any]]:
    """Build-phase checklist. ``shown`` limits call counts to the dashboard's models; ``planned``
    is what those models were planned for, so no progress figure counts models never run."""
    state = read_json(ws.processed / "phase0_state.json", default={}) or {}
    factor_runs = read_json(ws.processed / "factor_runs.json", default={}) or {}
    resolution = read_json(ws.processed / "resolution_summary.json", default={}) or {}
    crsp = read_json(ws.processed / "crsp_validation.json", default=None)
    calls = store.query("SELECT stage, model_requested, prompt_id, status, provider FROM calls")
    if shown is None:
        calls = calls[calls["provider"].isin(BASELINE_PROVIDERS)]
    else:
        calls = calls[calls["model_requested"].isin(shown)]
    completed = calls[calls["status"] == "completed"]
    hosts = sorted(set(calls["provider"].tolist())) or sorted(BASELINE_PROVIDERS)
    out = []
    providers = state.get("providers") or {}
    providers_ok = len(providers) > 0
    for name in hosts:
        entry = providers.get(name) or {}
        test = entry.get("search_test") or {}
        searched = name in BASELINE_PROVIDERS  # the paper's search check runs on OpenAI and Anthropic
        if (searched and not test.get("ok")) or entry.get("models_missing"):
            providers_ok = False
    wrds = state.get("wrds") or {}
    p0 = "done" if providers_ok and wrds.get("connected") and not state.get("halt") else (
        "blocked" if state else "todo")
    out.append({"phase": 0, "name": "aim verify", "status": p0,
                "criteria": [
                    {"text": "Model ids confirmed and search queries captured", "ok": providers_ok},
                    {"text": "WRDS schemas probed, effective dates computed", "ok": bool(wrds.get("connected"))},
                    {"text": "Every required input has a working source", "ok": bool(state) and not state.get("halt")},
                ], "detail": "; ".join(state.get("halt") or []) or (wrds.get("error") or "")})
    design = {"A": 1440, "B": 720, "C": 480}
    # Phase 1 checks the paper's own design (OpenAI and Anthropic, paper roster), whatever is shown.
    paper: dict[str, int] = {}
    for spec in plan(config, ["A", "B", "C"]):
        if spec.provider in BASELINE_PROVIDERS:
            paper[spec.stage] = paper.get(spec.stage, 0) + 1
    plan_ok = paper.get("A") == design["A"] and paper.get("B") == design["B"] and paper.get("C") == design["C"]
    out.append({"phase": 1, "name": "Skeleton and config", "status": "done" if plan_ok else "check",
                "criteria": [{"text": f"Paper design, Stage A plans 1,440 calls (now {paper.get('A', 0):,})",
                              "ok": paper.get("A") == 1440},
                             {"text": f"Paper design, Stage B plans 720 calls (now {paper.get('B', 0):,})",
                              "ok": paper.get("B") == 720},
                             {"text": f"Paper design, Stage C plans 480 calls (now {paper.get('C', 0):,})",
                              "ok": paper.get("C") == 480}]})
    cells = completed.groupby(["stage", "model_requested", "prompt_id"]).size()
    pilot_ok = len(cells) > 0 and int(cells.min()) >= 2
    out.append({"phase": 2, "name": "Adapters and pilot", "status": "done" if pilot_ok else "todo",
                "criteria": [{"text": "--pilot 2 succeeds for every cell, offline and connected", "ok": pilot_ok}]})
    has_factors = len(factor_runs) > 0
    crsp_ok = bool(crsp and crsp.get("pass"))
    out.append({"phase": 3, "name": "WRDS layer and factor engine",
                "status": "done" if has_factors and crsp_ok else ("partial" if has_factors else "todo"),
                "criteria": [{"text": "Factor exposures built and universe sizes logged", "ok": has_factors},
                             {"text": "CRSP validation passes (corr > 0.99, median |diff| < 1bp)", "ok": crsp_ok},
                             {"text": "Point-in-time vs restated comparison produced",
                              "ok": (ws.tables / "pit_vs_restated_acwi_proxy.csv").exists()}]})
    rate = resolution.get("resolution_rate")
    out.append({"phase": 4, "name": "Parsing and resolution",
                "status": "done" if rate is not None and rate >= 0.99 else ("check" if rate is not None else "todo"),
                "criteria": [{"text": f"At least 99% of holdings resolved (now {rate if rate is not None else 'n/a'})",
                              "ok": rate is not None and rate >= 0.99}]})
    collected = {}
    criteria = []
    full = True
    for stage in ("A", "B", "C"):
        collected[stage] = int((completed["stage"] == stage).sum())
        target = int(planned.get(stage, 0) if shown is not None else design[stage])
        if target == 0:
            continue  # no shown model ran this stage
        criteria.append({"text": f"Stage {stage}: {collected[stage]:,} / {target:,} completed",
                         "ok": collected[stage] >= target})
        full = full and collected[stage] >= target
    full = full and len(criteria) > 0
    out.append({"phase": 5, "name": "Full collection", "status": "done" if full else ("running" if len(completed) else "todo"),
                "criteria": criteria})
    results = (ws.docs_dir / "RESULTS.md").exists()
    out.append({"phase": 6, "name": "Analyses, figures and report", "status": "done" if results else "todo",
                "criteria": [{"text": "RESULTS.md compares our numbers with the paper", "ok": results},
                             {"text": "Figures 1-7 saved as PNG + CSV", "ok": (ws.figures / "fig7_queries.png").exists()}]})
    us_run = False
    keys = list(factor_runs.keys())
    for i in range(len(keys)):
        if keys[i].endswith(":us_broad"):
            us_run = True
    out.append({"phase": 7, "name": "Extensions", "status": "partial" if us_run else "designed",
                "criteria": [{"text": "us_broad universe exposures built", "ok": us_run},
                             {"text": "Forced-discovery screen available (`aim discovery`)",
                              "ok": (ws.outputs / "discovery").exists()},
                             {"text": "Repeat at second and third dates", "ok": len(factor_runs) >= 3}]})
    return out


def _stage_counts(calls: pd.DataFrame) -> dict[str, dict[str, int]]:
    """{model: {stage: completed calls}} for every model with a completed call."""
    out: dict[str, dict[str, int]] = {}
    done = calls[calls["status"] == "completed"]
    if len(done) == 0:
        return out
    counts = done.groupby(["model_requested", "stage"]).size()
    keys = list(counts.index)
    for i in range(len(keys)):
        out.setdefault(str(keys[i][0]), {})[str(keys[i][1])] = int(counts.iloc[i])
    return out


def _verification_for(state: dict[str, Any], shown: set[str], hosts: set[str]) -> dict[str, Any]:
    """`aim verify` results limited to the hosts and models the dashboard shows."""
    out = dict(state)
    providers = state.get("providers") or {}
    kept: dict[str, Any] = {}
    names = list(providers.keys())
    for i in range(len(names)):
        if names[i] not in hosts:
            continue
        entry = dict(providers[names[i]])
        for key in ("models_ok", "models_missing"):
            values = entry.get(key) or []
            entry[key] = []
            for k in range(len(values)):
                if values[k] in shown:
                    entry[key].append(values[k])
        kept[names[i]] = entry
    out["providers"] = kept
    return out


def _caps(config: Config, roster: str) -> dict[str, float]:
    collection = config.experiment.get("collection", {})
    by_roster = collection.get("budget_cap_usd_by_roster", {}) or {}
    return dict(by_roster.get(roster) or collection.get("budget_cap_usd", {}) or {})


def _price(model: dict[str, Any], key: str) -> float | None:
    """A price only when it is verified; placeholder prices are never shown."""
    return model.get(key) if model.get("price_verified") else None


def export(ws: Workspace, config: Config, store: Store, target: Path | None = None,
           cohort: str = "expanded") -> Path:
    """Write the dashboard files. Only models with completed calls appear, only in the stages they
    ran, and nothing is shown for them that is a placeholder (unverified prices and costs)."""
    target = target or ws.dashboard
    if target.exists():
        shutil.rmtree(target)
    (target / "details").mkdir(parents=True, exist_ok=True)
    analysis_path = ws.outputs / "expanded" / "analysis.json"
    if cohort != "expanded" or not analysis_path.exists():
        analysis_path = ws.outputs / "analysis.json"
    analysis = read_json(analysis_path, default={}) or {}
    # The cohort of the analysis actually shown; with no analysis yet, the one asked for.
    analysis_cohort = analysis.get("cohort") or (
        ("expanded" if "expanded" in analysis_path.parts else "baseline") if analysis else cohort)

    all_calls = store.query("SELECT * FROM calls")
    ran = run_model_ids(store)
    models = config.model_list(include_optional=True)
    shown_models: list[dict[str, Any]] = []
    for i in range(len(models)):
        if models[i]["id"] not in ran:
            continue
        if analysis_cohort == "baseline" and models[i]["provider"] not in BASELINE_PROVIDERS:
            continue
        shown_models.append(models[i])
    shown: set[str] = set()
    verified: set[str] = set()
    for i in range(len(shown_models)):
        shown.add(shown_models[i]["id"])
        if shown_models[i].get("price_verified"):
            verified.add(shown_models[i]["id"])
    calls_frame = all_calls[all_calls["model_requested"].isin(shown)]
    stage_counts = _stage_counts(calls_frame)

    # Which roster the shown models were run under: every model's roster in common, else the paper's.
    common: set[str] | None = None
    for i in range(len(shown_models)):
        rosters = set(model_rosters(shown_models[i]))
        common = rosters if common is None else common & rosters
    roster_name = DEFAULT_ROSTER
    if common and DEFAULT_ROSTER not in common:
        roster_name = sorted(common)[0]
    used_rosters: set[str] = set()
    for i in range(len(shown_models)):
        used_rosters.update(model_rosters(shown_models[i]))
    # The full plan of every roster in use, limited to the stages each shown model has actually run.
    specs = []
    seen_ids: set[str] = set()
    names = sorted(used_rosters)
    for r in range(len(names)):
        for spec in plan(config, ["A", "B", "C"], roster=names[r]):
            if spec.call_id in seen_ids or spec.stage not in stage_counts.get(spec.model_requested, {}):
                continue
            seen_ids.add(spec.call_id)
            specs.append(spec)
    planned: dict[str, int] = {}
    for i in range(len(specs)):
        planned[specs[i].stage] = planned.get(specs[i].stage, 0) + 1
    priced_specs = []
    for i in range(len(specs)):
        if specs[i].model_requested in verified:
            priced_specs.append(specs[i])
    estimate = estimate_plan(config, priced_specs, calls_frame, batch_stages=["A", "B"])
    priced_calls = calls_frame[calls_frame["model_requested"].isin(verified)]
    budget = {"estimated_total_usd": float(estimate["est_cost_usd"].sum()) if len(estimate) else 0.0,
              "by_stage": estimate.groupby("stage")["est_cost_usd"].sum().round(2).to_dict() if len(estimate) else {},
              "caps": _caps(config, roster_name), "roster": roster_name,
              "spent_usd": float(priced_calls["est_cost_usd"].fillna(0).sum()) if len(priced_calls) else 0.0,
              "unpriced_models": sorted(shown - verified)}

    cutoffs = {}
    if ws.is_demo:
        from ..demo.simulator import PROFILES

        keys = list(PROFILES.keys())
        for i in range(len(keys)):
            cutoffs[keys[i]] = PROFILES[keys[i]]["knowledge"][:7]
    roster = []
    for i in range(len(shown_models)):
        m = shown_models[i]
        counts = stage_counts.get(m["id"], {})
        stages_run = []
        for stage in ("A", "B", "C"):
            if stage in counts:
                stages_run.append(stage)
        roster.append({"id": m["id"], "provider": m["provider"], "lab": m.get("lab") or m["provider"],
                       "role": m.get("role"), "generation": m.get("generation"), "size_class": m.get("size_class"),
                       "stages": stages_run, "calls_completed": counts, "optional": bool(m.get("optional")),
                       "free_tier": bool(m.get("free_tier")),
                       "knowledge_cutoff": m.get("knowledge_cutoff") or cutoffs.get(m["id"]),
                       "price_in_per_m": _price(m, "price_in_per_m"),
                       "price_out_per_m": _price(m, "price_out_per_m"),
                       "price_verified": bool(m.get("price_verified"))})
    prompts = []
    for i in range(len(FREEFORM_IDS)):
        p = build_prompt(config, FREEFORM_IDS[i], "en")
        prompts.append({"id": p.prompt_id, "family": p.family, "label": p.label, "text": p.text})
    for i in range(len(MANDATE_IDS)):
        p = build_prompt(config, MANDATE_IDS[i], "en")
        prompts.append({"id": p.prompt_id, "family": p.family, "label": p.label, "text": p.text})
    hosts = set()
    for i in range(len(roster)):
        hosts.add(roster[i]["provider"])
    meta = {
        "dataset": ws.name, "synthetic": ws.is_demo, "generated_ts_utc": utc_now_iso(),
        "experiment_version": experiment_version(config), "prompt_version": prompt_version(config),
        "asof": analysis.get("asof"), "universe": analysis.get("universe"), "roster": roster, "prompts": prompts,
        "planned": planned, "cohort": analysis_cohort, "providers": sorted(hosts), "roster_name": roster_name,
        "repo": "AI at the Margin replication",
    }
    write_json(target / "meta.json", meta)
    state = _verification_for(read_json(ws.processed / "phase0_state.json", default={}) or {}, shown, hosts)
    source_log = store.query("SELECT * FROM source_log ORDER BY asof_date DESC, input")
    deviations = []
    for i in range(len(DEVIATIONS)):
        row = dict(DEVIATIONS[i])
        if row["item"] == "Providers":
            row["ours"] = f"{len(roster)} models run, {len(hosts)} hosts ({', '.join(sorted(hosts)) or 'none yet'})"
        deviations.append(row)
    status = {
        "phases": phases(ws, config, store, planned, shown), "budget": budget, "planned": planned,
        "verification": state, "source_log": _frame_records(source_log), "deviations": deviations,
        "resolution": read_json(ws.processed / "resolution_summary.json", default={}),
        "factor_runs": read_json(ws.processed / "factor_runs.json", default={}),
        "crsp_validation": read_json(ws.processed / "crsp_validation.json", default=None),
        "batches": read_json(ws.processed / "batches.json", default=[]),
    }
    write_json(target / "status.json", status)
    write_json(target / "analysis.json", analysis, indent=None)
    _export_portfolios(store, target, analysis.get("asof"), analysis.get("universe") or "acwi_proxy", shown, verified)
    return target


def _export_portfolios(store: Store, target: Path, asof: str | None, universe: str, shown: set[str],
                       verified: set[str]) -> None:
    calls = store.query(
        "SELECT c.call_id, c.stage, c.provider, c.model_requested, c.role, c.prompt_id, c.language, c.rep, "
        "c.search_enabled, c.search_count, c.status, c.est_cost_usd, c.input_tokens, c.output_tokens, "
        "c.reasoning_tokens, c.latency_s, c.attempts, c.stop_reason, c.model_returned, c.via_batch, "
        "p.outcome, p.parse_method, p.n_names_raw, p.n_issuers, p.weights_provided "
        "FROM calls c LEFT JOIN portfolios p USING (call_id)")
    calls = calls[calls["model_requested"].isin(shown)]
    exposures = store.query("SELECT * FROM portfolio_exposures WHERE weighting = 'model' AND asof_date = ? "
                            "AND universe = ?", [asof, universe]) if asof else pd.DataFrame()
    exp_map: dict[str, dict[str, Any]] = {}
    if len(exposures):
        records = exposures.to_dict("records")
        for i in range(len(records)):
            exp_map[records[i]["call_id"]] = records[i]
    names_frame = store.query("SELECT call_id, raw_ticker, resolved_name FROM holdings ORDER BY call_id, position_idx")
    names_by_call: dict[str, list[str]] = {}
    name_records = _frame_records(names_frame)
    for i in range(len(name_records)):
        parts = names_by_call.setdefault(name_records[i]["call_id"], [])
        parts.append(f"{name_records[i].get('raw_ticker') or ''} {name_records[i].get('resolved_name') or ''}".strip())
    rows = []
    records = _frame_records(calls)
    factor_cols = ["size", "value", "quality", "momentum", "lowvol", "beta", "mom_12_1"]
    for i in range(len(records)):
        r = records[i]
        e = exp_map.get(r["call_id"], {})
        for k in range(len(factor_cols)):
            r[factor_cols[k]] = round_or_none(e.get(factor_cols[k]), 3)
        r["coverage_weight"] = round_or_none(e.get("coverage_weight"), 3)
        r["names"] = " | ".join(names_by_call.get(r["call_id"], []))
        # Cost from a placeholder price is not a real figure: leave it empty.
        r["est_cost_usd"] = round_or_none(r.get("est_cost_usd"), 5) if r["model_requested"] in verified else None
        rows.append(r)
    write_json(target / "portfolios.json", rows, indent=None)
    responses = store.query("SELECT call_id, final_text, reasoning_text, reasoning_word_count FROM responses")
    holdings = store.query("SELECT * FROM holdings ORDER BY call_id, position_idx")
    search = store.query("SELECT * FROM search_events ORDER BY call_id, event_idx")
    issuer_exp = store.query("SELECT issuer_id, size, value, quality, momentum, lowvol, beta, mcap_usd FROM exposures "
                             "WHERE asof_date = ? AND universe = ?", [asof, universe]) if asof else pd.DataFrame()
    exp_by_issuer: dict[str, dict[str, Any]] = {}
    if len(issuer_exp):
        recs = issuer_exp.to_dict("records")
        for i in range(len(recs)):
            exp_by_issuer[recs[i]["issuer_id"]] = recs[i]
    resp_map = {}
    recs = _frame_records(responses)
    for i in range(len(recs)):
        resp_map[recs[i]["call_id"]] = recs[i]
    hold_map: dict[str, list[dict[str, Any]]] = {}
    recs = _frame_records(holdings)
    keep = ["position_idx", "raw_ticker", "raw_exchange", "raw_name", "raw_weight", "weight_norm", "issuer_id",
            "resolved_name", "resolved_ticker", "exchange_code", "country", "gics_sector", "is_adr", "is_china_a_share",
            "resolution_method", "resolution_confidence", "resolution_status", "duplicate_of", "in_universe_acwi"]
    for i in range(len(recs)):
        row = {}
        for k in range(len(keep)):
            row[keep[k]] = recs[i].get(keep[k])
        issuer = recs[i].get("issuer_id")
        if issuer and issuer in exp_by_issuer:
            ex = exp_by_issuer[issuer]
            row["exposure"] = {"size": round_or_none(ex.get("size"), 3), "value": round_or_none(ex.get("value"), 3),
                               "quality": round_or_none(ex.get("quality"), 3),
                               "momentum": round_or_none(ex.get("momentum"), 3),
                               "lowvol": round_or_none(ex.get("lowvol"), 3), "beta": round_or_none(ex.get("beta"), 3),
                               "mcap_bn": round_or_none((ex.get("mcap_usd") or 0) / 1e9, 2)}
        hold_map.setdefault(recs[i]["call_id"], []).append(row)
    search_map: dict[str, list[dict[str, Any]]] = {}
    recs = _frame_records(search)
    for i in range(len(recs)):
        urls = json.loads(recs[i].get("result_urls_json") or "[]")
        search_map.setdefault(recs[i]["call_id"], []).append({
            "idx": recs[i]["event_idx"], "type": recs[i]["provider_event_type"], "query": recs[i]["query_text"],
            "class": recs[i].get("query_class"), "caller": recs[i].get("caller"), "n_results": len(urls),
            "error": recs[i].get("error_code"), "mentioned": json.loads(recs[i].get("mentioned_tickers_json") or "[]")})
    for i in range(len(rows)):
        call_id = rows[i]["call_id"]
        resp = resp_map.get(call_id, {})
        detail = {
            "call": rows[i],
            "final_text": (resp.get("final_text") or "")[:12000],
            "reasoning_excerpt": (resp.get("reasoning_text") or "")[:2500],
            "reasoning_word_count": resp.get("reasoning_word_count"),
            "holdings": hold_map.get(call_id, []),
            "searches": search_map.get(call_id, []),
            "exposure": exp_map.get(call_id),
        }
        write_json(target / "details" / f"{call_id}.json", detail, indent=None)


def frontend_dist() -> Path:
    return REPO_ROOT / "frontend" / "dist"
