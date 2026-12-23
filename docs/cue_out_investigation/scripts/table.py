import json,glob,collections as C
S={o["id"]:o for o in json.load(open("results/selection.json"))}
M=[json.loads(l) for f in sorted(glob.glob("results/measure?.jsonl")) for l in open(f)]
print("errors",[m for m in M if "error" in m]); M=[m for m in M if "error" not in m]
print(C.Counter((m["codec"],m["ch"],m["rate"],m["bits"]) for m in M))
L=("None","-100","-90","-80","-70")
print("cue out set by threshold",{l:sum(m["cue"][l] is not None for m in M) for l in L},"of",len(M))
print("excluded seconds, sum",{l:round(sum(m["duration"]-m["cue"][l] for m in M if m["cue"][l])) for l in L})
for l in("-100","-90","-80","-70"):
    d=[(round(m["peak"][l]-m["rms"][l],2),m["id"]) for m in M]; print("peak later than RMS",l,"median",sorted(d)[len(d)//2][0],">.25s:",sorted([x for x in d if x[0]>.25],reverse=True)[:8],"n",sum(x[0]>.25 for x in d))
    d=[(round(m["peak"][l]-m["reduced"][l],2),m["id"]) for m in M]; print("   native peak later than reduced RMS (reduced would cut early)",l,"n>.1",sum(x[0]>.1 for x in d),"n>.5",sum(x[0]>.5 for x in d),sorted(d,reverse=True)[:6],"earlier <-.1:",sum(x[0]<-.1 for x in d))
z=[m for m in M if m["reduced"]["-119.9"]<m["peak"]["None"]-.1]; print("reduced says digital silence while native is not (>0.1s):",len(z),"max",max(round(m["peak"]["None"]-m["reduced"]["-119.9"],2) for m in z) if z else 0)
print("tail type: native exact silence >=.5s",sum(m["duration"]-m["peak"]["None"]>=.5 for m in M))
g=C.defaultdict(list)
for m in M: g[S[m["id"]]["group"]].append(m)
for k,v in g.items():
    print("\n##",k)
    for m in v:
        o=S[m["id"]]; print(m["id"],o["cat"][:14],(o["artist"]+" - "+o["title"])[:44],m["codec"],m["ch"],m["rate"],"| CI",round(o["ci"] or 0,2),"NS",round(o["ns"],2),"EOF",m["duration"],"|",*[("%.2f"%m["cue"][l] if m["cue"][l] else "-") for l in L],"| cache90",o["cache"]["tail90"])
