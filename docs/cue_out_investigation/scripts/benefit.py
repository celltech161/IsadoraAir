import json,glob,collections as C
S={o["id"]:o for o in json.load(open("results/selection2.json"))}
M={m["id"]:m for f in glob.glob("results/second?.jsonl") for m in map(json.loads,open(f))}
print("errors",[m for m in M.values() if "error" in m])
R=[M[i] for i,o in S.items() if o["group"]=="random" and "error" not in M[i]]
L=("None","-100","-90","-80","-70")
print("RANDOM library sample n",len(R))
for l in L:
    v=[m["duration"]-m["cue"][l] if m["cue"][l] is not None else 0 for m in R]; print("  ",l,"gets a Cue Out %.0f%%"%(100*sum(x>0 for x in v)/len(v)),"mean s cut %.2f"%(sum(v)/len(v)),"median of those",round(sorted(x for x in v if x)[sum(x>0 for x in v)//2],2) if any(v) else None,"max",round(max(v),1))
print("   cache said tail90>=.5:",sum(S[m["id"]]["cache"]["tail90"]>=.5 for m in R),"native peak agrees (-90, >=.5):",sum(S[m["id"]]["cache"]["tail90"]>=.5 and m["duration"]-m["peak"]["-90"]>=.5 for m in R))
for m1 in(.25,.5,1,2): print("   min",m1,"share with -90 tail",round(100*sum(m["duration"]-m["peak"]["-90"]>=m1+.05 for m in R)/len(R)),"%")
D=[2**0.5 and round(m["duration"]-m["peak"]["None"],2) for m in R]
print("   exact digital silence >=.5s: %.0f%%"%(100*sum(d>=.5 for d in D)/len(D)))
B=json.load(open("results/blocked.json")); print("BLOCKED hand-offs",len(B),"wait sum",round(sum(b["wait"] for b in B),1))
for l in L:
    g=[]
    for b in B:
        m=M.get(b["a"]); 
        if not m or "error" in m: continue
        cut=m["duration"]-m["cue"][l] if m["cue"][l] is not None else 0; g.append((min(cut,b["wait"]),b))
    print("  ",l,"shortened >=.3s:",sum(x[0]>=.3 for x in g),"removed s",round(sum(x[0] for x in g),1),"of dead-air cases",sum(x[0]>=.3 and x[1]["b_ended"] for x in g),"/",sum(x[1]["b_ended"] for x in g))
print("best -90:",sorted(((round(min(M[b["a"]]["duration"]-(M[b["a"]]["cue"]["-90"] or 1e9),b["wait"]),2),b["a"],b["b"]) for b in B if M.get(b["a"],{}).get("cue",{}).get("-90")),reverse=True)[:10])
