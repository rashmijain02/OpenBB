# USAR vs MP: Principal-Analyst Deep Dive (independent auditor run)

**As of:** close 2026-11-24 · **Run by:** Claude (Opus 5.5), Cowork desktop
**Method:** `docs/prompts/principal-analyst-single-name-deep-dive.md` run through
`…deep-dive.claude.md`. No OpenBB pipeline code, caches or outputs were used.
**Arithmetic:** `docs/research/calc/2026-11-24-USAR-MP-calc.py` (output in `.out.txt`).
This is analysis, not investment advice. It contains no price predictions.

> **Auditor limitations (read first).**
> 1. **EDGAR was blocked.** The sandbox's egress allowlist is empty, so `sec.gov` and `data.sec.gov` were unreachable. No 10-Q, 8-K, 13D or Form 4 was *read directly*. The "filing leg" here is the company's own XBRL as parsed by FMP (`as-reported-*`), plus FMP's filing index. Every check that needs prose from a filing (cover page, MD&A liquidity, covenants, guidance tables) is marked **NOT VERIFIED**.
> 2. **WebSearch is unsupported** through the LiteLLM/Copilot proxy, so there are no earnings-call transcripts and no IR decks.
> 3. Some context, such as MP's 2025 DoD/Apple deal terms, comes from my own background knowledge. It is labeled **[BK, not verified this run]**.

---

## Step 0: Source health

| Source / endpoint | USAR | MP | Freshness | Notes |
|---|---|---|---|---|
| FMP quote / profile | OK | OK | 2026-11-24 close | |
| FMP shares-float | **Faulty** | OK | 2026-11-24 | USAR: float 193.5M > outstanding 132.6M (free float 145.9%) |
| FMP income / BS / CF (standardized) | OK, with mapping issues | OK, with mapping issues | Q3-26 10-Q (USAR filed 11-12, MP 11-06) | MP: COGS basis switches between quarters (D&A in for Q1, out for Q3). MP op. income for Q1/Q2 differs from XBRL |
| FMP as-reported (XBRL) | Partial | OK | Q3-26 | USAR Q1-26 XBRL mis-parsed (cash $77k, assets $18.6M). **Cover-page share count not exposed** |
| FMP estimates / earnings calendar | OK | OK | 11-20 / 11-24 | The two FMP endpoints disagree on MP's Q4 estimate (128.3M vs 118.0M implied) |
| FMP grades / price targets | OK | OK | 11-16 / 11-09 | Target dates not itemized; summary counts only |
| FMP insider (Form 4 parsed) | OK | OK | 11-18 / 11-17 | |
| FMP press releases / news | OK (snippets only) | OK (snippets only) | 11-24 | Full release text not available |
| SEC EDGAR direct | **BLOCKED** | **BLOCKED** | — | `cowork-egress-blocked` |
| WebSearch | **UNSUPPORTED** | **UNSUPPORTED** | — | proxy 400 |

Steps not run, or only partly run, because their only source failed: the cover-page share count (both names), guidance tables, covenants, going-concern language, and 13D/G contents (both).

---

# Part A: USAR (USA Rare Earth)

## A1. Share-count reconciliation (the crux)

| Source | Shares | As-of | vs. derived filing count |
|---|---|---|---|
| (a) FMP profile/quote (implied mkt cap ÷ price) | 132.6M | 2026-11-24 | **−65% (vendor understates 2.86×)** |
| (b) FMP float | 193.5M "float" vs. 132.6M outstanding | 2026-11-24 | Impossible: float > outstanding |
| (c) Q3-26 weighted basic / diluted (XBRL) | 284.9M / 286.3M | Q3 avg | Below period-end, because the Serra Verde shares were issued 2026-09-03 |
| (d) **Period-end count derived from XBRL**: common stock at par $38,000 ÷ $0.0001 par | **≈380M** (±5M rounding) | 2026-09-30 | Derived. The cover page was NOT read |

Cross-check of method (d): it gives 150M / 220M / 240M at Q4-25 / Q1-26 / Q2-26, against weighted counts of 148M / 218M / 230M. That is consistent. Par is $0.0001 (from Form 4 security titles).

**Recomputed:** market cap = $6.68 × 380.0M = **$2,538M**, against the vendor's **$886M**.
**EV** = 2,538.4 + notes 305.6 + royalty obligations 362.2 + leases 3.3 + 12% PIK preferred 11.1 − cash 1,090.9 = **$2,130M**.
Restricted cash (~$72.7M, the gap between the cash-flow statement's 1,163.6 and the balance sheet's 1,090.9) is excluded.

**Dilution overhang:** warrant liability of $227.3M (count not available), unvested RSUs (new CEO grants of 0.71M units in Sep–Oct), two S-3 shelves filed 2026-09-04 and effective 09-15, a 424B3 on 09-17, and a 13D holder (Denham Mining, 46.8M shares) whose shares came from the deal. NOT VERIFIED: share count on the cover page and the number of warrants outstanding.

## A2. Fundamentals and earnings quality ($M)

| | Q2-25 | Q3-25 | Q4-25 | Q1-26 | Q2-26 | Q3-26 |
|---|---|---|---|---|---|---|
| Revenue | 0 | 0 | 1.6 | 5.7 | 5.8 | **3.0** |
| Gross profit | −0.3 | −0.3 | −0.8 | −2.0 | −4.1 | **−19.9** |
| Gross margin | n/m | n/m | −47% | −35% | −70% | **−662%** |
| R&D | 2.6 | 4.5 | 7.2 | 14.2 | 10.8 | 16.5 |
| SG&A | 6.0 | 11.1 | 18.2 | 20.4 | 31.5 | **103.7** |
| Operating income | −8.8 | −15.9 | −26.1 | −36.7 | −46.3 | **−141.4** |
| Reported net income | −142.5 | −156.7 | −50.2 | −67.0 | −10.3 | **+11.7** |
| Operating cash flow | −7.9 | −2.8 | −27.9 | −18.5 | −56.9 | −143.7 |
| Capex | −3.2 | −7.1 | −24.0 | −38.6 | −69.7 | −82.5 |
| FCF | −11.2 | −10.0 | −51.9 | −57.1 | −126.6 | **−226.2** |
| Cash | 121.8 | 257.6 | 359.9 | 1,749.6 | 1,594.4 | 1,090.9 |
| Total debt (vendor) | 1.4 | 1.3 | 3.0 | 1.3 | 13.5 | 308.9 |
| Weighted diluted shares (M) | 92.8 | 102.6 | 148.1 | 218.0 | 230.1 | 286.3 |

Source: FMP standardized statements, cross-checked to XBRL for Q3-26.

- **Earnings quality: FAIL.** Q3's +$11.7M net income comes entirely from non-operating items. XBRL shows a $136.6M fair-value gain (`MarketableSecuritiesGainLoss`, most likely on warrants or earnouts) plus $11.4M of dividend income, against an operating loss of −$141.4M. On an operating basis Q3 lost 47× revenue (15.5× over 9M-26). FMP's adjusted EPS for Q3 is −$0.44, against GAAP diluted −$0.02.
- **Unit economics: FAIL.** Gross margin got worse as volume grew: −35% → −70% → −662%. Q3 includes newly consolidated Serra Verde costs before commercial sales started.
- **Distortions:** SG&A jumped to $103.7M in Q3, likely inflated by deal costs (NOT VERIFIED; the MD&A was not read). Purchase accounting created $3,464.5M of mineral interests, a $1,055.8M deferred tax liability, and PP&E of $745M (XBRL).
- **Burn and runway:** cash of $1,090.9M ÷ quarterly FCF burn of $126.6–226.2M gives **4.8–8.6 quarters** (8.0 on the 3-quarter average). That is on cash already held. **Committed vs. contingent: NOT VERIFIED.** Secondary sources mention $1.6B of Commerce Department funding (Motley Fool) and a $1.55B government-backed SPV. Per the 2026-08-24 press release, the SPV *buys Serra Verde's output*. It is not cash for USAR. Zacks (11-24) notes **cash-transfer limits** out of Brazil.
- **Dilution trajectory:** about 100M shares (Q2-25) → 150M (Q4-25, equity raises) → 220M (Q1-26, a ~$1.5B raise in the cash-flow statement) → 240M → **380M (Q3-26, Serra Verde stock deal)**. That is **+245% year over year**, and **4.1×** over five quarters (92.8M weighted at Q2-25 → 380M).

## A3. Primary-source items (from FMP press-release and filing index only)

- **M&A:** combination with Serra Verde (Brazil heavy-rare-earth producer) completed **2026-09-04** (PR). A secondary source (Seeking Alpha) puts the price at about $2.8B. My implied figure is ~140M new shares × $17.69 at close, about $2.5B, plus $191.2M of cash acquisitions in the Q3 cash-flow statement. The stock-vs-cash split and the exact shares issued are NOT VERIFIED (DEFM14A filed 2026-07-24, not read).
- **Operations (PR 2026-11-09):** commercial MREC shipments started in October and first sales in November. Ramping toward **~4,000 tpa TREO, targeted Q2 2027**. First yttrium-oxide samples shipped from Wheat Ridge. Blacksburg, SC metals/magnet plant broke ground 2026-09-09.
- **Governance:** CEO transition completed 2026-10-01 (Moraitis, from Serra Verde). Former CEO sold 88k shares at $13.75 (~$1.2M) on 10-02.
- **Holders:** SC 13D (2026-09-11, Denham), SC 13G (09-11 ×1, 11-10), and 13G/A (10-27). Contents not read.
- **Not reviewed:** MD&A liquidity, going-concern language, debt covenants, terms of the $305.6M notes, royalty terms, and warrant count.

## A4. Valuation

| Anchor | Value | Read |
|---|---|---|
| P/B (book $4,815M ÷ 380M = $12.67) | **0.53×** | **Not cheap.** Book was reset by purchase accounting at $17.69, which is **2.65×** today's price |
| P/TB ($11.70) | 0.57× | Same caveat. The $3.46B of mineral interests carry a $1.06B deferred tax liability |
| Cash per share | $2.87 = **43%** of price | Falls by ~$0.36–0.60 per quarter at the current burn |
| EV / FY26 sales (cons. $57.0M) | 37× | |
| EV / FY27 sales (cons. $533M, 6 analysts) | 4.0× | Depends on FY27 revenue rising about 9× |
| **Consensus vs. guidance** | FY26 consensus $57.0M (5 analysts, range 50.8–62.9) − 9M actual $14.5M = **implied Q4 $42.4M (36.3–48.4), 14× Q3** | **Likely unreachable.** At $30 / $60 / $100 per kg payable TREO, Q4 would need about 1,410 / 710 / 420 t, which is 5,660 / 2,830 / 1,700 tpa annualized. The guided 4,000 tpa run-rate is not due until Q2-27, and first sales only began in November. The guided price is NOT VERIFIED, so this is a sensitivity, not a verdict |
| DCF | **Not run** | FCF negative. Stage calls for scenarios (see A8) |
| Analyst targets | Consensus $33.33, median $39, range 21–40 (**5–6× price**). 12 targets in the last year, only 1 in the last quarter ($21) | **Stale.** Most predate the Serra Verde close, the Q3 miss (revenue $3.0M vs. $12.9M estimate) and the 11-16 downgrade |

## A5. Technicals (FMP, 2026-11-24)

Price $6.68. 50-day MA $11.10 (−40%), 200-day MA $17.73 (−62%). 52-week range $6.18–32.80, so **−80% from the high**. RSI(14) is 34.8. Recent lows were 19.5 (10-14) and 28.6 (11-18). Beta 2.82. Volume of 14.6M vs. a 14.2M average (1.03×).
**Regime:** an established downtrend with persistently oversold momentum and very high volatility. There is no confirmed reversal.

## A6. Smart money, events and sentiment

- **Insiders (signal only):** director **Michael Blitzer bought 450k shares on the open market** on 11-17/18 at about $6.66 (**$3.0M**), roughly at today's price. The rest of the last 90 days is RSU vesting, F-withholding, Form 3s and new-CEO grants, which are mechanics, not signal. One open-market sale: the former CEO, $1.2M at $13.75.
- **Analysts (12 months):** William Blair **downgraded to Market Perform on 2026-11-16**, citing feedstock (one week after earnings). Cantor maintained Overweight on 11-10. All other actions are pre-earnings maintains.
- **Themes:** feedstock and processing bottlenecks, funding and dilution, Brazil cash repatriation, and US–China rare-earth policy headlines (a Trump "catch China in 10 months" pledge and Trump–Xi talks). Upcoming: Q4/FY results ~**2027-03-29** (consensus revenue $40.9M), and the MREC ramp milestone **Q2 2027**.

## A7. Peers by stage

FMP's peer list mixes MP (a scaled producer), MTRN (a diversified specialty-materials company), and CRML, ALOY, EMAT, REA, TMC and NB (pre-revenue developers or explorers). **Reclassified:** USAR is an *early-production, integrated developer*. Upstream at Serra Verde has just started selling; downstream metal and magnets are pre-commercial.
- **Stage peers (developers, market cap):** CRML $473M, TMC $724M, EMAT $419M, NB $331M, ALOY $279M. USAR at $2.54B is the **largest** in the group by a wide margin, backed by about $1.1B of cash and a producing upstream asset.
- **Next stage up:** MP ($6.4B) and Lynas (LYSDY, about $8.7B quote-based; FMP's own key-metrics cap differs, probably AUD). USAR at 37× FY26 sales is far above MP's 13.8×.

---

# Part B: MP (MP Materials)

## B1. Share-count reconciliation

| Source | Shares | As-of | vs. weighted (XBRL) |
|---|---|---|---|
| (a) FMP profile (mkt cap ÷ price) | 178.27M | 2026-11-24 | −0.1% |
| (b) FMP float | 144.4M (81% free float) | 2026-11-24 | Plausible (CEO holds ~11.8M indirect) |
| (c) Q3-26 weighted basic/diluted (XBRL) | 178.50M | Q3 avg | — |
| (d) Par-implied *issued* ($19k ÷ $0.0001) | 190M, including treasury ($227M of treasury stock) | 2026-09-30 | Consistent |

**PASS** (within ±10%). Vendor anomaly: FMP shows Q4-25 and Q1-26 diluted shares of **199.2M** (identical in both quarters). XBRL Q1-26 diluted is **178.0M**. The filing wins.
**Market cap** $35.91 × 178.27M = **$6,402M**. **EV** = 6,401.6 + debt 936.3 (convertible notes) + preferred 413.6 (at carrying value) − cash & ST investments 1,337.9 = **$6,414M**.
**Overhang [BK, not verified this run]:** DoD convertible preferred (~$400M, conversion ~$30.03, which is in the money at $35.91), DoD warrants, and convertible notes. The XBRL preferred value of $413.6M is consistent with that.

## B2. Fundamentals and earnings quality ($M)

| | Q2-25 | Q3-25 | Q4-25 | Q1-26 | Q2-26 | Q3-26 |
|---|---|---|---|---|---|---|
| Revenue | 57.4 | 53.6 | 52.7 | 90.6 | 108.5 | **147.7** |
| GM excl. D&A (XBRL basis) | n/a | n/a | n/a | 18.1% | 33.4% | **42.0%** |
| GM incl. D&A | n/a | n/a | n/a | −17.4% | 0.8% | **17.5%** |
| Price-protection (DoD floor) income | — | — | n/a | 42.3 | 17.6 | 8.1 |
| Operating income (XBRL) | −43.9* | −65.6* | −2.6* | −24.1 | −32.0 | −22.1 |
| Op. income excl. price floor | | | | −66.4 | −49.6 | **−30.2** |
| Net income | −30.9 | −41.8 | +9.4 | −8.0 | −20.3 | −20.7 |
| OCF | −3.7 | −42.0 | −46.9 | −1.9 | +6.8 | −12.7 |
| Capex | −29.0 | −50.5 | −62.4 | −77.4 | −230.3 | −112.5 |
| FCF | −32.7 | −92.5 | −109.3 | −79.3 | −223.5 | −125.2 |
| Cash + ST investments | 753.7 | 1,940.4 | 1,830.3 | 1,739.2 | 1,452.6 | 1,337.9 |
| Debt | 916.8 | 1,034.9 | 1,043.1 | 1,048.0 | 934.6 | 936.3 |
| Weighted shares (M) | 163.8 | 174.1 | 177.7 | 178.0 | 178.4 | 178.5 |

\*FMP standardized values. FMP's Q1/Q2-26 operating income (−18.2 / −14.7) differs from XBRL (−24.1 / −32.0), and FMP's COGS basis is inconsistent. Earlier gross margins are therefore not comparable and are shown as n/a.

- **Earnings quality: mixed but improving.** The DoD price-floor income is real cash support, but it is policy-dependent and **shrinking** (42 → 18 → 8). Without it, operating loss narrowed from −66 to −30. Q3 adjusted EPS was +$0.04 against GAAP −$0.12. Start-up costs of $14.2M (magnet ramp) are a legitimate non-recurring item.
- **Unit economics: PASS.** Margin is improving with volume: gross margin excluding D&A rose from 18% to 33% to 42% while revenue grew 1.6× in two quarters.
- **Burn and runway:** cash of $1,337.9M ÷ FCF burn of $79–223M gives **6.0–16.9 quarters** (9.4 on the average). The burn is capex-driven (magnet plant and heavy rare-earth separation), and operating cash flow is near break-even. Committed funding: Apple prepayments are visible as $120.4M of deferred revenue. The DoD loan and Apple totals are [BK, not verified].
- **Dilution:** +2.5% year over year on weighted shares. Small buybacks continued.

## B3. Primary-source items

The Q3 release (2026-11-05, snippet) says: "completed the GM qualification process, with saleable magnet deliveries and revenue beginning in the fourth quarter." Guidance tables (NdPr volumes, magnet tonnage), covenants and convertible-note terms are **NOT VERIFIED** because EDGAR and IR were blocked.

## B4. Valuation

| Anchor | Value | Read |
|---|---|---|
| P/B (common equity ex-preferred, $10.94) | 3.28× | No purchase-accounting distortion. Book is mostly historical-cost PP&E |
| Cash per share | $7.51 = 21% of price | |
| EV / FY26 sales ($464.8M, 9 analysts) | 13.8× | |
| EV / FY27 sales ($693.5M) / FY27 EBITDA ($297.9M) | 9.2× / 21.5× | |
| **Consensus vs. run-rate** | FY26 $464.8M − 9M $346.8M = **implied Q4 $118.0M (113.7–124.9)**, which is −20% vs. Q3 | **Reachable** on run-rate. The calendar endpoint shows $128.3M, an FMP inconsistency |
| DCF | Not run | FCF negative through the build-out. FY28+ consensus (EPS $0.97 → $2.14 by FY30) is the bull path |
| Targets | Consensus $67.83, median $71.5 (**~1.9–2.0× price**). Last-year average $76.94 (8). Last month: 1 target ($51) | **Stale.** Most were set at $55–76, before the 47% drawdown. Needham resumed at Buy with a $48 target (11-18, per news) |

## B5. Technicals

Price $35.91. 50-day MA $41.86 (−14%), 200-day MA $52.98 (−32%). 52-week range $31.90–76.80 (**−53%**). RSI 43.7, with a recent low of 27.7 on earnings day (11-05). Beta 2.11. Volume 1.0× average.
**Regime:** downtrend, momentum recovering from oversold, high but not extreme volatility.

## B6. Smart money and sentiment

- **Insiders: cluster of open-market buys,** 11-10 to 11-17, at $34.86–37.30. Director Weisenburger $1.98M, COO Rosenthal $1.18M, CFO Corbett $0.42M, for a **total of $3.57M**, all near the 52-week low. This contrasts with CEO Litinsky's indirect sales of ~$14.3M at $66–71 in May and June 2026 (shown in the FMP sample; possibly a 10b5-1 plan, NOT VERIFIED).
- **Analysts:** no downgrades in 12 months. Upgrades cluster in Nov–Dec 2025 (DB, JPM, BMO, MS). Post-earnings: Barclays and Canaccord maintained (11-09).
- **Events:** first GM magnet revenue in Q4. Q4 results ~**2027-02-25** (consensus revenue $128.3M). Policy headlines also move this stock, but less than USAR.

## B7. Peers by stage

MP is a **producing-at-scale** name (mine + separation, with magnets starting). The only true stage peer is **Lynas** (FMP TTM EV/sales 13.2×, currency caveat). MP at 13.8× FY26 is roughly in line. Comparing MP with developers such as USAR, CRML or TMC on sales multiples is a stage mismatch.

---

# Part C: Comparative synthesis

## Side-by-side

| | **USAR** | **MP** |
|---|---|---|
| Asset type | Early-production, acquisition-assembled, policy-backed integrated developer | Scaled, policy-backed producer transitioning to magnets |
| Market cap (reconciled) | **$2.54B** (vendor shows $0.89B) | $6.40B |
| EV | $2.13B | $6.41B |
| Q3-26 revenue / gross margin | $3.0M / −662% | $147.7M / 42% (excl. D&A) |
| Q3 operating result | −$141M (47× revenue) | −$22M (−$30M excl. price floor) |
| Reported NI quality | Positive only through a $137M fair-value gain | Loss, cushioned by a shrinking price floor |
| Cash / runway | $1.09B / 4.8–8.6 quarters | $1.34B / 6.0–16.9 quarters |
| Share growth YoY | **+245%** | +2.5% |
| P/B | 0.53× (purchase-accounting reset) | 3.28× (historical cost) |
| EV / FY27 sales | 4.0× (needs about a 9× revenue ramp) | 9.2× |
| FY26 consensus | **Likely unreachable** (Q4 needs 14× Q3) | Reachable (Q4 −20% vs. Q3) |
| Insider signal | One director, $3.0M open-market | Three insiders, $3.57M open-market (cluster) |
| Analyst drift | Downgrade post-earnings; targets 5–6× price, stale | No downgrades; targets ~2× price, stale |
| Beta | 2.82 | 2.11 |

## One-line theses

- **USAR:** a *pre-scale, execution- and funding-dependent heavy-rare-earth platform*. Serra Verde gives it real upstream feedstock, but today the equity is mostly a claim on a ramp that has not been shown yet. Funding comes from a cash pile with 5–9 quarters of runway and a history of heavy dilution.
- **MP:** a *scaled, margin-inflecting producer* whose losses now come from building the magnet business, not from mining economics. The risk is magnet-ramp timing and dependence on the policy floor, not survival.

## Bull / bear (each tied to a number)

**USAR bull:** (1) $1.09B of cash = 43% of market cap. (2) MREC sales began in November. If the 4,000 tpa TREO run-rate arrives in Q2-27, FY27 consensus of $533M puts EV/sales at 4.0×. (3) A director's $3.0M open-market buy at about $6.66. (4) Heavy rare earths (Dy/Tb/Y) are the most China-constrained layer of the supply chain.
**USAR bear:** (1) Gross margin −662% and operating loss 47× revenue. (2) Shares +245% year over year, with two S-3 shelves effective. (3) FY26 consensus needs a Q4 that is 14× Q3, so cuts are likely. (4) Book of 0.53× is a purchase-accounting artifact. (5) Brazil cash-transfer limits and the feedstock downgrade.

**MP bull:** (1) Gross margin excl. D&A 18% → 42% in two quarters. (2) GM magnet revenue starts in Q4. (3) An insider buying cluster near the low. (4) Dilution of only +2.5% a year, and runway of 6+ quarters even at peak capex.
**MP bear:** (1) Still an operating loss excluding the floor (−$30M). (2) Price-floor income is shrinking and policy-dependent. (3) EV/FY27 EBITDA of 21.5× already prices in a successful ramp. (4) Capex burn of $79–223M a quarter. (5) The CEO sold ~$14M near $70 in mid-2026.

## Catalyst calendar (with the proof metric)

| Date | Name | Milestone | Proof |
|---|---|---|---|
| Q4-26 (reported ~2027-02-25) | MP | First GM magnet revenue | Magnet-segment revenue > 0. Gross margin excl. D&A holds ≥35% |
| ~2027-03-29 | USAR | FY26 results | Q4 revenue vs. the $40.9M consensus. Year-end share count, burn and capex guidance |
| Q2-27 | USAR | ~4,000 tpa TREO run-rate at Serra Verde | Quarterly TREO sold ≥ ~1,000 t. Gross margin turns positive |
| 2027 | Both | Policy (US–China talks, DoD/Commerce funding draws) | Signed, *committed* dollar amounts, not announcements |

## Kill criteria

- **USAR:** another equity raise or stock-funded deal before the Q2-27 run-rate is reached. Q4-26 revenue below about $15M. Cash below about $600M with no committed (non-contingent) facility. Evidence that the Brazil cash-transfer limits trap Serra Verde's cash.
- **MP:** gross margin excl. D&A back below 25%. GM magnet revenue slipping past 1H-27. Price-floor support reduced or renegotiated. Capex overruns that force an equity raise.

## Posture (conditional, no price predictions)

- **USAR:** treat as a **high-beta option on execution**, not as a value stock, because the low P/B is an accounting artifact. If held at all, keep sizing small. Stage any entries on (i) a Q4 print showing MREC revenue in the tens of millions with improving gross margin, and (ii) the Q2-27 run-rate with *no* new dilution. Re-run Step 1 after every filing, because vendor share data is wrong by about 2.9×.
- **MP:** of the two, MP is **the one to own on fundamentals**. Stage on (i) Q4 magnet revenue and (ii) margin excluding the price floor approaching break-even. The insider cluster is supportive but is not a catalyst.
- **Relative:** MP has already shown what USAR still has to show: positive and improving unit economics. USAR is cheaper only on metrics that are distorted (P/B) or forward-dependent (EV/FY27 sales).

---

## Red-flag checklist

| Check | USAR | MP |
|---|---|---|
| All primary sources healthy and current? | **No.** EDGAR blocked; FMP float/outstanding wrong | **No.** EDGAR blocked |
| Vendor share count within ±10% of filing? | **No.** −65% vs. par-derived 380M (cover page NOT VERIFIED) | Yes (0.1%), versus XBRL weighted. Cover page NOT VERIFIED |
| Float ≤ outstanding, free float ≤ 100%? | **No.** 146% | Yes (81%) |
| Reported profit free of fair-value/one-off gains? | **No.** $136.6M fair-value gain | Partly. Price-floor income $8.1M; no fair-value gains |
| Gross margin positive or improving with volume? | **No.** −35% → −662% | Yes. 18% → 42% |
| Runway > 6 quarters on committed funding only? | **Borderline / unverified.** 4.8–8.6 quarters on cash | Yes. 6.0–16.9 quarters |
| Share-count growth < 20% YoY? | **No.** +245% | Yes. +2.5% |
| FY consensus reachable from guidance? | **No (likely).** Q4 needs 14× Q3. Guidance price unverified | Yes |
| Book value *not* just reset by acquisition accounting? | **No.** Reset at $17.69 (2.65× price) | Yes |
| Most targets dated after latest earnings? | **No.** 1 of 12 in the last quarter | **No.** 1 of 8 in the last month |
| Insider activity open-market, not grant mechanics? | Yes, 1 director buy ($3.0M); the rest is mechanics | Yes, a 3-insider cluster ($3.57M) |
| Peers compared at the same stage? | Yes, after reclassification | Yes (Lynas) |

**Score:** USAR fails or is borderline on 10 of 12 checks (runway is borderline and unverified), passing only insider activity and peer staging. MP fails 2–3 of 12, all of them data or staleness issues rather than fundamentals.

---

## Provenance appendix

| Number | Source | As-of |
|---|---|---|
| Prices, 50/200-day MA, 52-week range, volume, vendor market cap | FMP `quote/batch-quote` | 2026-11-24 close |
| Beta, average volume | FMP `company/profile-symbol` | 2026-11-24 |
| Vendor outstanding/float | FMP `company/shares-float` (source link: 10-Q usar-20260930 / mp-20260930) | 2026-11-24 |
| Quarterly IS/BS/CF | FMP `statements/*-statement` (quarter) | 10-Qs filed 2026-11-12 (USAR), 2026-11-06 (MP) |
| Fair-value gain, mineral interests, DTL, royalty, warrants, preferred, par value | FMP `as-reported-income/balance` (XBRL) | Q3-26 |
| MP price-floor income, start-up costs, COGS excl. D&A, XBRL op. income | FMP `as-reported-income-statements` | Q1–Q3-26 |
| Estimates (FY26/27, implied Q4) | FMP `analyst/financial-estimates` (annual), `calendar/earnings-company` | 2026-11-20 / 11-24 |
| Grades, targets | FMP `analyst/grades`, `price-target-summary`, `price-target-consensus` | through 2026-11-16 |
| Insider transactions | FMP `insiderTrades/search-insider-trades` (parsed Form 4) | through 2026-11-18 |
| RSI(14) | FMP `technicalIndicators/relative-strength-index` (1day) | 2026-11-24 |
| Filing list (S-3, 13D/G, DEFM14A, 8-K) | FMP `secFilings/search-by-symbol` | 2026-06-01 → 11-24 |
| Serra Verde close, MREC ramp, CEO change, SPV $1.55B, GM qualification | FMP `news/search-press-releases` (snippets) | 2026-08-24 → 11-09 |
| ~$2.8B deal value, $1.6B Commerce funding, cash-transfer limits, William Blair rationale, Needham $48 | FMP `news/search-stock-news` (secondary: Seeking Alpha, Fool, Zacks, 24/7) | 2026-11-16 → 11-24 |
| All derived figures | `calc/2026-11-24-USAR-MP-calc.py` | — |

## To close the open gaps (next run)

1. Allow `sec.gov`, `www.sec.gov` and `data.sec.gov` on the Cowork egress allowlist. Then read the USAR 10-Q cover page (shares as of ~Nov 2026), warrant count, liquidity section and note terms, the MP convertible terms and guidance, and the Denham 13D.
2. Enable web search (direct API key) for the USAR and MP Q3 call transcripts: USAR's MREC price/kg guidance and MP's 2027 magnet volumes.
3. If you have the OpenBB pipeline's output for these names, add a "Differences vs. pipeline" section.
