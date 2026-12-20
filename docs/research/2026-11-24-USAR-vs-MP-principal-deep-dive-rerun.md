# USAR vs MP: principal-analyst deep dive (independent auditor rerun)

As of 2026-11-24 close (FMP quote timestamp 2026-11-24 21:00 UTC). Prompt: `docs/prompts/principal-analyst-single-name-deep-dive.claude.md`. Run by Claude as an independent second opinion. It does not use OpenBB pipeline code, caches or outputs. The earlier same-day auditor report was not read until this view was written (see the last section). All derived numbers come from `calc/2026-11-24-USAR-MP-rerun-calc.py` (output in `calc/2026-11-24-USAR-MP-rerun-calc.out.txt`). Amounts are USD millions unless noted. This is analysis, not investment advice, and contains no price predictions.

> **Auditor limitations**
> - **SEC EDGAR blocked.** `web_fetch` to `data.sec.gov` failed with "not on the network allowlist. Allowed: none". The filing leg is the Q3-2026 10-Q as XBRL through FMP `financial-reports-form-10-k-json` (period=Q3). It is labelled **filing-XBRL via FMP** throughout. That payload includes the cover page and all note text, but **not MD&A**, so management's liquidity discussion and outlook were **not reviewed**.
> - **Earnings releases and IR sites blocked** (`investors.mpmaterials.com`, globenewswire). Only FMP press-release headlines and first lines were available. **Guidance was not read.**
> - **WebSearch is not supported** through the LiteLLM/Copilot proxy (HTTP 400). Earnings-call transcripts, 13D/G text and policy news were not read. News themes come from FMP headlines only.
> - **Guidance not read**, so the consensus check compares FY2026 consensus with the *run-rate*, not with guidance math. (Process note: FMP `financial-estimates` sorts newest first, so `limit=4` silently dropped FY2026. The data was refetched with `limit=10`.)
> - Form 4 data comes from FMP `search-insider-trades` (40-row limit). 10b5-1 plan status is not shown.

---

## Part A: USAR (USA Rare Earth)

### A1. Source health (Step 0)

| Source | Status | Freshness | Notes |
|---|---|---|---|
| FMP quote/profile | OK | 2026-11-24 close | Market cap $886.0M is wrong (see A2) |
| FMP shares-float | OK, **stale/inconsistent** | dated 2026-11-24, cites Q3 10-Q | outstanding 132.6M < float 193.5M (impossible) |
| FMP statements (IS/BS/CF) | OK | Q3-26 (filed 2026-11-12) | standardized BS mis-maps equity ("commonStock" = total equity) |
| FMP as-reported XBRL | OK | Q3-26 | Q1-26 rows mis-parsed (cash $77k, assets $18.6M); not used |
| Filing-XBRL via FMP (10-Q JSON) | OK | 10-Q Q3-26, cover dated 2026-11-06 | notes readable; MD&A absent |
| FMP estimates / targets / grades | OK | FY26–FY30 | FY26 needs `limit` ≥ 6 |
| FMP insider, news, press releases | OK | to 2026-11-24 | headlines only |
| SEC EDGAR, IR sites, WebSearch | **BLOCKED** | n/a | see limitations box |

### A2. Identity and share-count reconciliation (Step 1)

| Source | Shares (M) | As of | vs filing |
|---|---|---|---|
| (a) FMP profile/float "outstanding" | 132.6 | 2026-11-24 | **−64.7%** |
| (b) FMP float | 193.5 | 2026-11-24 | float > vendor outstanding: **impossible value** |
| (c) Q3 weighted diluted (XBRL) | 286.3 | Q3-26 avg | lags the 126.8M Serra Verde issuance on 2026-09-03 |
| (d) **10-Q cover, dei:EntityCommonStockSharesOutstanding** | **375.32** | 2026-11-06 | filing |
| cross-check: equity note / par-derived | 375.08 / 380.0 | 2026-09-30 | ok |

The filing figure wins. The vendor understates the share count by 65%, so its market cap is too low by 2.83×.

| Recomputed | Value | Inputs |
|---|---|---|
| Market cap | **2,507.1** | 6.68 × 375.32 |
| EV | **2,115.4** | 2,507.1 − 1,090.9 cash + 325.0 US DFC loan (principal) + 362.2 royalty obligation (5.25% perpetual, booked as debt) + 0.8 finance leases + 11.1 Series A preferred (liquidation value) |
| Excluded from EV, noted | — | 72.7 restricted cash (escrow for Blacksburg SC); 227.3 warrant liabilities (non-cash; see overhang) |

**Dilution overhang (filing-XBRL):** 17.6M Department of Commerce warrants at $17.17 (out of the money); about 2.4M Series A warrants at $7.00 (near the money); 2.5M shares from preferred conversion; about 2.0M shares for Carester (€11.7M equity leg, at today's price). Listed instruments total 24.5M shares (6.5%). **The larger overhang is contractual.** The CHIPS Funding Agreements *require* USAR to raise $375M plus "the total cash acquisition costs for the acquisition of Serra Verde" by 2027-03-31, and $875M more by 2027-12-31. Up to $300M of that may be convertible notes. Assuming the Serra Verde cash cost equals the $300M cash consideration (my assumption), the total is ≥ $1.55B. At $6.68 that is about 232M new shares, or **62% of the current count** (about 50% if the $300M is excluded). There is also an obligation to set up a $250M revolver by 2027-06-30 and to fund its cash collateral with equity.

### A3. Key metrics, quarterly (FMP standardized; Q3-26 checked line by line against XBRL)

| | Q2-25 | Q3-25 | Q4-25 | Q1-26 | Q2-26 | Q3-26 |
|---|---|---|---|---|---|---|
| Revenue | 0.0 | 0.0 | 1.6 | 5.7 | 5.8 | 3.0 |
| Gross profit | −0.3 | −0.3 | −0.8 | −2.0 | −4.1 | −19.9 |
| Gross margin | n/m | n/m | −47% | −35% | −70% | −662% (−83% ex $17.4M inventory charge) |
| R&D | 2.6 | 4.5 | 7.2 | 14.2 | 10.8 | 16.5 |
| SG&A | 6.0 | 11.1 | 18.2 | 20.4 | 31.5 | 103.7 (incl. 69.2 acquisition costs) |
| Operating income | −8.8 | −15.9 | −26.1 | −36.7 | −46.3 | −141.4 |
| Net income (reported) | −142.5 | −156.7 | −50.2 | −67.0 | −10.3 | **+11.7** |
| NI ex all non-operating items | −8.6 | −15.5 | −25.7 | −35.0 | −44.2 | −136.3 |
| Operating cash flow | −7.9 | −2.8 | −27.9 | −18.5 | −56.9 | −143.7 |
| Capex | −3.2 | −7.1 | −24.0 | −38.6 | −69.7 | −82.5 |
| Free cash flow | −11.2 | −10.0 | −51.9 | −57.1 | −126.6 | −226.2 |
| Cash (unrestricted) | 121.8 | 257.6 | 359.9 | 1,749.6 | 1,594.4 | 1,090.9 |
| Debt (filing basis) | 1.4 | 1.3 | 3.0 | 1.3 | 13.5 | 667.8 (DFC 305.6 + royalty 362.2) |
| Diluted wtd shares (M) | 92.8 | 102.6 | 148.1 | 218.0 | 230.1 | 286.3 |

### A4. Fundamentals and earnings quality (Step 2)

- **Earnings quality: fails.** Q3 net income of +$11.7M comes entirely from $136.6M of warrant fair-value gains: $120.6M on the Government Grant warrants and $16.0M on the Series A warrants. These gains arose *because the share price fell*. FMP tags the gains as "marketable securities gain", which is misleading. Q3 operating loss was −$141.4M, or −$72.2M excluding acquisition costs, which is 47× revenue. Diluted EPS was −$0.02.
- **Unit economics: worsening.** Gross margin has been negative in every quarter with revenue, and the Q3 margin was worse even before the inventory charge. Serra Verde made **no revenue** in the 28 days it was consolidated, and it lost $14.4M (pro-forma note). Pro-forma 9M-26 revenue is only $15.1M against $14.5M reported, so the "production phase" mine sold almost nothing before the acquisition. The press release of 2026-11-09 says commercial MREC shipments began in October and first sales in November. That is not verified against a filing.
- **Burn and runway:** FCF went from −57 to −127 to −226 per quarter (Q3 −157 excluding deal costs). Unrestricted cash of $1,090.9M gives **4.8–8.6 quarters** (4.7–8.4 after the $32.1M Carester cash leg). **Committed undrawn funding is zero:** the $277M DFA (no disbursement approved yet), the $1.3B LGA (no draws), and the undrawn $240M of the $565M DFC facility are all milestone-contingent. The DFA also has minimum-liquidity covenants and clawbacks.
- **Dilution trajectory:** share count went 148.1M (12/31/25) → 375.1M (9/30/26), up 153% YTD and about 241% YoY (9/30/25 count derived from par). The named steps reconcile to within 0.4M: PIPE 69.8M at about $21.49 (Jan), earnouts 10.1M (Q2), Department of Commerce 16.1M (Jun), TMRC 3.8M (Aug), Serra Verde 126.8M at $17.85 (Sep). Weighted shares rose 3.07× in five quarters.
- **Distortions:** purchase accounting dominates the balance sheet. Mineral interests of $3,464.5M (49.8% of total assets) and a $1,045M deferred tax liability were booked at the $17.85 deal price, which is 62.6% above today's price. Another $930.8M "deferred arrangement costs" asset is the capitalized fair value of the shares and warrants handed to the Department of Commerce to *access* funding that has not been disbursed.

### A5. Primary-source verification (Step 3; filing-XBRL via FMP, MD&A not reviewed)

- **Serra Verde (closed 2026-09-03):** total consideration $2,573.9M, consisting of $300.0M cash, 126,849,307 shares at $17.85 ($2,264.3M) and $9.6M rollover RSUs. Debt assumed was $667.7M (DFC loan plus royalty).
- **US DFC loan:** $325.0M outstanding at SOFR + 4.0%, 15-year term, amortization starting 37 months after first disbursement. Secured by a first lien on 100% of Middlebury (the Serra Verde holding company). Customary covenants.
- **Call option:** "upon the occurrence of specified triggering events, US SIIE has the right… to acquire all of the equity interests of Middlebury… at fair market value". US SIIE is the government-backed offtake vehicle. **USAR's core upstream asset can be called away.** Triggers were not disclosed in the XBRL text reviewed.
- **Brazil environmental notices:** the company assumed notices that allege "operation of facilities without the required environmental licenses, suppression of vegetation in protected areas, and unauthorized effluent discharges". No liability has been accrued.
- **Litigation: MP Materials v. USAR** (Texas Business Court, filed 2026-05-22). The claims are trade-secret misappropriation, breach of contract and tortious interference. MP seeks an injunction. USAR disputes the claims.
- **CHIPS DFA/LGA:** $277M direct funding plus $1.30B loan guarantee. Both are contingent and nothing has been received. Equity-raise covenants and a five-year ban on buybacks and dividends apply. The 16.1M Department of Commerce shares are locked up until 2027-06-03.
- **Going-concern language:** none found in the note text. The liquidity MD&A was not reviewed.
- **Holders:** Denham Mining GP filed a Form 3 as a >10% owner on 2026-09-03 (46.8M shares, from the Serra Verde deal). The 13D/G text was not read.

### A6. Valuation (Step 4)

| Anchor | Value | Comment |
|---|---|---|
| P/B | 0.52× (BVPS 12.84) | **Not cheapness.** Book was reset by purchase accounting at $17.85 |
| P/TB | 0.56×; 0.71× excluding deferred arrangement costs | same caveat |
| Cash/share | $2.91 = 43.5% of price | before ≥ $1.55B of required equity raises |
| EV / FY27 consensus sales ($533.5M, 6 analysts) | 3.97× | consensus is 28× annualized 9M-26 revenue. Treat it as an unanchored forecast |
| EV / annualized 9M revenue | 109× | |
| DCF | not run | FCF negative and not credibly forecastable |
| Consensus vs run-rate | FY26 cons. $57.0M (5 analysts; 50.8–62.9) − 9M $14.5M = **implied Q4 $42.4M (36.3–48.4) = 14× Q3** | **Likely unreachable.** MREC sales only began in November, and the 4,000 tpa run-rate is targeted for Q2-27. Guidance was not read, so this is a run-rate test, not a guidance test |

**Scenarios (milestone-keyed, no point estimate).** *Bear:* the Q1-27 raise happens near today's price, so the share count goes above 600M, and Serra Verde ramp slips past Q2-27. *Base:* the raise is part convertible, DFA disbursements start, and the run-rate of about 4,000 tpa TREO is reached in 2027. *Bull:* DFA/LGA funds flow, and the raise is done at a higher price after shipments are proven.

**Targets:** 0 in the last month, 1 in the last quarter (avg $21), 12 in the last year (avg $33.25). They are **stale**: they predate the Q3 print and the stock's 60% fall since September. William Blair downgraded to Market Perform on 2026-11-16, after earnings. Cantor maintained Overweight on 2026-11-10.

### A7. Technicals (Step 5)

Price $6.68. It is 39.8% below the 50-day ($11.10) and 62.3% below the 200-day ($17.73). The 52-week range is $6.18–$32.80, so the stock is 79.6% off its high and 8.1% above its low. RSI(14) is 34.8; the recent low was 19.5 on 2026-10-14. Beta is 2.82. Volume is 1.03× average. **Regime:** a persistent downtrend with oversold momentum readings and very high volatility.

### A8. Smart money, events, sentiment (Step 6)

- **Insiders (signal):** director Michael Blitzer bought **450,000 shares (about $3.0M) on the open market on 2026-11-17/18** at an average of $6.66, which is at today's price. **Mechanics, excluded:** RSU vesting and tax withholding (CFO and directors on 2026-11-09), CEO RSU awards, and Form 3s. The former CEO sold 88,391 shares at $13.75 ($1.2M) on 2026-10-02, after exercising awards on her departure.
- **Events:** first Serra Verde MREC sales to US SIIE (November); yttrium oxide samples; Blacksburg SC groundbreaking (2026-09-09); CEO transition completed (2026-10-01). A Zacks headline mentions "price floors and cash limits" on the offtake. That claim was **not verified**, since the terms are not in the XBRL notes reviewed.
- **Sentiment:** the stock fell 23% in one week (Zacks headline). Headlines focus on funding and the production ramp.

### A9. Peer-relative (Step 7)

FMP's peer list (ALOY, CRML, EMAT, IMC, REA, TREO) is entirely exploration- or development-stage. USAR does not belong there anymore: it now owns an operating (just ramping) mine, a UK metals and alloys business (LCM), and magnet plants under construction. **Stage:** early-revenue, development-to-production. The closest stage peer is Energy Fuels (UUUU, market cap $1.36B, also a REE separation developer). MP and Lynas are producers at scale and are not stage peers. Within its true group, USAR has the most cash ($1.09B) but also the largest required forward raise, and it is the most dependent on government milestones.

---

## Part B: MP (MP Materials)

### B1. Source health (Step 0)

As for USAR, the FMP legs are OK and EDGAR, IR and WebSearch are blocked. FMP vendor share and float data **agree with the filing**. Vendor quirks: (i) FMP balance-sheet equity of $2,363.7M includes the $413.6M DoW preferred, which the filing classifies as **temporary equity**; (ii) FMP shows identical diluted weighted shares (199.23M) for Q4-25 and Q1-26, which is probably a copy error since the 10-Q states diluted equals basic in loss quarters.

### B2. Share count and EV (Step 1)

| Source | Shares (M) | As of |
|---|---|---|
| FMP outstanding | 178.27 | 2026-11-24 |
| FMP float | 144.40 (81.0%) | 2026-11-24 |
| Q3 weighted diluted | 178.50 | Q3-26 |
| **10-Q cover** | **178.27** | 2026-10-30 |

Variance 0.0%. No float anomaly. Market cap **$6,401.6M** (35.91 × 178.27).

| EV basis | Value | Inputs |
|---|---|---|
| Book EV | **6,542.4** | 6,401.6 − 1,337.9 cash+STI + 862.8 2030 converts + 150.0 Samarium loan (DoW) + 30.3 equipment notes + 435.6 preferred liquidation floor |
| Fully diluted (if-converted) EV | 7,291 | 235.26M FD shares × 35.91 − 1,337.9 + 150.0 + 30.3 |

**Overhang:** the 10-Q lists 66.36M antidilutive potential shares (**37% of basic**): 39.68M from the 2030 notes (conversion price $21.74, **in the money**; the stock-price condition was met, so they are **convertible at holders' option during Q4-26**), 13.32M from preferred (conversion price $30.03; as-converted value $478M exceeds the $435.6M floor), 11.20M from the DoW warrant (strike $30.03; 1.83M shares under the treasury method), and 2.15M RSUs/PSUs. Capped calls (34.4M shares, $21.74–$31.06) are worth about $321M, about 8.9M shares, at today's price.

### B3. Key metrics, quarterly (FMP standardized; Q3-26 checked against XBRL)

| | Q2-25 | Q3-25 | Q4-25 | Q1-26 | Q2-26 | Q3-26 |
|---|---|---|---|---|---|---|
| Revenue | 57.4 | 53.6 | 52.7 | 90.6 | 108.5 | 147.7 |
| Gross margin excl. D&A (XBRL) | n/c | n/c | n/c | 18.1% | 33.4% | 42.0% |
| PPA (price-floor) income (XBRL) | — | — | n/a | 42.3 | 17.6 | 8.1 |
| R&D / adv. projects | 2.5 | 19.0 | 2.2 | 1.9 | 1.3 | 1.9 |
| SG&A | 27.4 | 28.4 | 32.1 | 33.6 | 35.2 | 38.0 |
| Operating income | −43.9 | −65.6 | −2.6 | −24.1 (XBRL) | −32.0 (XBRL) | −22.1 |
| Op. income excl. PPA | | | | −66.4 | −49.6 | −30.2 |
| Net income | −30.9 | −41.8 | +9.4 | −8.0 | −20.3 | −20.7 |
| Operating cash flow | −3.7 | −42.0 | −46.9 | −1.9 | +6.8 | −12.7 |
| Capex | −29.0 | −50.5 | −62.4 | −77.4 | −230.3 | −112.5 |
| Free cash flow | −32.7 | −92.5 | −109.3 | −79.3 | −223.5 | −125.2 |
| Cash + ST investments | 753.7 | 1,940.4 | 1,830.3 | 1,739.2 | 1,452.6 | 1,337.9 |
| Debt (vendor) | 916.8 | 1,034.9 | 1,043.1 | 1,048.0 | 934.6 | 936.3 |
| Wtd shares (M) | 163.8 | 175.0 | 199.2* | 199.2* | 178.2 | 178.5 |

\* suspected vendor error, see B1. FMP's standardized cost of revenue switches basis between quarters: Q1-26 is 106.4 (including D&A) against an XBRL cost excluding D&A of 74.2. FMP's Q1/Q2-26 operating income (−18.2 / −14.7) also differs from XBRL. XBRL is used for Q1–Q3-26. Margins before 2026 are not comparable (n/c).

### B4. Fundamentals and earnings quality (Step 2)

- **Earnings quality:** there are no fair-value gains, and losses are reported straight. The result does include **policy income**: PPA (price-floor) income was 42.3 → 17.6 → 8.1 in Q1–Q3 (68.0 for 9M), and 45X credits reduced Q3 costs by $9.0M. Excluding PPA, operating loss narrowed from −66.4 to −49.6 to −30.2. Revenue quality is the issue. **$82.8M of $147.7M (56%) was bill-and-hold**, and $31.6M was a one-off bill-and-hold sale of mixed heavy rare earths to an aerospace/defense customer. Excluding that sale, Q3 revenue is $116.1M. The Adjusted EBITDA proxy (segment EBITDA minus corporate) is $41.1M.
- **Unit economics: improving.** Gross margin excluding D&A (XBRL) went from 18% to 33% to 42% as NdPr volume and price rose. Part of the Q3 step-up is the one-off sale.
- **Burn and runway:** FCF of −$428M over 9M-26, driven by capex (10X Facility, HREE). The credit agreement requires **≥ $500M of unrestricted cash and investments** until EBITDA reaches $400M or the quarter ending 2027-06-30, whichever comes first. Usable liquidity above that floor is $837.9M, about **5.9 quarters at the 9M-26 average burn** (3.7–10.6 over the range), or about 7.3 quarters including the $203M of committed undrawn revolver. Other funding is milestone-contingent: up to $53.5M of TSIF reimbursements, and the DoW $140M/yr EBITDA guarantee once the 10X Facility runs.
- **Dilution:** weighted shares +2.0% YoY and +9% over five quarters (July 2025 offering). The overhang above (37%) is the dilution risk, and the Q4-26 convertibility makes it live now.
- **Distortions:** none from M&A. The $176.8M PPA upfront asset is amortized through D&A ($10.8M in Q3).

### B5. Primary-source verification (Step 3; filing-XBRL via FMP)

- **DoW partnership (July 2025):** $400M Series A preferred (convertible at $30.03); warrant for 11.2M shares at $30.03; $150M Samarium loan at 5.38%, due 2037; **NdPr price floor of $110/kg** from Q4-25 through 2035 (MP pays the DoW 30% of any excess over $110 once 10X is at full capacity); DoW **guarantees at least $140M/yr EBITDA at the 10X Facility** and buys all its magnets.
- **10X Facility** (Northlake TX): construction began spring 2026. Q3 segment capex was $56.2M for Magnetics.
- **Covenants:** see B4. MP was in compliance at 9/30.
- **Customers:** an offtake agreement with "a leading U.S. technology and industrial company" (Q1-26) plus an Apple prepayment receivable of $8.0M. GM supply for magnetic precursors. China sales ceased in July 2025. The Shenghe offtake ended in January 2026.
- **Litigation:** a $45.3M construction arbitration award was paid in Q2. The suit against USAR is not mentioned in MP's contingencies note (MP is the plaintiff).
- **Going concern:** none.
- **Earnings release** (2026-11-05, headline only): "completed the GM qualification process, with saleable magnet deliveries and revenue beginning in the fourth quarter". **Guidance figures were not read.**

### B6. Valuation (Step 4)

| Anchor | Value | Comment |
|---|---|---|
| P/B (common equity $1,950.1M) | 3.28× | vendor P/B is understated because the preferred is counted as equity |
| P/TB excluding PPA asset | 3.61× | |
| Cash+STI/share | $7.51 = 20.9% of price | $500M of it is locked by covenant |
| EV / FY27 sales ($693.5M, 10 analysts) | 9.4× | consensus is +17% vs Q3 annualized, +49% vs Q3 annualized excluding the one-off |
| EV / FY27 EBITDA ($297.9M) | 22.0× (24.5× fully diluted) | |
| DCF | not run | FCF negative through the capex cycle; a scenario frame is more honest |
| Consensus vs run-rate | FY26 cons. $464.8M (9 analysts; 460.4–471.7) − 9M $346.8M = **implied Q4 $118.0M (113.7–124.9)**, which is −20% vs Q3 and +1.7% vs Q3 excluding the one-off | **Reachable on run-rate** if non-one-off sales hold and GM magnet revenue starts. Guidance was not read |

**Scenarios.** *Bear:* NdPr below the floor for longer (the PPA limits the downside but does not change magnet economics), 10X delayed, and convert holders convert in Q4-26 for shares. *Base:* GM magnet revenue starts in Q4-26, 10X builds to schedule, and the leverage covenant is met in 2027. *Bull:* NdPr well above $110 plus the 10X EBITDA guarantee are realized, giving a step-up in FCF.

**Targets:** 1 in the last month ($51), 8 in the last year (avg $76.94, more than 2× the price). **Stale.** Grades after earnings (Barclays, Canaccord on 2026-11-09) were maintained.

### B7. Technicals (Step 5)

Price $35.91. It is 14.2% below the 50-day ($41.86) and 32.2% below the 200-day ($52.98). The 52-week range is $31.90–$76.80, so the stock is 53.2% off its high and 12.6% above its low. RSI is 43.7; the recent low was 27.7 on 2026-11-05 (earnings day). Beta is 2.11. Volume is 1.00× average. **Regime:** a downtrend that is stabilizing; momentum has recovered from oversold.

### B8. Smart money, events, sentiment (Step 6)

- **Insiders (signal):** a cluster of open-market buys from 2026-11-10 to 11-17: the CFO (4 buys), the COO ($1.2M) and director Weisenburger (55,000 shares at $36). Total 98,603 shares, **$3.57M**, at an average of $36.24, about the current price. The COO also bought $1.5M at $54–57 in May and June. **Against that:** CEO Litinsky sold at least 605,011 shares (**about $40.4M**, average $66.71) between May 12 and June 3 in the rows visible. That is about 5% of his indirect holding. Whether the sales were under a 10b5-1 plan is unknown.
- **Events:** Q3 print (2026-11-05); GM magnet qualification; the 2030 notes are convertible in Q4-26. The sector has been trading as a high-beta basket (headlines of 2026-11-20, 11-23 and 11-24).

### B9. Peer-relative (Step 7)

The vendor list is wrong for MP (it returned development and exploration names). The true stage peer is **Lynas** (LYSDY, market cap about $8.7B; also an integrated producer at scale outside China). MP is the only scaled US mine-to-magnet producer. Among producers it carries an unusual mix: policy backstops (price floor, EBITDA guarantee) together with a negative-FCF build-out.

---

## Part C: Comparison

### C1. Stage and key metrics

| | USAR | MP |
|---|---|---|
| Stage | Early-revenue developer; acquisition-built; policy-contingent | Producer at scale, building downstream; policy-backstopped |
| Market cap (filing shares) | 2,507 | 6,402 |
| EV (book) | 2,115 | 6,542 |
| Q3-26 revenue | 3.0 | 147.7 (116.1 excl. one-off) |
| Q3-26 gross margin | −662% (−83% excl. charge) | 42% (excl. D&A) |
| FY26 consensus implied Q4 | $42.4M = 14× Q3 | $118.0M = 0.8× Q3 |
| Q3-26 FCF | −226.2 | −125.2 |
| Liquidity | 1,090.9 cash; 0 committed undrawn | 1,337.9 (500 covenant floor) + 203 revolver |
| Runway | 4.8–8.6 qtrs | about 5.9 qtrs above covenant (7.3 with revolver) |
| Share growth YoY | +241% | +2% |
| Contractual / potential dilution | ≥ $1.55B required equity raises (about 62% at today's price) | 37% potential shares; converts live in Q4-26 |
| P/B | 0.52× (purchase-accounting reset) | 3.28× |
| Vendor share-count error | −65% | 0% |
| Insider open-market (Nov-26) | +$3.0M (1 director) | +$3.6M (CFO, COO, director); CEO −$40M in May–Jun |

### C2. Side-by-side red-flag checklist

| Check | USAR | MP |
|---|---|---|
| All primary sources healthy and current? | **No.** EDGAR/IR/WebSearch blocked; FMP float stale | **No.** Same blocked legs; FMP data consistent |
| Vendor shares within ±10% of cover page? | **No** (−64.7%) | Yes (0.0%) |
| Float ≤ outstanding, free float ≤ 100%? | **No** (vendor float 193.5M > 132.6M outstanding; 146%) | Yes (81%) |
| Reported profit free of FV/one-off gains? | **No** (Q3 +$11.7M = $136.6M warrant gains) | Yes for FV gains; but 56% of revenue is bill-and-hold and includes a $31.6M one-off |
| Gross margin positive or improving? | **No** | Yes (18% → 42%, excl. D&A, XBRL) |
| Runway > 6 qtrs on committed funding only? | **No** (4.8 qtrs at the high burn; nothing committed undrawn) | **Borderline** (5.9 qtrs above covenant; 7.3 with revolver) |
| Share growth < 20% YoY? | **No** (+241%) | Yes (+2%); overhang 37% |
| FY consensus reachable (run-rate; guidance not read)? | **No (likely):** implied Q4 is 14× Q3 | Yes: implied Q4 is about Q3 excluding the one-off |
| Book value not reset by acquisition accounting? | **No** (Serra Verde at $17.85; 50% of assets) | Yes |
| Most price targets dated after latest earnings? | **No** (0 in last month) | **No** (1 of 8) |
| Insider activity open-market, not grant mechanics? | Yes (director $3.0M buy) | Yes (cluster of buys), offset by earlier CEO sales |
| Peers compared at the same stage? | Yes (reclassified) | Yes (reclassified) |

### C3. How the two theses depend on each other

1. **They are direct litigants.** MP's trade-secret suit against USAR's magnet operations (filed 2026-05-22) puts injunction risk on USAR's downstream ramp and legal cost on both. A ruling is a binary event for USAR and minor for MP.
2. **They share one policy sponsor, through different instruments.** MP's support from the Department of War (formerly DoD) is largely **in force and paying** (PPA income, preferred, loan, EBITDA guarantee). USAR's support from the Department of Commerce is **contingent** and comes with equity-raise covenants. A shift in Washington's priorities would hit USAR's undisbursed funding first. It would hit MP's contracts later, if at all.
3. **They are competing magnet makers** in a small US market. MP has GM and Apple. USAR's customers are unnamed in the 10-Q, and four customers made up 88% of Q3 revenue. Heavy rare earths (Dy/Tb) are a possible point of complementarity: Serra Verde supplies heavy-RE carbonate and MP is extending HREE separation. **No commercial relationship between the two appears in either filing reviewed.**
4. **They are correlated on price.** Both trade as a high-beta basket, falling and rising together on sector days. Their technical regimes and target staleness move together.

### C4. Synthesis (one screen)

**USAR:** *an early-revenue, acquisition-built, policy-contingent rare-earth developer.* Its value depends on (a) Serra Verde reaching about 4,000 tpa TREO by Q2-27 and (b) completing at least $675M of equity or converts by 2027-03-31 without losing CHIPS eligibility. **Bull** (each point tied to a number): $1.09B cash = 43% of market cap; an operating heavy-RE mine with an offtake (first sales November 2026); a director bought $3.0M at today's price; the $1.58B in government programmes would transform funding if disbursed. **Bear:** the vendor market cap is understated 2.8×, so screens look cheap when the stock is not; FY26 consensus implies a Q4 of 14× Q3, so cuts are likely; Q3 "profit" is warrant fair-value gains; gross margin −83% even excluding the charge; share count +241% YoY with about 50–62% more required at today's price; P/B 0.52× is a purchase-accounting artifact; the core asset is subject to a call option and Brazilian environmental notices; MP's injunction suit. **Kill criteria:** missing the 3/31/27 raise or a breach of the CHIPS agreements; the ramp slipping past Q2-27; a triggering event under the US SIIE call option; license suspension at Pela Ema; an injunction on magnet operations; cash below about $500M with no committed funding. **Posture:** treat it as a high-beta, financing-dependent option. Size it so that a 50%+ dilutive raise is survivable. Stage any entries *after* the Q1-27 raise terms are known and after the first quarter of Serra Verde revenue is reported in a 10-Q.

**MP:** *an at-scale, policy-backstopped producer moving downstream.* Its operations are improving (gross margin 42%, revenue +176% YoY), but the build-out costs about $125–225M of FCF a quarter, and a 37% equity overhang can convert now. **Bull:** the $110/kg NdPr floor to 2035; the $140M/yr 10X EBITDA guarantee; GM magnet revenue from Q4-26; insiders buying at about $36. **Bear:** 56% bill-and-hold revenue and a $31.6M one-off flatter Q3; EV/FY27 EBITDA is 22× on consensus; a $500M cash covenant locks liquidity; the CEO sold about $40M near $67. **Kill criteria:** amendment or non-performance of the DoW agreements; a 10X delay past the DoW schedule; FCF burn above $150M/qtr into the 2027 leverage-covenant test; the Q4-26 GM magnet revenue not appearing in the Q4 10-K. **Posture:** treat it as a policy-anchored producer whose risk is in execution and valuation, not survival. Stage entries on (1) Q4-26 magnet revenue appearing in the 10-K and (2) how the 2030 converts are resolved (cash vs shares).

**Relative:** MP has the stronger and more verifiable position on every red-flag line except valuation multiple. USAR's apparent cheapness (P/B, EV/FY27 sales 4.0× vs 9.4×) rests on purchase-accounting book value and an FY27 revenue consensus 28× its current run-rate.

---

## Differences vs. pipeline

No OpenBB pipeline report was supplied for this run, so no comparison was made.

## Differences vs. earlier same-day auditor run

I compared against `2026-11-24-USAR-vs-MP-principal-deep-dive.md` only after this report was finished. The main methodological change: this rerun found that FMP's `financial-reports-form-10-k-json` (period=Q3) returns the **full 10-Q XBRL, including the cover page and all note text**. Several items the earlier run marked NOT VERIFIED are now filing-verified, and some of them change the picture.

| Item | Earlier run | This rerun | Effect |
|---|---|---|---|
| USAR share count | ≈380M, derived from par (cover not read) | **375.32M from the cover page** (2026-11-06) | Market cap 2,538 → 2,507; EV 2,130 → 2,115. Conclusion unchanged |
| USAR Q3 fair-value gain | "$136.6M, most likely warrants or earnouts" | **Gov't warrants 120.6 + Series A 16.0** | Confirmed. Earnouts were already settled in Q2 |
| USAR Serra Verde terms | about $2.5–2.8B, about 140M shares at $17.69 (unverified) | **$2,573.9M; 126.85M shares at $17.85; $300M cash** | Purchase-accounting reset price is $17.85 |
| USAR SG&A deal costs | "likely inflated, NOT VERIFIED" | **$69.2M acquisition costs in Q3** | Op loss ex-costs −72.2 |
| **USAR CHIPS equity-raise covenants** | not found; government money treated as unverified upside | **≥ $1.55B equity (up to $300M converts) required by 2027-03-31 and 2027-12-31**; DFA/LGA undisbursed | **Material.** The earlier kill criterion "another equity raise before Q2-27" is *contractually certain*. Dilution risk is now quantified at about 50–62% at today's price |
| **USAR call option, Brazil notices, MP lawsuit** | not mentioned | US SIIE can call Middlebury (Serra Verde) at FMV on triggers; licensing and effluent violation notices; MP's trade-secret suit | **New risk lines**, and a direct USAR–MP link |
| USAR runway | 4.8–8.6 qtrs, "borderline / unverified" | Same range; **committed undrawn funding = 0** (filing-verified) | Borderline → **No** |
| USAR FY26 consensus | implied Q4 14× Q3, "likely unreachable" | Same (after correcting my own `limit` error) | Agree |
| MP EV | 6,414 (debt and preferred at carrying value) | **6,542** (principal, preferred liquidation floor $435.6M, equipment notes); FD EV 7,291 | Small |
| MP overhang | [BK, not verified] | **66.36M potential shares (37%)**; 2030 notes **convertible in Q4-26**; capped call to $31.06 | Now verified and time-bound |
| MP runway | 6.0–16.9 qtrs, "Yes" | Same gross; but **≥ $500M minimum-cash covenant** until Q2-27/EBITDA trigger → 5.9 qtrs usable (7.3 with revolver) | Yes → **Borderline** |
| MP revenue quality | not flagged | **56% bill-and-hold; $31.6M one-off heavy-RE sale** in Q3 | New caveat on the Q3 margin step-up |
| MP CEO sales | about $14.3M at $66–71 | **about $40.4M (605k shares) in the same visible rows** | The earlier figure understates the sales. Recomputed in calc |
| MP posture | "the one to own on fundamentals" | Policy-anchored producer; staged on Q4 magnet revenue and convert resolution | Wording only. This rerun avoids an ownership recommendation |

Where the runs agree: vendor share count for USAR is wrong by about 65%, USAR's Q3 profit is a fair-value artifact, USAR's P/B is a purchase-accounting artifact, MP's unit economics are improving, both sets of targets are stale, and both insider clusters are real open-market buys.

---

## Provenance appendix

| Headline number | Value | Source | As of |
|---|---|---|---|
| USAR price | 6.68 | FMP quote | 2026-11-24 close |
| USAR cover shares | 375,319,930 | 10-Q Q3-26 cover, filing-XBRL via FMP | 2026-11-06 |
| USAR vendor shares / float | 132.6M / 193.5M | FMP shares-float | 2026-11-24 |
| USAR cash / restricted | 1,090.9 / 72.7 | 10-Q balance sheet and cash reconciliation (XBRL) | 2026-09-30 |
| USAR DFC loan / royalty | 325.0 principal (305.6 carrying) / 362.2 | 10-Q Debt note (XBRL) | 2026-09-30 |
| USAR Q3 warrant FV gains | 120.6 + 16.0 | 10-Q Fair Value note (XBRL) | Q3-26 |
| USAR acquisition costs | 69.2 Q3 / 79.5 9M | 10-Q M&A note (XBRL) | Q3-26 |
| USAR Serra Verde terms | $2,573.9M; 126.85M shares at $17.85 | 10-Q M&A note (XBRL) | 2026-09-03 |
| USAR CHIPS equity covenants | $375M + SV cash costs by 3/31/27; $875M by 12/31/27 | 10-Q Government Grants note (XBRL) | 2026-09-30 |
| USAR mineral interests / deferred arrangement costs | 3,464.5 / 930.8 | FMP as-reported balance (XBRL) | 2026-09-30 |
| USAR quarterly IS/CF lines | see A3 | FMP standardized statements | Q2-25 to Q3-26 |
| USAR FY26 / FY27 consensus revenue | 57.0 (5) / 533.5 (6) | FMP financial-estimates annual (limit 10) | 2026-11-24 |
| MP PPA income Q1/Q2/Q3, XBRL op income | 42.3 / 17.6 / 8.1; −24.1 / −32.0 / −22.1 | FMP as-reported-income-statements (XBRL) | Q1–Q3-26 |
| USAR targets / grades | 0 last month; WB downgrade 11-16 | FMP price-target-summary, grades | 2026-11-24 |
| USAR insider buys | 450k sh, $3.0M | FMP search-insider-trades (Form 4) | 2026-11-17/18 |
| USAR technicals | SMA50 11.10, SMA200 17.73, RSI 34.8 | FMP quote, RSI(14) daily | 2026-11-24 |
| MP price | 35.91 | FMP quote | 2026-11-24 close |
| MP cover shares | 178,267,976 | 10-Q Q3-26 cover (XBRL) | 2026-10-30 |
| MP cash + STI | 1,337.9 | 10-Q cash note (XBRL) | 2026-09-30 |
| MP debt principal | 862.8 converts; 150.0 Samarium; 30.3 equipment | 10-Q Debt and Fair Value notes (XBRL) | 2026-09-30 |
| MP preferred liquidation floor | 435.6 | 10-Q Redeemable Preferred note (XBRL) | 2026-09-30 |
| MP potential shares | 66.36M | 10-Q EPS note (XBRL) | Q3-26 |
| MP bill-and-hold / one-off | 82.8 / 31.6 | 10-Q Revenue note (XBRL) | Q3-26 |
| MP segment EBITDA / corporate | 53.2 / −11.3 | 10-Q Segment note (XBRL) | Q3-26 |
| MP covenant / revolver | ≥ $500M cash; $203M available | 10-Q Debt note (XBRL) | 2026-09-30 |
| MP PPA / 10X guarantee | $110/kg floor; $140M EBITDA | 10-Q PPA and Business notes (XBRL) | 2026-09-30 |
| MP quarterly IS/CF lines | see B3 | FMP standardized statements | Q2-25 to Q3-26 |
| MP FY26 / FY27 consensus | rev 464.8 (9) / rev 693.5, EBITDA 297.9 (10) | FMP financial-estimates annual (limit 10) | 2026-11-24 |
| MP targets | 1 last month ($51); 8 last year (avg $76.94) | FMP price-target-summary | 2026-11-24 |
| MP insider buys / CEO sales | $3.57M / about $40.4M | FMP search-insider-trades (Form 4) | Nov-26 / May–Jun-26 |
| MP technicals | SMA50 41.86, SMA200 52.98, RSI 43.7 | FMP quote, RSI(14) daily | 2026-11-24 |
| Peer quotes | LYSDY, UUUU, CRML, ALOY, IMC | FMP batch-quote | 2026-11-24 |
| All derived values | — | `calc/2026-11-24-USAR-MP-rerun-calc.py` | rerunnable |
