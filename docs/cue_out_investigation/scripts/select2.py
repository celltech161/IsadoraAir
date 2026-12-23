import json,random,csv,glob,runpy,io,contextlib
random.seed(7)
with contextlib.redirect_stdout(io.StringIO()): g=runpy.run_path("scripts/blocked_summary.py")
T=g["T"]; Z=g["Z"]; B=g["blocked"]
json.dump([dict(wait=x[0],a=x[3],b=x[4],c=x[5],b_ended=x[6]) for x in B],open("results/blocked.json","w"))
ids={x[3]:"blocker" for x in B}
have={o["id"] for o in json.load(open("results/selection.json"))}
music=[i for i,r in Z.items() if float(r["analysis_duration"])<900]
for i in random.sample(music,150): ids.setdefault(i,"random")
json.dump([dict(id=i,group=k,path=T[i]["path"],len=float(Z[i]["analysis_duration"]),title=T[i]["title"],artist=T[i]["artist"],cat=T[i]["cat"],ci=T[i]["ci"],ns=T[i]["ns"],cache={"tail90":float(Z[i]["tail90"]),"tail120":float(Z[i]["tail120"])}) for i,k in ids.items()],open("results/selection2.json","w"))
print(len(ids),"blockers",len({x[3] for x in B}))
