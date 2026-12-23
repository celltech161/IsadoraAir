"""Counterfactual of the 86 delayed hand-offs using the engine's own rule: the next item may start when a deck is free and the
sounding short item is past max(Next Start - next Cue In (unclamped under 10 s), 5 s), or has ended."""
import json,glob,csv,collections as C,runpy,io,contextlib
with contextlib.redirect_stdout(io.StringIO()): g=runpy.run_path("scripts/blocked_summary.py")
T,P=g["T"],g["P"]; M={m["id"]:m for f in glob.glob("results/second?.jsonl")+glob.glob("results/measure?.jsonl") for m in map(json.loads,open(f)) if "error" not in m}
rows=[]
for a,b,c in zip(P,P[1:],P[2:]):
    ta,tb,tc=(T.get(x[0]) for x in(a,b,c))
    if not(ta and tb and tc) or not(a[1]<b[1]<c[1]) or a[2]<b[1]: continue
    ns=tb["ns"] if tb["ns"] is not None else tb["duration"]; tr=ns-(tc["ci"] or 0); tr=ns if tr<10 else tr
    due=min(b[1]+max(tr,5.0),b[1]+tb["duration"])
    if a[2]>due+.3 and a[2]-.3<=c[1]<a[2]+3: rows.append((a,b,c,due,b[1]+tb["duration"]))
print("delayed hand-offs",len(rows),"in 30 days; delay s: sum",round(sum(r[0][2]-r[3] for r in rows),1),"median",round(sorted(r[0][2]-r[3] for r in rows)[len(rows)//2],2))
dead=[r for r in rows if r[0][2]>r[4]+.1]; print("of these, the short item had already ended while the first deck was still held:",len(dead),"sum s",round(sum(r[0][2]-r[4] for r in dead),1))
print("short item kinds",C.Counter(T[r[1][0]]["cat"] for r in rows).most_common(5)," measured first items",sum(r[0][0] in M for r in rows))
for l in("None","-100","-90","-80","-70"):
    s=0;n=0;full=0
    for a,b,c,due,e in rows:
        m=M.get(a[0]); 
        if not m: continue
        co=m["cue"][l]; cut=m["duration"]-co if co is not None else 0
        gain=min(cut,a[2]-due); s+=gain; n+=gain>=.3; full+=(a[2]-due-gain)<.1
    print(l,"improved >=.3s:",n,"seconds removed",round(s,1),"delay gone entirely",full)
print("start of c after a's deck was free, median s",round(sorted(r[2][1]-r[0][2] for r in rows)[len(rows)//2],2))
