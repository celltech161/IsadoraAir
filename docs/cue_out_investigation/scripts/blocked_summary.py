"""How long did an element that was due wait because the deck of the item before last had not ended?"""
import json,csv,glob,collections as C
T={}
for l in open("results/tracks.jsonl"):
    t=json.loads(l); T[t["id"]]=t
Z={int(r["id"]):r for f in glob.glob("results/census?.csv") for r in csv.DictReader(open(f)) if r["status"]=="ok"}
P=[json.loads(l) for l in open("results/plays.jsonl")][1:]
print("plays",len(P),C.Counter(p[4] for p in P),C.Counter(p[3] for p in P).most_common(5))
P=[p for p in P if p[2]]
blocked=[];gain=C.Counter();lat=[]
for a,b,c in zip(P,P[1:],P[2:]):
    tb=T.get(b[0]); ta=T.get(a[0])
    if not tb or not ta: continue
    if not (a[1]<b[1]<c[1]) or a[2]<b[1]: continue        # a still sounding when b began
    length=b[2]-b[1]
    due=b[1]+(tb["ns"] if tb["ns"] is not None else tb["duration"])   # when b's Next Start is reached
    if a[2]>due+.3 and c[1]>=a[2]-.3 and c[1]-a[2]<3:
        wait=c[1]-max(due,b[1])
        z=Z.get(a[0]); tail=float(z["tail90"]) if z else 0.0
        t70=float(z["tail70"]) if z else 0.0
        blocked.append((wait,tail,t70,a[0],b[0],c[0],b[2]<a[2]))
print("triples",len(P)-2,"overlapped first pair",sum(1 for a,b in zip(P,P[1:]) if a[2]>b[1]))
w=sorted(x[0] for x in blocked)
if w:
    print("c waited for a's deck:",len(w),"per day",round(len(w)/30,1),"median",round(w[len(w)//2],2),"p90",round(w[int(.9*len(w))],2),"max",round(w[-1],2),"sum s",round(sum(w)))
    for n,k in (("-90",1),("-70",2)): 
        g=[min(x[0],x[k]) for x in blocked]; print("removable with tail at",n,"n>=.3s",sum(v>=.3 for v in g),"sum s",round(sum(g)),"median of those",round(sorted(v for v in g if v>=.3)[len([v for v in g if v>=.3])//2],2) if any(v>=.3 for v in g) else None)
    print("b had already ended (dead air possible):",sum(x[6] for x in blocked))
    print("kinds of b",C.Counter(T[x[4]]["cat"] for x in blocked).most_common(12))
    print("worst",[tuple(round(v,1) if isinstance(v,float) else v for v in x) for x in sorted(blocked,reverse=True)[:12]])
sh=[(b[2]-b[1]) for b in P if T.get(b[0]) and (T[b[0]]["duration"] or 0)<10]; print("plays of items under 10s:",len(sh))
