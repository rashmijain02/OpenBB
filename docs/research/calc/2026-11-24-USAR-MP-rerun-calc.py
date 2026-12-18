"""Derived numbers for 2026-11-24-USAR-vs-MP-principal-deep-dive-rerun.md.

Independent auditor run (Claude). Every input is hard-coded with its source so
the numbers can be recomputed without any OpenBB pipeline code.
Units: USD millions unless noted; shares in millions.

Sources
  FMP-Q   = FMP quote/profile, 2026-11-24 close
  FMP-F   = FMP shares-float, 2026-11-24
  FMP-IS/BS/CF = FMP standardized quarterly statements
  XBRL    = 10-Q for Q3-2026 as XBRL, via FMP financial-reports-form-10-k-json
            (filing-XBRL via FMP, not read directly on sec.gov)
"""
from datetime import datetime, timezone

def pct(a, b):
    return 100.0 * (a / b - 1.0)

print("FMP quote timestamp 1795554000 ->",
      datetime.fromtimestamp(1795554000, tz=timezone.utc).isoformat())

# ---------------------------------------------------------------- USAR
print("\n===== USAR =====")
px = 6.68                         # FMP-Q close 2026-11-24
sh_cover = 375.319930             # XBRL cover dei:EntityCommonStockSharesOutstanding, as of 2026-11-06
sh_bs = 375.078                   # XBRL equity note, shares outstanding 2026-09-30
sh_par = 38_000 / 0.0001 / 1e6    # XBRL common stock value $38k / $0.0001 par (cross-check)
sh_vendor = 132.638561            # FMP-F outstandingShares
float_vendor = 193.496562         # FMP-F floatShares
mcap_vendor = 886.025587          # FMP-Q marketCap
wtd_dil_q3 = 286.343              # XBRL Q3 diluted weighted shares

mcap = px * sh_cover
print(f"par-derived shares 9/30: {sh_par:.1f}M")
print(f"vendor shares vs cover: {pct(sh_vendor, sh_cover):.1f}%  (float {float_vendor:.1f} > outstanding {sh_vendor:.1f}: {float_vendor > sh_vendor})")
print(f"vendor float / cover shares: {100*float_vendor/sh_cover:.1f}%")
print(f"market cap (cover shares): {mcap:,.1f}  vendor {mcap_vendor:,.1f}  understatement x{mcap/mcap_vendor:.2f}")

cash = 1090.877                   # XBRL unrestricted cash 9/30
restricted = 72.722               # XBRL restricted cash (escrow, Blacksburg SC)
dfc_principal = 325.0             # XBRL Debt note: US DFC loan principal outstanding
dfc_carrying = 305.559            # XBRL carrying (fair value at acquisition + accretion)
royalty = 362.229                 # XBRL royalty obligation (5.25% perpetual, accounted as debt)
fin_lease = 0.365 + 0.479         # XBRL finance lease liabilities
pref_liq = 11.1                   # XBRL Series A pref liquidation value
ev = mcap - cash + dfc_principal + royalty + fin_lease + pref_liq
print(f"EV = {mcap:,.1f} - {cash} + {dfc_principal} + {royalty} + {fin_lease:.3f} + {pref_liq} = {ev:,.1f}")
print(f"cash/share = {cash/sh_cover:.2f}  ({100*cash/sh_cover/px:.1f}% of price)")

# Book value
eq = 4815.156                     # XBRL stockholders' equity incl. NCI (pref is temporary equity, excluded)
gw, intang = 134.848, 232.823
deferred_arr = 930.844            # XBRL deferred arrangement costs (cost of CHIPS shares+warrants etc.)
mineral = 3464.520                # XBRL mineral interests (Serra Verde purchase accounting)
bvps = eq / sh_bs
tbv = eq - gw - intang
tbv_adj = tbv - deferred_arr
print(f"BVPS {bvps:.2f}  P/B {px/bvps:.2f}x;  TBVPS {tbv/sh_bs:.2f} P/TB {px/(tbv/sh_bs):.2f}x;  "
      f"TBV ex deferred arrangement costs {tbv_adj:,.1f} -> {tbv_adj/sh_bs:.2f}/sh, P/adjTB {px/(tbv_adj/sh_bs):.2f}x")
print(f"mineral interests share of total assets: {100*mineral/6952.622:.1f}%")
print(f"Serra Verde deal price $17.85 vs now: {pct(px, 17.85):.1f}%")

# Dilution trajectory
sh_dec25 = 148.055                # XBRL equity note 12/31/2025
sh_sep25 = 11_000 / 0.0001 / 1e6  # FMP-BS common stock $11k / par, 9/30/2025 (derived)
steps = {"PIPE Jan-26": 69.8, "Earnout Q2-26": 10.1, "DoC CHIPS Jun-26": 16.1,
         "TMRC Aug-26": 3.823328, "Serra Verde Sep-26": 126.849307}
print(f"shares 12/31/25 {sh_dec25} + named issuances {sum(steps.values()):.1f} = {sh_dec25+sum(steps.values()):.1f} vs 9/30/26 {sh_bs}")
print(f"YoY share growth 9/30/25 (par-derived {sh_sep25:.1f}) -> 9/30/26: {pct(sh_bs, sh_sep25):.0f}%")
print(f"YTD share growth: {pct(sh_bs, sh_dec25):.0f}%")
wtd = {"Q2-25": 92.769, "Q3-25": 102.589, "Q4-25": 148.055, "Q1-26": 217.976, "Q2-26": 230.081, "Q3-26": 284.921}
print("weighted basic shares:", wtd, f"-> x{wtd['Q3-26']/wtd['Q2-25']:.2f} over 5 quarters")

# Overhang
gov_w, gov_k = 17.601, 17.17      # XBRL Government grant warrants, strike
serA_w, serA_k = 2.408, 7.00      # XBRL Series A warrants (9M antidilutive count), strike
pref_conv = 2.517                 # XBRL pref as-converted shares
carester_eq_usd = 13.2            # XBRL Carester equity consideration (EUR11.7m)
carester_sh = carester_eq_usd / px
raise_q1_27_min = 375.0 + 300.0   # XBRL CHIPS: $375M + Serra Verde cash acquisition costs (>= $300M cash consideration; ASSUMPTION: costs = cash consideration)
raise_q4_27 = 875.0
raise_total = raise_q1_27_min + raise_q4_27
raise_sh = raise_total / px
print(f"Carester shares at current px: {carester_sh:.2f}M")
print(f"CHIPS equity-raise requirement >= {raise_total:,.0f} (by 3/31/27 >= {raise_q1_27_min:.0f}; by 12/31/27 {raise_q4_27:.0f})")
print(f"  at ${px} = {raise_sh:.0f}M new shares = {100*raise_sh/sh_cover:.0f}% of cover count (up to $300M may be convertible notes instead)")
print(f"  excluding the assumed $300M: {(raise_total-300)/px:.0f}M shares = {100*(raise_total-300)/px/sh_cover:.0f}%")
listed_overhang = gov_w + serA_w + pref_conv + carester_sh
print(f"listed instrument overhang {listed_overhang:.1f}M = {100*listed_overhang/sh_cover:.1f}% (gov warrants OTM at ${gov_k})")

# Burn & runway
fcf = {"Q2-25": -11.156, "Q3-25": -9.950, "Q4-25": -51.859, "Q1-26": -57.097, "Q2-26": -126.615, "Q3-26": -226.218}
ocf_q3, capex_q3, deal_costs_q3 = -143.687, -82.531, 69.2
fcf_q3_ex_deal = ocf_q3 + deal_costs_q3 + capex_q3
print("FCF:", fcf)
print(f"Q3 FCF ex acquisition costs: {fcf_q3_ex_deal:.1f}")
burn_lo, burn_hi = -fcf["Q2-26"], -fcf["Q3-26"]
print(f"runway on unrestricted cash {cash}: {cash/burn_hi:.1f}-{cash/burn_lo:.1f} quarters "
      f"(burn {burn_lo:.0f}-{burn_hi:.0f}/qtr); ex-deal-cost burn {-fcf_q3_ex_deal:.0f} -> {cash/-fcf_q3_ex_deal:.1f} qtrs")
print(f"  less Carester cash ($32.1M): {(cash-32.1)/burn_hi:.1f}-{(cash-32.1)/burn_lo:.1f} quarters")

# Margins
rev = {"Q4-25": 1.643, "Q1-26": 5.698, "Q2-26": 5.821, "Q3-26": 3.002}
cogs = {"Q4-25": 2.421, "Q1-26": 7.696, "Q2-26": 9.885, "Q3-26": 22.884}
for q in rev:
    print(f"GM {q}: {100*(rev[q]-cogs[q])/rev[q]:.0f}%")
print(f"GM Q3-26 ex $17.4M inventory charge: {100*(3.002-(22.884-17.4))/3.002:.0f}%")
opinc_q3, fv_gain_q3 = -141.443, 120.565 + 16.003
print(f"Q3 warrant FV gains {fv_gain_q3:.1f} (XBRL marketable-securities-gain tag 136.567) vs net income 11.706 -> NI ex FV gains {11.706-fv_gain_q3:.1f}")
print(f"Q3 op loss ex acquisition costs: {opinc_q3+deal_costs_q3:.1f}; op loss / revenue: {-opinc_q3/3.002:.0f}x")

# Valuation multiples
fy27_rev = 533.473                # FMP estimates FY2027 revenueAvg (6 analysts)
rev_9m = 14.521                   # XBRL 9M revenue
print(f"EV/FY27 consensus sales: {ev/fy27_rev:.2f}x;  EV / annualised 9M revenue ({rev_9m*4/3:.1f}): {ev/(rev_9m*4/3):.0f}x")
print(f"FY27 consensus revenue / annualised 9M revenue: {fy27_rev/(rev_9m*4/3):.0f}x")

# Technicals
hi52, lo52, sma50, sma200 = 32.8, 6.18, 11.0964, 17.72868
print(f"drawdown from 52w high {pct(px, hi52):.1f}%; vs 50d {pct(px, sma50):.1f}%; vs 200d {pct(px, sma200):.1f}%; above 52w low {pct(px, lo52):.1f}%")
print(f"volume/avg: {14.599708/14.204345:.2f}")

# Insiders
blitzer = [(100_000, 6.7155), (100_000, 6.6412), (250_000, 6.6439)]
b_sh = sum(s for s, _ in blitzer); b_usd = sum(s*p for s, p in blitzer)
print(f"Blitzer open-market buys: {b_sh:,} sh, ${b_usd/1e6:.2f}M, avg ${b_usd/b_sh:.2f} vs px {px} ({pct(px, b_usd/b_sh):.1f}%)")
print(f"Humpton (former CEO) sale 88,391 @ 13.75 = ${88391*13.75/1e6:.2f}M")

# ---------------------------------------------------------------- MP
print("\n===== MP =====")
px = 35.91
sh_cover = 178.267976             # XBRL cover, as of 2026-10-30
sh_vendor = 178.267976            # FMP-F outstandingShares
float_vendor = 144.395278
sh_bs = 178.234989                # XBRL 9/30 commonstocksharesoutstanding
mcap = px * sh_cover
print(f"vendor vs cover: {pct(sh_vendor, sh_cover):.2f}%; float {100*float_vendor/sh_cover:.1f}% of outstanding")
print(f"market cap {mcap:,.1f} (FMP 6,401.6)")
cash_sti = 1337.911               # XBRL cash + short-term investments
notes30 = 862.793                 # XBRL 2030 convertible notes principal
samarium = 150.0                  # XBRL Samarium Project Loan principal (DoW)
equip = 30.340                    # XBRL equipment notes carrying (in other liabilities)
pref_floor = 435.580              # XBRL Series A pref liquidation floor (DoW)
ev = mcap - cash_sti + notes30 + samarium + equip + pref_floor
print(f"EV (book) = {mcap:,.1f} - {cash_sti} + {notes30} + {samarium} + {equip} + {pref_floor} = {ev:,.1f}")
# If-converted
conv_sh = 39.683215; pref_sh = 13.320013; w_sh, w_k = 11.201659, 30.03; rsu = 1.668607 + 0.484238
w_tsm = w_sh * (1 - w_k / px)
cap_lo, cap_hi, cap_sh = 21.74, 31.06, 34.4
capped_call_val = cap_sh * (min(px, cap_hi) - cap_lo)
fd = sh_cover + conv_sh + pref_sh + w_tsm + rsu
print(f"notes conv value {conv_sh*px:,.0f} vs principal {notes30} -> in the money: {conv_sh*px > notes30}")
print(f"pref as-converted value {pref_sh*px:,.0f} vs floor {pref_floor} -> converts: {pref_sh*px > pref_floor}")
print(f"FD shares (if-converted, TSM warrant {w_tsm:.2f}M) = {fd:.2f}M (+{pct(fd, sh_cover):.1f}%); capped call worth {capped_call_val:,.0f} = {capped_call_val/px:.1f}M sh")
fd_net = fd - capped_call_val / px
ev_fd = fd * px - cash_sti + samarium + equip
print(f"FD mcap {fd*px:,.0f}; FD EV {ev_fd:,.0f}; FD shares net of capped call {fd_net:.1f}M")
print(f"potential-share overhang (10-Q table) 66.357732M = {100*66.357732/sh_cover:.1f}% of basic")
print(f"cash+STI/share {cash_sti/sh_cover:.2f} ({100*cash_sti/sh_cover/px:.1f}% of price)")

eq_common = 1950.099              # XBRL stockholders' equity (pref in temporary equity, excluded)
ppa_asset = 176.759
print(f"BVPS {eq_common/sh_bs:.2f} P/B {px/(eq_common/sh_bs):.2f}x; ex PPA upfront asset {(eq_common-ppa_asset)/sh_bs:.2f} -> {px/((eq_common-ppa_asset)/sh_bs):.2f}x")
print(f"NOTE vendor BS equity 2,363.7 includes the 413.6 pref -> vendor P/B understated")

rev = {"Q2-25": 57.393, "Q3-25": 53.553, "Q4-25": 52.685, "Q1-26": 90.649, "Q2-26": 108.490, "Q3-26": 147.655}
cogs = {"Q2-25": 71.208, "Q3-25": 70.974, "Q4-25": 69.659, "Q1-26": 106.382, "Q2-26": 72.292, "Q3-26": 85.628}
for q in rev:
    print(f"GM (vendor cost basis) {q}: {100*(rev[q]-cogs[q])/rev[q]:.1f}%")
print(f"revenue YoY Q3: {pct(rev['Q3-26'], rev['Q3-25']):.0f}%")
billhold, oneoff = 82.8, 31.6
print(f"bill-and-hold share of Q3 revenue: {100*billhold/rev['Q3-26']:.0f}%; revenue ex $31.6M one-off heavy-RE sale: {rev['Q3-26']-oneoff:.1f}")
seg_ebitda, corp, elim = 53.176, 11.282, 0.756
adj = seg_ebitda - corp - elim
print(f"Adj EBITDA proxy (segment - corporate - elim) {adj:.1f}; PPA income in it 8.1")
fcf = {"Q2-25": -32.661, "Q3-25": -92.544, "Q4-25": -109.260, "Q1-26": -79.285, "Q2-26": -223.487, "Q3-26": -125.235}
print("FCF:", fcf, f"9M-26 {fcf['Q1-26']+fcf['Q2-26']+fcf['Q3-26']:.1f}")
min_cash, revolver = 500.0, 203.0
usable = cash_sti - min_cash
lo, hi = 79.285, 223.487
print(f"usable above $500M covenant: {usable:.1f}; runway {usable/hi:.1f}-{usable/lo:.1f} qtrs; with revolver {(usable+revolver)/hi:.1f}-{(usable+revolver)/lo:.1f}")
print(f"gross cash runway {cash_sti/hi:.1f}-{cash_sti/lo:.1f} qtrs")
wtd = {"Q2-25": 163.834693, "Q3-25": 175.034287, "Q3-26": 178.501272}
print(f"wtd shares YoY {pct(wtd['Q3-26'], wtd['Q3-25']):.1f}%; over 5 qtrs {pct(wtd['Q3-26'], wtd['Q2-25']):.1f}%")

fy27_rev, fy27_ebitda = 693.519, 297.858  # FMP estimates FY2027 avg (10 analysts)
print(f"EV/FY27 sales {ev/fy27_rev:.1f}x; EV/FY27 EBITDA {ev/fy27_ebitda:.1f}x; FD EV/FY27 EBITDA {ev_fd/fy27_ebitda:.1f}x")
print(f"FY27 rev consensus vs Q3-26 annualised ({rev['Q3-26']*4:.0f}): {pct(fy27_rev, rev['Q3-26']*4):.0f}%; vs ex-one-off annualised ({(rev['Q3-26']-oneoff)*4:.0f}): {pct(fy27_rev, (rev['Q3-26']-oneoff)*4):.0f}%")

hi52, lo52, sma50, sma200 = 76.8, 31.9, 41.8596, 52.9809
print(f"drawdown {pct(px, hi52):.1f}%; vs 50d {pct(px, sma50):.1f}%; vs 200d {pct(px, sma200):.1f}%; above 52w low {pct(px, lo52):.1f}%")
print(f"volume/avg: {6.098454/6.119418:.2f}")

buys = [("Corbett", 2627, 34.86), ("Corbett", 3500, 36.75), ("Corbett", 2776, 35.68), ("Corbett", 2700, 36.84),
        ("Rosenthal", 5000, 37.30), ("Rosenthal", 10000, 37.20), ("Rosenthal", 17000, 36.27),
        ("Weisenburger", 55000, 36.00)]
bs = sum(s for _, s, _ in buys); bu = sum(s*p for _, s, p in buys)
print(f"Nov-26 open-market buys: {bs:,} sh, ${bu/1e6:.2f}M, avg ${bu/bs:.2f} vs px ({pct(px, bu/bs):.1f}%)")
sales = [(11740, 71.31), (37286, 70.23), (136141, 68.65), (23113, 66.06), (92236, 65.20), (6710, 68.18),
         (39445, 67.78), (49265, 66.52), (44117, 65.65), (95114, 64.67), (1950, 65.13), (48050, 64.56), (19844, 67.12)]
ss = sum(s for s, _ in sales); su = sum(s*p for s, p in sales)
print(f"Litinsky sales in FMP window (May12-Jun3, 40-row limit; may be incomplete): {ss:,} sh, ${su/1e6:.1f}M, avg ${su/ss:.2f}")
print(f"  as % of his post-sale indirect holding 11.794M: {100*ss/1e6/11.794225:.1f}%")
print(f"Rosenthal May/Jun buys: 17,000@56.62 + 10,000@54.30 = ${(17000*56.62+10000*54.3)/1e6:.2f}M")

# ---------------------------------------------------------------- Consensus vs run-rate (FY2026)
# FMP financial-estimates annual, limit=10 (a limit of 4 silently drops FY2026)
print("\n===== FY2026 consensus vs 9M actual =====")
for name, avg, lo, hi, n, nine_m, q3 in [
        ("USAR", 56.951775, 50.800497, 62.948442, 5, 14.521, 3.002),
        ("MP", 464.773761, 460.448522, 471.690155, 9, 346.794, 147.655)]:
    q4, q4lo, q4hi = avg - nine_m, lo - nine_m, hi - nine_m
    print(f"{name}: FY26 cons {avg:.1f} ({n}; {lo:.1f}-{hi:.1f}) - 9M {nine_m} = implied Q4 {q4:.1f} ({q4lo:.1f}-{q4hi:.1f}) = {q4/q3:.2f}x Q3")
print(f"MP implied Q4 vs Q3 ex $31.6M one-off (116.1): {pct(464.773761-346.794, 147.655-31.6):+.1f}%")

# MP Q1/Q2-26 on XBRL basis (FMP standardized differs)
x = {"Q1-26": (90.649, 74.245, 42.273, -24.122), "Q2-26": (108.490, 72.292, 17.580, -32.029), "Q3-26": (147.655, 85.628, 8.100, -22.058)}
for q, (r, c, ppa, oi) in x.items():
    print(f"MP {q} XBRL: GM ex-D&A {100*(r-c)/r:.1f}%; PPA income {ppa}; op income {oi}; op income ex PPA {oi-ppa:.1f}")
print(f"MP 9M PPA income: {42.273+17.580+8.100:.1f} (10-Q note: 68.0)")

# ---------------------------------------------------------------- Comparison
print("\n===== Comparison =====")
print(f"USAR EV / MP EV (book): {2115.3/ev:.2f}")
