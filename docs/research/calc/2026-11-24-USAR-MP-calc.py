M=1e6
# ---------- USAR (FMP balance/IS/CF as of 2026-09-30; quote 2026-11-24)
p=6.68
par_val={'Q2-25':10000,'Q3-25':11000,'Q4-25':15000,'Q1-26':22000,'Q2-26':24000,'Q3-26':38000}
sh={k:v/0.0001 for k,v in par_val.items()}
print("USAR par-derived shares (M):",{k:round(v/M,1) for k,v in sh.items()})
s=sh['Q3-26']; vend=132_638_561; flt=193_496_562
print("vendor/filing ratio %.3f -> understated %.2fx; float/outstanding(vendor) %.1f%%"%(vend/s, s/vend, flt/vend*100))
mc=p*s; print("mktcap filing %.1fM vs vendor %.1fM"%(mc/M,886025587/M))
cash=1090.877; notes=305.559; roy=31.518+330.711; lease=0.365+0.504+0.479+2.001; pref=11.126; warr=227.324
ev=mc/M+notes+roy+lease+pref-cash
print("USAR EV = %.1f + %.1f + %.1f + %.1f + %.1f - %.1f = %.1fM"%(mc/M,notes,roy,lease,pref,cash,ev))
eq=4815.156; gw=134.848; intg=232.823
print("BVPS %.2f P/B %.2f ; TBVPS %.2f P/TB %.2f"%(eq/(s/M),p/(eq/(s/M)),(eq-gw-intg)/(s/M),p/((eq-gw-intg)/(s/M))))
print("cash/share %.2f = %.0f%% of price"%(cash/(s/M),cash/(s/M)/p*100))
fcf={'Q2-25':-11.156,'Q3-25':-9.950,'Q4-25':-51.859,'Q1-26':-57.097,'Q2-26':-126.615,'Q3-26':-226.218}
print("runway quarters: %.1f (Q3 burn) to %.1f (Q2 burn); 3q avg burn %.1f -> %.1f"%(cash/226.218,cash/126.615,(57.097+126.615+226.218)/3,cash/((57.097+126.615+226.218)/3)))
rev={'Q4-25':1.643,'Q1-26':5.698,'Q2-26':5.821,'Q3-26':3.002}; cogs={'Q4-25':2.421,'Q1-26':7.696,'Q2-26':9.885,'Q3-26':22.884}
opi={'Q4-25':-26.120,'Q1-26':-36.675,'Q2-26':-46.314,'Q3-26':-141.443}
for k in rev: print(k,"GM %.1f%%  oploss/rev %.1fx"%((rev[k]-cogs[k])/rev[k]*100,-opi[k]/rev[k]))
nine=5.698+5.821+3.002; print("9M rev %.3f; 9M oploss/rev %.1fx"%(nine,-(opi['Q1-26']+opi['Q2-26']+opi['Q3-26'])/nine))
for lab,c in [('avg',56.951775),('low',50.800497),('high',62.948442)]: print("FY26 cons %s %.1f -> implied Q4 %.1f (%.1fx Q3)"%(lab,c,c-nine,(c-nine)/3.002))
q4=56.951775-nine
for px in (30,60,100): t=q4*1e6/(px*1000); print(" Q4 needs %.0f t TREO at $%d/kg -> %.0f tpa annualised"%(t,px,t*4))
print("share growth YoY (period-end, par) %.0f%%; 5q (Q2-25 wtd 92.769 -> %.0f) %.2fx"%((sh['Q3-26']/sh['Q3-25']-1)*100,s/M,s/M/92.769))
print("EV/FY26 sales %.1fx ; EV/FY27 sales %.1fx"%(ev/56.95,ev/533.47))
print("Serra Verde close px 17.69 / now %.2f = %.2fx"%(p,17.69/p))
blitz=100000*6.7155+100000*6.6412+250000*6.6439; print("Blitzer buys $%.2fM avg %.3f"%(blitz/M,blitz/450000))
print("Humpton sale $%.2fM"%(88391*13.75/M))
print("tech: vs50 %.1f%% vs200 %.1f%% dd from 32.80 %.1f%% vol/avg %.2f"%((p/11.0964-1)*100,(p/17.72868-1)*100,(p/32.8-1)*100,14599708/14204345))
print("PT median/price %.1fx consensus/price %.1fx"%(39/p,33.33/p))
# ---------- MP
p2=35.91; s2=178.267976
mc2=p2*s2; cash2=1337.911; debt2=936.253; pref2=413.611
ev2=mc2+debt2+pref2-cash2; print("\nMP mktcap %.1f EV = %.1f+%.1f+%.1f-%.1f = %.1f"%(mc2,mc2,debt2,pref2,cash2,ev2))
print("MP par-implied issued %.0fM (incl treasury); weighted Q3 178.50; vendor 178.27; diff %.2f%%"%(19000/0.0001/M,(178.501272/s2-1)*100))
ceq=2363.710-pref2; print("common BVPS %.2f P/B %.2f"%(ceq/s2,p2/(ceq/s2)))
print("cash/share %.2f = %.1f%%"%(cash2/s2,cash2/s2/p2*100))
r={'Q1-26':(90.649,74.245,32.137,42.273,-24.122),'Q2-26':(108.490,72.292,35.379,17.580,-32.029),'Q3-26':(147.655,85.628,36.131,8.100,-22.058)}
for k,(rv,cg,da,ppa,oi) in r.items(): print(k,"GM exD&A %.1f%% inclD&A %.1f%% PPA %.1f op %.1f op exPPA %.1f"%((rv-cg)/rv*100,(rv-cg-da)/rv*100,ppa,oi,oi-ppa))
f2=[-79.285,-223.487,-125.235]; print("runway %.1f-%.1f q; avg burn %.1f -> %.1f q"%(cash2/max(map(abs,f2)),cash2/min(map(abs,f2)),sum(map(abs,f2))/3,cash2/(sum(map(abs,f2))/3)))
nine2=90.649+108.490+147.655
for lab,c in [('avg',464.773761),('low',460.448522),('high',471.690155)]: print("FY26 %s %.1f -> Q4 %.1f (%.1f%% vs Q3)"%(lab,c,c-nine2,((c-nine2)/147.655-1)*100))
print("EV/FY26 %.1fx EV/FY27 %.1fx  EV/FY27 EBITDA %.1fx"%(ev2/464.77,ev2/693.52,ev2/297.86))
print("share growth wtd YoY %.1f%%"%((178.501272/174.083333-1)*100))
b={'Corbett':2700*36.84+2776*35.68+3500*36.75+2627*34.86,'Rosenthal':17000*36.27+10000*37.2+5000*37.3,'Weisenburger':55000*36}
print({k:round(v/M,3) for k,v in b.items()},"total %.2fM"%(sum(b.values())/M))
lit=11740*71.31+37286*70.23+136141*68.65+23113*66.06; print("Litinsky sales shown $%.1fM"%(lit/M))
print("tech: vs50 %.1f%% vs200 %.1f%% dd from 76.80 %.1f%% vol/avg %.2f"%((p2/41.8596-1)*100,(p2/52.9809-1)*100,(p2/76.8-1)*100,6098454/6119418))
print("PT consensus/price %.2fx median %.2fx"%(67.83/p2,71.5/p2))
