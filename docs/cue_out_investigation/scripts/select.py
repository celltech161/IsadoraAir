import csv,json,glob,random
random.seed(20261222)
T={}
for l in open("results/tracks.jsonl"):
    t=json.loads(l); T[t["id"]]=t
Z=[]
for f in sorted(glob.glob("results/census?.csv")):
    for r in csv.DictReader(open(f)):
        if r["status"]!="ok": continue
        i=int(r["id"]); t=T[i]
        for k in list(r):
            if k.startswith("tail") or k in("gap_len","analysis_duration","last_db"): r[k]=float(r[k])
        r["fade"]=float(r["fade_26_to_70"] or 0); r["i"]=i; r["len"]=r["analysis_duration"]; r["cat"]=t["cat"]; r["fmt"]=t["fmt"]; Z.append(r)
pick={}
def take(name,rows,n,top=None):
    rows=[r for r in rows if r["i"] not in pick and r["len"]<=4000]
    if top: rows=sorted(rows,key=top,reverse=True)[:n]
    else: rows=random.sample(rows,min(n,len(rows)))
    for r in rows: pick[r["i"]]=name
S=[r for r in Z if r["len"]<900]
for i in (5421,885,2214,22082): 
    pick[i]="aired: tail before next item"
take("long silent tail",S,8,lambda r:r["tail120"])
take("near-silent tail",[r for r in S if r["tail120"]<.3],10,lambda r:r["tail90"])
take("low residual tail",[r for r in S if r["tail90"]<.3],6,lambda r:r["tail70"])
take("abrupt ending",[r for r in S if r["tail60"]==0 and r["len"]>60],7)
take("long fade",[r for r in S if r["tail60"]<30],7,lambda r:r["fade"])
take("short imaging",[r for r in S if r["cat"] in("Legal ID","Local Drops","Hourly Drops","Chill Imaging")],9)
take("announcement",[r for r in S if r["cat"].startswith("Wx") or r["cat"] in("Underwriters","PSA")],7)
take("false ending",S,8,lambda r:r["gap_len"])
take("classical/jazz",[r for r in S if r["cat"] in("Classical","Jazz")],6)
for f,n in(("m4a",8),("mp3",7),("mp2",3)): take("format "+f,[r for r in S if r["fmt"]==f],n)
take("other sample rate",[r for r in S if T[r["i"]]["sr"] not in(44100,None)],5)
take("long-form",[r for r in Z if 1500<r["len"]<=4000],4)
by={r["i"]:r for r in Z}
out=[dict(id=i,group=g,path=T[i]["path"],len=by[i]["len"],title=T[i]["title"],artist=T[i]["artist"],cat=T[i]["cat"],ci=T[i]["ci"],ns=T[i]["ns"],cache={k:by[i][k] for k in("version","tail120","tail90","tail80","tail70","gap_len")}) for i,g in pick.items()]
json.dump(out,open("results/selection.json","w"),indent=1); print(len(out),"files",round(sum(o["len"] for o in out)/60),"min of audio")
