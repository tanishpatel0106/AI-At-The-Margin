# Runbook

How to run the real experiment, end to end. Every command is idempotent: re-running it skips work that is
already done.

## 0. Setup (once per machine)

```bash
pip install -e ".[wrds,dev]"
```

```bash
cp .env.example .env
```

In `.env`, set:
- `AIM_OPENAI_API_KEY` and `AIM_ANTHROPIC_API_KEY` (the `AIM_` prefix avoids clashes with other tools);
- `WRDS_USERNAME`, plus `WRDS_PASSWORD` if you want `aim verify` to write `~/.pgpass` for you.

Load the file into your shell with `set -a; source .env; set +a`.

WRDS is a PostgreSQL connection to `wrds-pgdata.wharton.upenn.edu:9737`. **The first connection from a new machine
triggers a Duo push: approve it.** Some cloud sandboxes block this port. `aim verify` reports that explicitly
rather than failing silently.

## 1. Phase 0: `aim verify`

```bash
aim verify
```

What it does:
- Lists each provider's models and confirms every id in `config/models.yaml`.
- Explicit verification can make a paid search test for each available OpenAI and Anthropic probe model.
  Use `--no-search-test` for model listings alone.
- Probes every WRDS table in `config/wrds_schema.yaml`, picks the physical column for each logical field, and
  writes `config/wrds_schema.resolved.yaml`.
- Computes effective latest dates (the 50%-of-median row-count rule; future-dated rows are dropped and counted).
- Picks primary → fallback sources per input (`config/sources.yaml`).
- Writes `docs/PHASE0_VERIFICATION.md`.

It halts (exit 2) only when a *required* input has no working source. Pipeline commands re-run the relevant
checks automatically when verification is stale. Automatic provider preflight uses model listings only.

Before production, fill in:
- `knowledge_cutoff` for the OpenAI models, and any placeholder prices (`price_verified: false`), in
  `config/models.yaml`;
- the Anthropic `api_version` if it changes.

## 2. Phases 1–2: plan, dry run, pilot

```bash
aim plan --stage A --dry-run
```

```bash
aim plan --stage C --pilot 2 --dry-run
```

```bash
aim collect --stage C --pilot 2
```

`--dry-run` shows the default planned call count (A 1,920 · B 960 · C 840) and the estimated cost. It is required: collect
refuses to run without a dry run that matches the current plan.

Run the pilot (`--pilot 2`) for every stage. Once pilot calls exist, a fresh dry run re-estimates the cost from
measured token usage. Then run `aim refresh` and check the dashboard: refusals, parse methods, the resolution rate
(target ≥ 99%) and `data/manual/ticker_review.csv`.

## 3. Freeze prompts, then collect inside one window (Phase 5)

`prompt_version` and `experiment_version` hash everything that defines the run. Once collection starts, do not edit
`config/prompts/*` or the roster.

```bash
aim collect --stage A
```

```bash
aim collect --stage B
```

```bash
aim collect --stage C
```

Run a matching full-stage dry run before each command. The expanded roster uses
direct collection. For a baseline-only configuration, add `--batch` to both
planning and collection for A/B and repeat `aim batch-poll --stage A` or
`--stage B` until collected. Stage C uses direct collection.

Transport errors (429 `slow_down`, 503/529 overloaded, timeouts) are retried with backoff and honour
`Retry-After`. Refusals and malformed answers are recorded, never retried. `--resume` re-attempts calls that
previously failed in transport. A per-stage budget cap (`experiment.yaml`) stops scheduling new calls once it would
be crossed.

## 4. Phase 3: WRDS and factors

```bash
aim resolve
```

```bash
aim wrds validate-crsp
```

```bash
aim factors build --asof YYYY-MM-DD --universe acwi_proxy
```

```bash
aim factors build --asof YYYY-MM-DD --universe us_broad
```

- **`aim resolve`**: builds the CIQ + Compustat security master (cached), then resolves every holding.
- **`aim wrds validate-crsp`**: compares returns against CRSP for 2024–2025. Acceptance: correlation above 0.99
  and median |diff| below 1bp.
- **`aim factors build`**: run for both universes. Use the last trading day of the window as the as-of date.
  Prices and FX must cover it; otherwise the coverage gate moves it back.

Every pull is cached in `data/raw/wrds/<library>.<table>/<asof>[__tag].parquet`, with the SQL and pull time beside
it. Delete a cache file to force a re-pull.

## 5. Phase 6: analyses, figures and report

```bash
aim refresh
```

This runs parse, resolve, exposures, analyze (the paper's OpenAI/Anthropic baseline, then every model that ran),
figures, report and dashboard export. Then edit the "Note" column of
`docs/RESULTS.md`: each difference from the paper needs a substantive explanation before circulating.

```bash
aim dashboard serve
```

Open http://127.0.0.1:8765 and switch between the **live** and **demo** datasets in the header.

The dashboard lists **only models with completed calls**, and for each only the stages it has run
(the roster shows completed calls per stage). Planned counts, progress and the budget estimate
cover just those models and stages, and the budget caps are those of the roster they ran under.
Prices that are not verified (`price_verified: false`) are never shown, and neither are costs
computed from them; free models show as "free". `aim dashboard export --cohort baseline` limits it
to OpenAI and Anthropic.

## 6. Manual files (`data/manual/`)

| File | Use |
|---|---|
| `ticker_overrides.csv` | Force a raw ticker (+ optional exchange) to a master `item_id` or `gvkey`/`iid` |
| `crosslisting_overrides.csv` | Exceptions where two CIQ companies are really one issuer |
| `query_labels_gold.csv` | Hand labels for ≥ 200 search queries (Cohen's κ for the classifier) |
| `ticker_review.csv` | Written by `aim resolve`: low-confidence and unresolved tickers, with suggestions |

## 7. Phase 7: extensions

- Second and third dates: re-run collection in a new window and run `aim factors build` with the new as-of date.
- US universe: `--universe us_broad` on `factors build`, `exposures` and `analyze`.
- Forced discovery: `aim discovery screen --mandate MOMENTUM --top 100` writes the timestamped candidate set and
  the exact prompt to `data/outputs/discovery/`.

## Troubleshooting

- **`no API key`**: check that `AIM_OPENAI_API_KEY` / `AIM_ANTHROPIC_API_KEY` are exported in the shell running `aim`.
- **`cannot reach wrds-pgdata…`**: the network blocks port 9737. Use a machine on the university network or VPN.
- **A WRDS column was renamed**: add the new name to the candidate list in `config/wrds_schema.yaml` and re-run
  `aim verify`.
- **A model id changed**: `aim verify` lists it under "models missing". Update `config/models.yaml` *before*
  collection (it changes `experiment_version`).

## Direct DeepSeek and Kimi pilot

Export `AIM_DEEPSEEK_API_KEY` and `AIM_KIMI_API_KEY` using the same shell setup as the
existing keys. Use an international Kimi API Platform key with the configured
`api.moonshot.ai` endpoint. The default Stage A roster now has 16 models, so Pilot 1
plans 64 calls. Previously completed calls in the same workspace are skipped.

```bash
aim plan --stage A --dry-run --pilot 1
aim collect --stage A --pilot 1
```

Automatic collection preflight refreshes model listings when verification is stale.
It omits paid search probes. To refresh listings explicitly without checking WRDS
or sending probes, run `aim verify --no-wrds --no-search-test`. Explicit
`aim verify` can send paid OpenAI and Anthropic search probes when their probe
models are available. `--skip-verify` skips collection preflight entirely.

DeepSeek and Kimi are enabled for direct A/B collection. An A/B plan containing the new providers cannot
use `--batch`. Use the original roster in a separate configuration directory
selected by `AIM_CONFIG_DIR` for OpenAI/Anthropic-only batch runs.

The dry-run cost is for the full plan, including calls the runner may skip.
DeepSeek estimates use peak, cache-miss rates. Kimi uses standard uncached rates
with the provider's default cache TTL. These are token-based estimates, not
invoice reconciliation. Both new providers request high reasoning effort and cap
completion at 8,192 tokens, including reasoning.

After parsing, resolution, and exposure aggregation, `aim analyze` and
`aim refresh` keep the original baseline analysis. Use
`aim analyze --cohort expanded` for a separate four-provider analysis in
`outputs/expanded` under the data directory. Run `aim figures --cohort expanded`
to render figures and their CSVs in `outputs/expanded/figures` from that saved
analysis. Figures that require unavailable Stage B or C inputs are skipped.
Default figures, the paper comparison and the report use the baseline; the dashboard uses the
expanded analysis when it exists (`aim refresh` writes both).

## Expanded Stage C search pilot

Stage C Pilot 1 plans 56 direct calls. The original 32 OpenAI/Anthropic calls
keep their IDs. DeepSeek V4 Pro (`deepseek-v4-pro`) and Moonshot Kimi K3.1 Pro
(`kimi-k3.1-pro`) and K3 (`kimi-k3`) add 24 calls. DeepSeek Flash ignores the
Responses web-search tool and stays in A/B. The new models use each provider's
server-side Responses search with automatic invocation. No external search tool
or client-side search loop is used.

```bash
aim plan --stage C --dry-run --pilot 1
aim collect --stage C --pilot 1
```

Use `aim analyze --cohort expanded` for the combined analysis. Default analysis
outputs still use the OpenAI/Anthropic baseline; the dashboard shows the expanded one. For the expanded
models, the Responses endpoint can behave differently from the Chat Completions
endpoint used in A/B. Kimi uses its Responses reasoning defaults and may decide
to search before model generation.
DeepSeek documents successful search-query and page-fetch counts, but does not
guarantee query text or source URLs. Kimi exposes search queries and optional
source URLs, and does not document a separate fetch count for this endpoint.
Search attempts, known zero use, and unavailable telemetry are recorded
separately. Query content analysis uses visible queries only.

Dry-run assumptions use 60% search invocation. DeepSeek estimates four billed
queries per invocation and one fetch per query. Kimi estimates one billed search
per invocation. The estimate adds tool fees separately from token charges.
Measured token usage already includes tool context, so it receives no additional
context-token allowance. Billed counts can differ from attempts and visible
query rows. When usage is unavailable, the stored cost reflects the known
components only. The dry-run figure is an estimate, not a billing cap.

## Budget roster (free and low-cost models)

The `budget` roster runs a broad set of free and inexpensive models while the paper's
flagship roster stays configured but unplanned. Pass `--roster budget` to `aim plan` and
`aim collect`; without it, every command uses the paper roster unchanged.

| Host | Key variable | Tier | Models |
|---|---|---|---|
| OpenAI | `AIM_OPENAI_API_KEY` | paid | `gpt-6-luna` (A, B and C with web search) |
| Anthropic | `AIM_ANTHROPIC_API_KEY` or `AIM_ANTHROPIC_KEY` | paid | `claude-haiku-5-5` (A, B and C with web search) |
| DeepSeek | `AIM_DEEPSEEK_API_KEY` | paid | `deepseek-flash` |
| Groq | `AIM_GROQ_API_KEY` | free | gpt-oss 120B/20B, Qwen 3.8 27B |
| NVIDIA (build.nvidia.com) | `AIM_NVIDIA_API_KEY` | free | Nemotron (5), Mistral Large 4, MiniMax M3.1 Flash, Step-5, Muse Glimmer, Gemma 4 31B, Laguna XS, gpt-oss-20b |
| OpenRouter | `AIM_OPENROUTER_API_KEY` | free | ERNIE 5.5 Flash, North Mini Code, dots-3-note, Ling 3.2 Flash, LFM-3 1.7B, Particle-1, Flint 1.0 |
| OpenRouter | same key | paid | Kimi K2.6, DeepSeek V4 Pro, Grok 4.3, GLM-5.3 (+ Flash), Llama 4 Maverick, Qwen 3.7 Plus, Seed 2.0 Mini, Phi-4, Gemma 4 (2) |
| Google Gemini | `AIM_GEMINI_KEY` or `AIM_GEMINI_API_KEY` | free | Gemini 4 Hydrogen, 3.8 Flash, 3.6 Flash, 3 Flash Preview, 3.5 Flash-Lite, 3.1 Flash-Lite, Gemma 4 26B and 31B (A and B; Stage C waits for grounding, below) |

```bash
aim plan --stage A --roster budget --dry-run --pilot 1
aim collect --stage A --roster budget --pilot 1
```

- `--model <id>` (repeatable) on `aim collect` sends only those models from an approved dry run.
- **Model ids.** `id` is the project's label and stays unique; `api_model` is what the host is
  sent, so one model can run on two hosts (gpt-oss-20b on Groq and NVIDIA, Gemma 4 31B on NVIDIA
  and OpenRouter) as a check on whether the host changes the answers.
- **Rate limits.** Limits are per provider or per `rate_group` (OpenRouter `:free` models share
  `openrouter_free`). When a host reports a used-up daily or account quota, that group's remaining
  calls are left unsent and the run reports it; re-run the same `aim collect` command later and only
  the missing calls are sent. OpenRouter's free models allow 1,000 requests a day once $10 of credit
  has been bought; Groq and NVIDIA have per-model daily limits. NVIDIA's free tier queues requests,
  so single calls can take minutes.
- **Gemini.** Only models the account's free tier serves are listed; aliases that serve another
  model (`gemini-flash-latest`, `gemini-3.7-flash`, `gemini-3.5-flash`, ...) are left out so each
  answer has one model behind it. Grounding with Google Search returns `429 RESOURCE_EXHAUSTED`
  on the free tier, so Gemini is not in Stage C yet: enable billing on the Google project, send one
  grounded smoke request, then add `C` to those models' `stages` in `config/models.yaml`. Free-tier
  Gemini models often answer `503 high demand`; those calls are retried and, if still failing,
  left for the next run.
- **Spending cap.** `collection.budget_cap_usd_by_roster.budget` in `config/experiment.yaml`
  stops a stage's paid calls at A $8, B $5, C $10. Free models are priced at $0 and are never
  stopped by the cap; they are limited only by their hosts' quotas.
- **Reproducibility.** Free endpoints can change the model behind a name or serve a quantised build.
  `model_returned` and the raw response (including OpenRouter's upstream provider) are kept for
  every call. Free-tier prompts may be used by the host for training; these prompts contain nothing
  private.
- **Analysis.** Budget models are not OpenAI/Anthropic baseline models, so they are analysed by
  `aim analyze --cohort expanded`, which `aim refresh` runs; the dashboard then shows every budget
  model that has completed calls.

### Keys in a .env file

`aim` reads `.env` from the current folder and from the repo root (both are git-ignored) before
every command. Variables already set in the shell take precedence, blank values are skipped, and
`export KEY=...`, quotes and `# comments` are understood.

### Progress and live spend

Every long step shows a progress bar with elapsed time and ETA: `collect` (per call), `verify`
(per host), `parse`, `resolve`, `factors build`, `analyze`, `wrds pull`, and the step-by-step
`refresh` and `demo`. On a terminal the bar updates in place below the log lines; when output goes
to a file, a progress line is written every 30 s (`AIM_PROGRESS_EVERY`), and `AIM_PROGRESS=0`
turns the bars off. The ETA counts only calls actually sent, not ones already collected.

During `aim collect` the bar also shows spend as it happens: `spent` for this run, and `stage`
as the stage total so far next to the dry-run estimate and the cap. The same numbers go to
`data/processed/collect_live.json` after every call, so another terminal can watch them:

```bash
watch -n 2 cat data/processed/collect_live.json
```

### Cloud sessions with network secrets

In a Claude Code cloud environment, keys can be stored as network secrets that the proxy adds to
requests for each host, so no key is in the environment. The code still expects the variable to
be set, so give it a placeholder for the command, for example:

```bash
export AIM_OPENAI_API_KEY=proxy-injected AIM_DEEPSEEK_API_KEY=proxy-injected AIM_GROQ_API_KEY=proxy-injected AIM_OPENROUTER_API_KEY=proxy-injected AIM_NVIDIA_API_KEY=proxy-injected
```
