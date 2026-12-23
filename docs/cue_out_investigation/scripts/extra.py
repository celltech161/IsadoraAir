import json,csv,glob,collections as C
T={}
for l in open("results/tracks.jsonl"):
    t=json.loads(l); T[t["id"]]=t
Z={int(r["id"]):r for f in glob.glob("results/census?.csv") for r in csv.DictReader(open(f)) if r["status"]=="ok"}
P=[p for p in (json.loads(l) for l in open("results/plays.jsonl")) if isinstance(p,list) and p[2]]
# items that ran to their end before the next began: their silent tail was dead air
g=[]
for b,c in zip(P,P[1:]):
    if b[0] in Z and -0.2<=c[1]-b[2]<=1.5:
        others=any(p[2]>b[2]-.2 and p is not b for p in P[max(0,P.index(b)-2):P.index(b)]) if False else False
        g.append((float(Z[b[0]]["tail90"]),float(Z[b[0]]["tail70"]),b[0]))
print("plays that ended before the next started:",len(g))
for k,n in((0,"-90"),(1,"-70")):
    v=[x[k] for x in g]; print(n,">=.25s",sum(x>=.25 for x in v),">=.5",sum(x>=.5 for x in v),">=1",sum(x>=1 for x in v),"sum s",round(sum(v)))
print(C.Counter(T[x[2]]["cat"] for x in g if x[0]>=.5).most_common(12))
print("top tracks",[(i,n,Z[i]["tail90"],T[i]["cat"],round(T[i]["duration"],1)) for i,n in C.Counter(x[2] for x in g if x[0]>=.5).most_common(12)])
# share of the total removable time by minimum tail length
v=sorted(float(r["tail90"]) for r in Z.values()); tot=sum(v)
for m in (.1,.25,.5,1,2): print("min tail",m,"tracks",sum(x>=m for x in v),"share of all removable time %.1f%%"%(100*sum(x for x in v if x>=m)/tot))
f=C.Counter()
for p in P:
    if p[0] in Z: f["n"]+=1; f["t"]+=float(Z[p[0]]["tail90"])
print("tail per play mean",round(f["t"]/f["n"],2))
