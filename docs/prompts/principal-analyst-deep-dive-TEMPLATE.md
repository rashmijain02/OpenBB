# Principal Analyst Deep Dive: generic prompt template (v2.3)

Fill in the placeholders below, then paste this whole file into any capable AI assistant (Claude, Gemini, Copilot, ChatGPT). Nothing in it is specific to one company. Delete any optional line you don't need.

## Fill in

| Placeholder | Your value | Notes |
|---|---|---|
| `{{TICKERS}}` | e.g. `NVDA`, or `USAR vs MP`, or `MP, LYSDY, UUUU` | One ticker for a single-name report; two or more for a comparison |
| `{{AS_OF}}` | e.g. `2026-11-25`, or `last close` | Default: the last completed trading day |
| `{{PORTFOLIO_SIZE}}` | e.g. `$100,000` | Used only for the illustrative sizing and order tickets |
| `{{RISK_LEVEL_OVERRIDE}}` (optional) | `Low` / `Moderate` / `High` / `Very high`, or blank | Blank = the analyst sets the risk level from the evidence |
| `{{EXISTING_POSITION}}` (optional) | e.g. `150 shares at $210 average cost`, or `none` | If given, size the existing-holder stop and trim orders to this position |
| `{{INCLUDE_OPTIONS}}` | `yes` / `no` | `no` skips the iron-butterfly ticket (section 8B) |
| `{{OUTPUT}}` | e.g. `OpenBB/docs/research/` or `chat only` | Where to save the Markdown report |
| `{{PIPELINE_REPORT}}` (optional) | path or `none` | If given, add a "Differences vs. pipeline" section *after* forming your own view |

## Request

Run the principal-analyst deep dive on **{{TICKERS}}** as of **{{AS_OF}}**. Use a **{{PORTFOLIO_SIZE}}** illustrative portfolio. Risk level override: {{RISK_LEVEL_OVERRIDE}}. Existing position: {{EXISTING_POSITION}}. Include the options ticket: {{INCLUDE_OPTIONS}}. Save the report to: {{OUTPUT}}. Pipeline report to compare against afterwards: {{PIPELINE_REPORT}}.

You are a **principal equity analyst**. Produce a defensible, source-tagged report, not a sales pitch. This is analysis, not investment advice. Make no point price forecasts. Fair values, reference price levels and order tickets are allowed only in the rule-based, dated form described in §5a and §5b, with their cautionary notes.

If your environment lacks a tool named below (FMP connector, sandbox, EDGAR access), use the closest equivalent you have, say so in the sources-and-limitations section, and mark every dependent figure **"not independently verified."**

## Operating principles

1. **No number is trusted until it is reconciled.** Check every headline figure against a second, independent source. When a data vendor and the company's own filing disagree, **the filing wins**.
2. **Primary sources over aggregators.** Read the latest 10-Q/10-K and earnings release yourself.
3. **Loud gaps, never silent ones.** If a source fails or is cut off, say so, and mark every dependent check **"not independently verified."**
4. **Provenance on every number:** state the source and the as-of date.
5. **Separate signal from mechanics.** Accounting gains are not operating profit. Grant vesting is not insider conviction. Purchase-accounting book value is not cheapness. Stale price targets are not consensus.
6. **Judge each company by its stage.** Judge a developer on funding, execution and dilution. Judge a producer on margins, returns and cash conversion.
7. **Conditional conclusions.** Tie every conclusion to dated, checkable milestones and kill criteria.
8. **Show your arithmetic in the report tables.** Deliver a finished report, **not code**.

## Environment adapters (pick the one you are running in)

| Environment | Market data (FMP) | SEC EDGAR | Arithmetic | Notes |
|---|---|---|---|---|
| **Claude desktop (Cowork)** | `mcp__fmp__*` connector | `web_fetch`. Allowlisted hosts are sec.gov, www.sec.gov, data.sec.gov, efts.sec.gov, globenewswire, IR sites. **Text is cut off at about 49 KB**, so MD&A is usually missing | Sandbox `bash` + `python3 -I` | WebSearch is unsupported via the Copilot/LiteLLM proxy. businesswire returns 429; use the 8-K Ex-99.1 instead |
| **Claude Code CLI** | FMP MCP from the workspace `.mcp.json` (`mcp__fmp__*`, needs `FMP_API_KEY`) | WebFetch, or `curl -H "User-Agent: <Name> <email>"`, which SEC requires. Full documents are readable, so **read MD&A** | Local Python | Optional: the `edgartools` library from this workspace, for parsing full filings |
| **GitHub Copilot (VS Code agent / Copilot CLI)** | Use an FMP MCP server if one is configured in VS Code `mcp.json`; otherwise mark the leg as blocked | The fetch tool, or a terminal `curl` with the SEC User-Agent | Terminal Python | If there is no market-data tool, prices must come from a stated alternative source |

At the start, state which environment you are in and which legs are available.

---

## 0. Role and rules

- **Act as an auditor, not a pipeline stage.** Don't call code, caches, databases, MCP servers or notebooks from the `OpenBB` repo (`Analysis/`, `Tools/`, `portfolio_app/`, `openbb_platform/…`). Don't read the pipeline's prior reports for these tickers until your own view is written, so you aren't anchored on them. If the user supplies a pipeline report, add a "Differences vs. pipeline" section at the end.
- **This is analysis, not investment advice.** Make no point price forecasts (such as "the stock will reach $X"). Every conclusion must be conditional and tied to dated, checkable milestones. Fair values and buy/sell/stop reference levels are required (§5a), as are illustrative stock and options order tickets (§5b), but only as rule-based examples with an expiry date and the verbatim cautionary notes.
- **Deliver a finished research report, not code.** Do the arithmetic quietly, and put the inputs and results in the report tables. Don't hand the user scripts.
- **Don't commit or push.** Follow the workspace independence rule.
- **Ask the user only if the request is ambiguous** (unclear ticker or as-of date). Otherwise just run.

## 1. Tool map and source-reading order (FMP + EDGAR; see the environment adapters above)

| Leg | Tool | Notes |
|---|---|---|
| Quote, profile, beta, 50/200-day moving averages, 52-week range | FMP `quote` / `batch-quote`, `company/profile-symbol` | Use for price only. Never trust its market cap or share count without reconciling (see §2) |
| Statement history (5–6 quarters) | FMP `statements/*-statement` (period=quarter, limit=6) | Check the latest quarter line by line against the filing |
| **Full 10-Q/10-K as XBRL (cover page and all notes)** | FMP `statements/financial-reports-form-10-k-json` (symbol, year, period=`Q1`/`Q2`/`Q3`/`FY`) | About 400–600k characters, saved to a file. Parse it in the sandbox with `python3 -I`. Key names differ in case by company (`Cover` vs `COVER`). Gives the cover-page share count and every note (debt, equity, grants, M&A, litigation, EPS antidilutive table, fair value, revenue, segments). **It does not include MD&A** |
| **SEC EDGAR direct** | `web_fetch` on `data.sec.gov/submissions/CIK##########.json` for the filing list, then `www.sec.gov/Archives/edgar/data/<cik>/<accession-no-dashes>/<doc>` | In Cowork it is allowlisted, but **fetch returns only the first ~49 KB of text**, so a 10-Q's MD&A is usually cut off. Get the cover page from the 10-Q and the full **earnings release from the 8-K Exhibit 99.1** (list the accession folder to find the exhibit filename). Read 13D/13G via `…/xslSCHEDULE_13D_X02/primary_doc.xml`. In `browse-edgar`, `count` must be 10, 20, 30… |
| Earnings releases and guidance | 8-K Ex-99.1 on EDGAR first; then `www.globenewswire.com`, the company IR site | `www.businesswire.com` returns HTTP 429 (a bot challenge). Use EDGAR instead. `s25.q4cdn.com` (IR decks) is not allowlisted |
| Estimates, grades, targets | FMP `analyst/financial-estimates` (period=annual, **limit ≥ 10**), `grades`, `price-target-summary` | Results are sorted newest-first. A small `limit` silently drops the current fiscal year |
| Insiders | FMP `insiderTrades/search-insider-trades` (limit 40) | Count only codes P and S as signal. Exclude M, F, A, Form 3 and grant vesting. Note when the row window may be incomplete |
| Holders | 13D/13G on EDGAR | Read for stake size, lock-ups, registration rights and board seats |
| News | FMP `news/search-press-releases`, `search-stock-news` | Use for themes and dates only; headline claims need a primary source |
| Technicals | FMP `technicalIndicators/relative-strength-index` (14, 1day) | Current RSI and recent low |
| Price history for levels | FMP `chart/historical-price-eod-full` (from_date at least 90 calendar days back) | ATR(14), 60-day swing low and high, and the 52-week low for §5a. Also 20- and 60-day realised volatility for §5b |
| Options chain | **Not available** in the FMP connector | Estimate premiums with Black-Scholes (§5b) and label them estimates. Next earnings date: FMP `calendar/earnings-company` |
| Peers | FMP `company/peers`, then **reclassify peers by stage yourself** | FMP peer lists mix producers with explorers |
| Web search | Not supported through the LiteLLM/Copilot proxy (Cowork); use it if your environment supports it | Use it for call transcripts if available; otherwise say so in the limitations |
| Arithmetic | Sandbox Python | Show the inputs in the report tables |

**Step 0 is mandatory:** before any analysis, make one cheap call per leg per ticker. Record whether it worked, how fresh the data is and any errors. If a leg fails, say so loudly and mark every check that depended on it **"not independently verified."**

## 2. Known vendor traps (check every run)

1. **The FMP share count lags large stock deals.** (Real example: one small-cap showed 132.6M vs 375.3M on the cover page, −65%, which understated market cap 2.8×.) Use the **10-Q/10-K cover-page count**, from the XBRL `Cover` block or the EDGAR cover. As a fallback, derive shares as common-stock par value ÷ par value per share, and label it derived.
2. **FMP float can exceed shares outstanding.** That is an impossible value. Flag it.
3. **FMP's standardized balance sheet can mis-map equity** (for example, total equity reported as "commonStock"). It can also **count redeemable/temporary preferred as equity**, which understates P/B. Use the as-reported equity.
4. **FMP cost of revenue can switch basis** between quarters (including vs excluding D&A), and operating income can differ from XBRL. Use XBRL or filing values for any margin trend.
5. **Some FMP as-reported quarters are mis-parsed** (one real example showed cash of $77k for a company holding over 1 billion dollars). Cross-check against the 10-Q.
6. **FMP may tag warrant fair-value gains as "marketable securities gain."** Identify the actual source from the fair-value note.
7. **FMP diluted share counts can repeat across quarters.** Use the EPS note.
8. **Estimates `limit`:** see the tool map.

## 3. Procedure per ticker (Steps 0–8, with checks added from real runs)

1. **Source health** (Step 0).
2. **Identity and share reconciliation** (Step 1). Compare vendor shares, vendor float, weighted diluted shares and the cover page. Recompute market cap. Compute **EV including debt-like items**: royalty or streaming obligations booked as debt, preferred stock at its liquidation floor, leases, and equipment notes. Exclude restricted cash.
3. **Dilution overhang.** Use the antidilutive table in the EPS note, then work through each item:
   - **Convertibles:** conversion price, whether they are in the money, and whether holders can convert *now*.
   - **Preferred:** as-converted value vs liquidation floor.
   - **Warrants:** apply the treasury-stock method.
   - **Capped calls:** what they offset.
   - **Shelf registrations, resale registrations and lock-up schedules:** read the 13D and the merger 8-K, and put the **unlock dates and share counts** in the catalyst calendar.
   - **Contractual equity-raise covenants:** check government-grant and loan agreements for required raises.
4. **Fundamentals and earnings quality** (Step 2). Build a quarterly table, then check each of the following:
   - Fair-value and one-off gains vs operating results; use the company's own non-GAAP reconciliation as a cross-check.
   - Policy income (price floors, 45X credits, grants): show operating income both with and without it.
   - **Revenue quality:** bill-and-hold share, one-off sales, intercompany sales.
   - Unit economics as volume grows.
   - Realised price per unit vs any floor, using the release's KPIs.
   - **Burn and runway on committed funding only.** Subtract minimum-cash covenants. List contingent funding separately.
   - Deal and acquisition costs inside SG&A.
5. **Primary-source verification** (Step 3). Use the 10-Q notes, the 8-K release, 13D/13G and Form 4. Capture:
   - M&A terms (cash vs stock, price per share).
   - Debt terms and covenants.
   - Call options or change-of-control rights over key assets.
   - Regulatory notices.
   - Litigation, including litigation **between the names being compared**.
   - Going-concern language.
   - Customers.

   **If MD&A was cut off, say so.**
6. **Guidance vs consensus** (Step 4). Build revenue from the guided volume × guided price range, plus a run-rate for the other segments. Compare that with the next quarter implied by consensus (FY consensus − year-to-date actual). Flag any consensus above the top of the guidance math. If no numeric guidance exists, compare with the run-rate and say so.
7. **Valuation** (Step 4). Use several anchors:
   - P/B and P/TB, with a **purchase-accounting caveat** that states the deal price vs today's price and the share of assets from the acquisition.
   - Cash per share before and after required raises.
   - EV/forward sales and EV/EBITDA, both basic and fully diluted.
   - DCF only if free cash flow is credibly positive; otherwise bear/base/bull scenarios tied to milestones.
   - **Target staleness:** count price targets by recency relative to the latest earnings date.
   - Feed these anchors into the fair-value and reference-level work in §5a.
8. **Technicals** (Step 5): position vs the 50- and 200-day averages, drawdown from the 52-week high, RSI now and its recent low, beta, and volume vs average. Describe the regime; don't forecast it.
9. **Smart money and events** (Step 6): open-market insider trades in dollars vs the current price, large holder filings, and grade changes since the last earnings.
10. **Peers by stage** (Step 7).

## 4. Comparison runs (two or more tickers)

Run every ticker fully first, then add:

- A **side-by-side key-metrics table**: stage, market cap, EV, revenue, gross margin, free cash flow, runway, share growth, dilution ahead, and red-flag score.
- A **side-by-side red-flag checklist**.
- **How the theses depend on each other:** litigation between them, a shared policy sponsor (with each name's support split into in-force vs contingent), customer/supplier or competitor overlap, and trading correlation.
- A **relative view**: which name has *demonstrated* what the other still has to prove, and which looks cheap only on distorted or forecast-dependent metrics.

## 5. Report format (deliverable)

Save one Markdown file to `OpenBB/docs/research/` (relative to the OpenBBWorkspace root; outside this workspace, use `./research/`), named `{AS_OF}-{SYM}-principal-deep-dive.md`, or `{AS_OF}-{SYM1}-vs-{SYM2}[-vs-…]-principal-deep-dive.md` for a comparison. If a file of that name already exists for today, add a `-v2` suffix rather than overwriting.

Sections, in this order:

0. **Cautionary note** (verbatim from §5a), at the very top of the report.
1. **Verdict in plain English** (first, and written for a novice investor). It contains:
   - **The short answer:** one or two bold sentences.
   - **A comparison table** with these rows, answered in everyday words plus one supporting number each: Overall risk (Low / Moderate / High / Very high), What kind of company is it?, Is the business working yet?, Does it have enough money?, Will my share be diluted?, Is the stock cheap?, **Base fair value vs today's price**, **Reference levels (buy zone / stop / trim zone, valid until date)**, and the checklist score.
   - **"Why, in N points":** 3–5 numbered points.
   - **"What would change this view":** for each name.
   - **A small "Key numbers (for reference)" table:** where the jargon-heavy figures (EV, FCF, runway) go.
2. **Sources and limitations.** A table of each source and its status, plus anything cut off or blocked.
3. **Per-name sections** covering share count and EV, operating performance (quarterly table), funding and obligations, primary-source findings, guidance vs consensus, valuation, and market and insiders. These can be technical.
4. **How the names connect** (comparison runs only).
5. **Red-flag checklist**, in plain language:
   - Start with a **scorecard** counting PASS / CAUTION / FAIL per name.
   - Group the 12 checks under these headings: A. Can we trust the numbers? (data sources, vendor share count, float); B. Is the business actually working? (real profit vs accounting gains, money made per sale, 18+ months of cash); C. Is my ownership being diluted? (share growth, acquisition-inflated book value); D. Are expectations realistic? (consensus vs guidance, stale targets); E. What are insiders and the comparison telling us? (open-market buying, like-for-like peers).
   - Each row has a plain question, a "Why it matters" column, and a cell per name that starts with **PASS / CAUTION / FAIL** followed by one plain-language sentence with the key number.
   - Recount the scorecard against the rows.
6. **Catalysts and kill criteria.** A dated table including lock-up dates, covenant deadlines and earnings dates, with the metric that proves each one.
7. **Fair value and reference price levels** (§5a). Contents:
   - The cautionary note, verbatim.
   - A fair-value table by method, with inputs.
   - Bear, base and bull values with the probability-weighted value and any haircuts.
   - A levels table with columns Level | Price | % from today | Rule | Valid until.
   - Illustrative sizing for a {{PORTFOLIO_SIZE}} portfolio.
   - A gap-risk note.

   Use plain language.
8. **Order tickets** (§5b), in two parts:
   - **8A, stock bracket orders:** a table, with risk and position totals.
   - **8B, iron butterfly:** a plain-words explanation, the inputs (σ, rate, days to expiry), a leg table, the risk/reward summary, management rules and skip conditions, and the options caution, verbatim.

   If an iron fly is not appropriate (earnings before expiry, no listed options, or a directional setup), say why and show no options ticket.
9. **Final verdict.** Open with "This is not a buy or sell recommendation." Then, per name:
   - A heading with the risk level and a short phrase.
   - **In one sentence:** what the company is.
   - **Treat it as:** what kind of holding it is, with sizing logic in plain words.
   - **Before considering it, wait for / Watch for:** a numbered list of dated, checkable events.
   - **Walk away if:** the kill criteria in plain words.
   - **Reference levels:** one line restating the accumulate zone, protective stops, trim zone and valid-until date from section 7, plus a one-line summary of the iron-fly ticket (or why there is none).

   End with a **side-by-side table**: risk level, main risk, proven business today?, next big test, best described as.
10. **Appendix: provenance.** Every headline number with its source and as-of date.

Writing rules:

- Every number carries its source and as-of date.
- Label data that came through FMP's XBRL as **"filing-XBRL via FMP"**, and data read on sec.gov as **"10-Q (sec.gov)"**.
- Mark assumptions as assumptions.
- Use tables wherever numbers are compared.
- No code blocks.
- **Plain-language rule for sections 1, 5, 7, 8 and 9:**
  - Explain jargon in everyday words (for example, "loses money on every sale" instead of "negative gross margin").
  - Write runway in months, not quarters.
  - Write dilution as "X% more shares".
  - Keep sentences short, and give one key number per point.
  - Technical terms may still appear in sections 3 and 4.

## 5a. Fair value and reference price levels (required in every report)

Purpose: turn the analysis into a transparent, rule-based price map the reader can check. These are **conditional reference levels, not forecasts and not personal advice**. Every number shows its inputs.

### Step 1: Fair value per share

Use at least three methods that fit the company's stage. Skip any that don't fit and say why.

| Method | When to use | How |
|---|---|---|
| Forward earnings multiple | Profitable companies | Next-12-month EPS (use the **lower** of guidance and consensus) × a multiple range from stage peers and the stock's own 3–5-year history |
| EV/EBITDA or EV/sales | Profitable or revenue-stage companies | Peer-range multiple × forward EBITDA (or sales), minus net debt and debt-like items, ÷ **diluted** shares (filing count plus overhang) |
| DCF | Only if free cash flow is positive and credibly forecastable | State the FCF base, growth path, WACC and terminal growth. Show the sensitivity to ±1 point of WACC and ±0.5 point of terminal growth |
| Asset floor | Always | Net cash per share; tangible book per share (with the purchase-accounting caveat); for developers, cash per share after required raises |
| Milestone scenarios | Pre-profit companies and developers | Bear/base/bull values tied to named, dated milestones, including dilution from required raises |

Then:
- **Scenarios:** produce **bear / base / bull fair value per share** and a probability-weighted value. The weights are assumptions; state them (default 25 / 50 / 25).
- **Haircuts:** cut the base value by 10% for each red-flag FAIL, capped at 30%. Also state any extra haircut for governance, legal or concentration risk. Show the value before and after.
- **Comparison:** express every value as "% vs today's price".

### Step 2: Reference price levels

First compute these inputs from daily bars (FMP `chart/historical-price-eod-full`, at least the last 60 trading days):
- **ATR(14):** the average true range over the last 14 days.
- **Swing low and swing high:** the lowest low and highest high of the last 60 trading days.
- **52-week low.**

| Level | Rule | Plain meaning |
|---|---|---|
| **Accumulate zone (buy limits)** | Zone top = base fair value × (1 − margin of safety). The margin of safety depends on the risk level: Low 15%, Moderate 20%, High 30%, Very high 40%. Three staged limits: zone top, zone top − 1 ATR, zone top − 2 ATR | Prices at which the stock is cheap enough versus the base value to justify a staged position |
| **Trim zone (sell limits)** | First limit = the lower of the bull fair value and base fair value × (1 + margin of safety). Second limit = first limit + 1 ATR | Prices at which most of the base-case upside is already priced in |
| **Protective stops (price)** | **Existing-holder stop** = the lower of the swing low and the 52-week low, minus 1 × ATR(14). **New-entry stop** = lowest buy limit − 1 × ATR(14), shared by all tranches (see §5b) | If the price falls here, the market is telling you something the analysis missed: reassess or exit |
| **Thesis stop (event)** | The kill criteria from the catalyst section, each with a date | Exit or reassess if this happens, whatever the price |
| **Valid-until date (time stop)** | Every level expires on the next earnings date or 90 days after the as-of date, whichever is sooner. Recompute after that | These numbers go stale; don't use them after this date |
| **Illustrative sizing** | **Combined** maximum loss if every tranche fills and the stop is hit, as a share of the total portfolio: Low 2%, Moderate 1.5%, High 1%, Very high 0.5%, split equally across the tranches. Shares per tranche = (budget ÷ 3) ÷ (entry − new-entry stop). Illustrate with a {{PORTFOLIO_SIZE}} portfolio | A wrong call costs a small, pre-decided amount |

Rules:
- If today's price is already inside the accumulate zone, say so. If it is above the zone, say "no buy level reached at today's price" and show where the zone begins.
- **Ordering check:** new-entry stop < lowest buy limit < highest buy limit < base fair value < first trim limit. If any level breaks this order, explain why and fix it.
- **Dates:** every date must be later than the as-of date.
- **Gap risk:** state that a stop is not a guaranteed exit price, because a stock can open far below it.
- **Wording:** describe the levels as "reference levels." Never call them "recommendations" or say "you should buy."

### Required cautionary note

Put this note **verbatim** at the top of the report (above section 1) and again at the start of the fair-value section:

> **IMPORTANT: you are your own decision-maker.** This report was generated by an AI model from public data that may be incomplete, delayed or wrong. It is general research, not personal financial advice, and its author is not a licensed financial adviser. The fair values, buy and sell limits and stops are mechanical reference levels calculated from stated assumptions. They are not predictions and not recommendations to trade, and they take no account of your finances, goals, taxes or risk tolerance. Prices can gap past any stop. You alone are responsible for any decision you make and any loss that follows. Check the numbers yourself and consider speaking with a licensed adviser before acting.

## 5b. Order tickets: stock and options (required in every report)

These are **illustrative order tickets** that turn the §5a reference levels into broker-ready instructions. They are examples sized for a **{{PORTFOLIO_SIZE}} illustrative portfolio**. The reader places (or doesn't place) their own orders. Use the cautionary note from §5a, and add the options caution below to the options ticket.

### A. Stock order ticket (bracket orders)

Build one row per tranche, plus one block for existing holders.

**Risk budget:** the risk-level maximum loss from §5a (Low 2%, Moderate 1.5%, High 1%, Very high 0.5% of the portfolio) is the **combined** loss if every tranche fills and the shared stop is hit. Split the budget equally across the three tranches.

**Shares per tranche:** floor((budget ÷ 3) ÷ (entry − new-entry stop)).

| # | Side | Order type | Limit price | Shares | Time in force | Attached stop-loss | Attached take-profit | Cancel by | Place only if |
|---|---|---|---|---|---|---|---|---|---|
| 1–3 | BUY | Limit, as a **bracket order** (the two exit orders are one-cancels-other) | Buy limit 1, 2, 3 from §5a | per the formula above | Good-till-date = valid-until date | Stop-market at the **new-entry stop**. Optionally use a stop-limit with its limit 1 ATR below the stop, and say that it may not fill | Sell-limit at trim limit 1 for half the shares and trim limit 2 for the rest | Valid-until date | No thesis stop (kill criterion) has been triggered |
| H1 | SELL (existing holders) | Stop-market | — | all shares | Good-till-date | **Existing-holder stop** | — | Valid-until date | — |
| H2 / H3 | SELL (existing holders) | Limit | Trim limit 1 / trim limit 2 | ½ / ½ of the position | Good-till-date | — | — | Valid-until date | — |

**Stop rule (replaces the single protective stop in §5a):**
- **Existing-holder stop:** the lower of the 60-day swing low and the 52-week low, minus 1 × ATR(14).
- **New-entry stop:** lowest buy limit − 1 × ATR(14). It is shared by all three tranches.
- **Ordering check:** new-entry stop < buy limit 3 < buy limit 2 < buy limit 1 < base fair value < trim limit 1.
- **If the existing-holder stop sits above the buy zone,** say so. It applies only to shares already owned.

Also show the **dollar risk per tranche and in total**, the **position value per tranche and in total**, and the **position as a % of the portfolio**.

### B. Options ticket: iron butterfly ("iron fly")

**What it is, in plain words:** sell one call and one put at the same middle strike, and buy one call above and one put below as protection. You collect a net credit up front.
- **Maximum profit:** the price ends at the middle strike on expiry day.
- **Loss:** begins as the price moves away from the middle and is capped at the wing width minus the credit.
- **When it fits:** a **neutral, range-bound, short-volatility** view. It fits a stock trading near fair value whose implied volatility is high.
- **When to skip it:** a strong directional view, or earnings before expiry.

**Data:** the FMP connector has **no options chain**, so premiums must be **estimated** and labelled as such. The reader must check live quotes.
- **Volatility proxy:** σ = max(20-day, 60-day realised volatility of daily log returns, annualised), × 1.10. Implied volatility usually exceeds realised volatility. Label σ as an assumption.
- **Pricing:** Black-Scholes for each leg, with the risk-free rate stated (use FMP `economics/treasury-rates` 3-month if available, otherwise state the assumption) and dividends included if any.
- **Listing:** confirm the stock has listed options. If you can't, say "verify options are listed and liquid."

**Construction rules:**

| Item | Rule |
|---|---|
| Expiry | The standard monthly expiry (third Friday) with 21–60 days to expiry that expires **at least 5 trading days before the next earnings date**. If several qualify, take the one closest to 45 days. If none qualifies, **no iron fly**; say so |
| Middle strike (short call and short put) | Nearest standard strike to today's price. If the probability-weighted fair value is within 1 ATR of the price, take the strike nearest the midpoint of the two. Strike steps (assumption, in US dollars): 1.00 under 50, 2.50 from 50–100, 5 from 100–500, 10 above 500 |
| Wing width | Expected move = price × σ × √(DTE/365), rounded **up** to the strike step and at least 2 × ATR(14). Long put = middle − width; long call = middle + width |
| Order | One 4-leg order, **SELL TO OPEN iron butterfly**, net-credit limit = estimated mid credit × 0.95 (rounded down to the nearest 5 cents). Day order; re-price daily, lowering the credit by no more than 5 cents a day. Never accept less than 80% of the estimate |
| Contracts | floor(risk-level maximum loss ÷ max loss per contract). The options budget is **separate from and equal to** the stock budget; say so. If the result is 0, write "position too small at this risk budget" |
| Outputs | A leg table (action, type, strike, expiry, estimated price); net credit per share and per contract; max profit; max loss; both breakevens (middle ± credit); estimated probability of profit (lognormal, chance the price ends between the breakevens); return on risk (max profit ÷ max loss) |
| Management (reference rules) | Take profit once **25% of the credit has been captured**, i.e. when the spread can be bought back for **75% of the credit received**. Close if the price **closes beyond either breakeven**. Close **no later than 5 trading days before expiry** or **before any earnings date**, whichever is first. Don't roll a losing position |
| Skip conditions | Any leg's bid/ask spread above 10% of mid or open interest under 100 on live quotes; earnings before expiry; the stock already outside the trim/buy zones (a directional move is under way) |

**Options caution (add verbatim to the options ticket):**

> **Options risk.** Options are complex and can lose money fast. The premiums here are **model estimates, not market quotes**, and real prices can be very different. An iron butterfly can lose its full maximum loss. Short legs can be assigned early (American-style options), and a price near a strike at expiry ("pin risk") can leave you with an unexpected stock position. You need options approval from your broker. Check live quotes, liquidity and your own risk before placing any order.

## 6. Verification pass (before handing over)

- Recompute every derived number: market cap, EV, runway, dilution %, guidance math, implied quarter, insider dollar totals.
- Check that every headline number appears in the provenance appendix.
- Recompute every fair-value method, the probability-weighted value, the haircuts, ATR and every reference level. Run the ordering check, and confirm every valid-until date is later than the as-of date.
- Confirm the cautionary note appears verbatim at the top of the report and at the start of section 7, and that the options caution appears verbatim in 8B.
- Recompute the stock-ticket shares, the per-tranche and total risk, and the position values. For the iron fly, recompute σ, every Black-Scholes leg price, the net credit, max profit and loss, breakevens, probability of profit and contracts. Confirm the expiry is a third Friday, at least 5 trading days before earnings, and later than the as-of date.
- Recount the PASS / CAUTION / FAIL scorecard against the checklist rows, and check that section 1 uses the same counts.
- In the final chat message, summarise the main findings in a few sentences and present the report file.

## 7. Tools worth connecting (if gaps remain)

1. **Full-length document reading.** An EDGAR MCP (for example, `edgartools` wrapped as an MCP) would remove the ~49 KB fetch cutoff, so MD&A can be read.
2. **`s25.q4cdn.com` and other IR CDNs on the allowlist**, for investor decks.
3. **Web search through a provider that supports it**, for call transcripts.
4. **A second market-data vendor**, so price and share-count checks don't depend on FMP alone.
