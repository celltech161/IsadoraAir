import csv,json,glob,collections as C
T={}
for l in open("results/tracks.jsonl"):
    t=json.loads(l); T[t["id"]]=t
R=[r for f in sorted(glob.glob("results/census?.csv")) for r in csv.DictReader(open(f))]
print(C.Counter((r["status"],r["version"],r["trusted_source"]) for r in R))
ok=[r for r in R if r["status"]=="ok"]
for r in ok:
    for k in r:
        if k.startswith("tail") or k in("last_db","window","gap_len","gap_at","peak_db","analysis_duration"): r[k]=float(r[k])
print("n",len(ok),"window",C.Counter(r["window"] for r in ok).most_common(6))
L=["tail120","tail100","tail90","tail80","tail70","tail60"]
for grp,sel in (("all",ok),("v3 (D4-P)",[r for r in ok if r["version"]=="3"]),("older",[r for r in ok if r["version"]!="3"])):
    print(grp,len(sel))
    for k in L:
        v=sorted(r[k] for r in sel)
        if v: print("  ",k,"share >=0.25s %.1f%% >=0.5 %.1f%% >=1 %.1f%% >=2 %.1f%% >=5 %.1f%% >=10 n=%d"%(*[100*sum(x>=q for x in v)/len(v) for q in (.25,.5,1,2,5)],sum(x>=10 for x in v)),"median",v[len(v)//2],"p95",v[int(.95*len(v))],"max",v[-1])
print("floor-only last level",sum(r["last_db"]<=-120 for r in ok),"between -120 and -90",sum(-120<r["last_db"]<=-90 for r in ok))
cat=C.defaultdict(list)
for r in ok: cat[T[int(r["id"])]["cat"]].append(r["tail90"])
print("by category: n, share>=1s, mean"); 
for c,v in sorted(cat.items(),key=lambda x:-sum(x[1])/len(x[1]))[:22]: print("  ",c,len(v),"%.0f%%"%(100*sum(x>=1 for x in v)/len(v)),round(sum(v)/len(v),2))
print("false endings (>=2s inside)",sum(r["gap_len"]>=2 for r in ok),">=5s",sum(r["gap_len"]>=5 for r in ok))
print("no Next Start among ok",sum(T[int(r["id"])]["ns"] is None for r in ok))
d=[(r["tail120"]-r["tail90"]) for r in ok]; print("tail90 longer than tail120 by >0.1s:",sum(x<-.1 for x in d))
print("next start after start of tail90:",sum((T[int(r["id"])]["ns"] or 0)>r["analysis_duration"]-r["tail90"]+.06 for r in ok))
