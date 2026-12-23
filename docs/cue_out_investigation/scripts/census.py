"""Read-only census of trailing quiet in the existing waveform caches. Usage: census.py part parts out.csv < tracks.jsonl"""
import csv,json,os,sys
part,parts,out=int(sys.argv[1]),int(sys.argv[2]),sys.argv[3]
LV=(-120.0,-100.0,-90.0,-80.0,-70.0,-60.0)
w=csv.writer(open(out,"w"))
w.writerow(["id","status","version","trusted_source","window","duration_db","analysis_duration","points","last_db","peak_db"]+[f"tail{int(-l)}" for l in LV]+["fade_26_to_70","gap_len","gap_at","disp_zero_tail"])
for n,line in enumerate(sys.stdin):
    if n%parts!=part: continue
    t=json.loads(line)
    try: p=json.load(open(f"/srv/isadoraair/waveforms/{t['id']}.json"))
    except FileNotFoundError: w.writerow([t["id"],"missing"]); continue
    except ValueError: w.writerow([t["id"],"unreadable"]); continue
    T,D=p.get("envelope_times"),p.get("envelope_db")
    if not T or not D or len(T)!=len(D): w.writerow([t["id"],"no_envelope",p.get("schema_version")]); continue
    win=(p.get("analysis") or {}).get("window_seconds") or (T[1]-T[0] if len(T)>1 else 0.05)
    end=p.get("analysis_duration") or t["duration"] or T[-1]+win/2
    src=p.get("source"); ok=0
    if src and p.get("audio_identity"):
        try: s=os.stat(t["path"],follow_symlinks=False); ok=int((s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)==(src["ino"],src["size"],src["mtime_ns"],src["ctime_ns"]) and src["path"]==t["path"])
        except (OSError,KeyError): ok=0
    N=len(D); tails=[]; last={}
    for l in LV:
        i=N-1
        while i>=0 and D[i]<=l: i-=1
        last[l]=i; tails.append(round(end-(T[i]+win/2),2) if i>=0 else round(end,2))
        if i==N-1: tails[-1]=0.0
    i=N-1
    while i>=0 and D[i]<=-26: i-=1
    fade=round(T[last[-70.0]]-T[i],2) if i>=0 and last[-70.0]>=0 else ""
    # longest internal run at or below -60 dB that later material above -45 dB follows
    best=(0,0.0); start=None; lim=-1
    for j in range(N-1,-1,-1):
        if D[j]>-45: lim=j; break
    first=next((j for j in range(N) if D[j]>-45),N)
    for j in range(first,lim+1):
        if D[j]<=-60:
            if start is None: start=j
        elif start is not None:
            if j-start>best[0]: best=(j-start,T[start])
            start=None
    S=[max(a,b) for a,b in zip(p.get("samples_left") or [],p.get("samples_right") or [])]
    z=0
    for v in reversed(S):
        if v: break
        z+=1
    w.writerow([t["id"],"ok",p.get("schema_version"),ok,win,t["duration"],round(end,3),N,round(D[-1],1),round(max(D),1)]+tails+[fade,round(best[0]*win,2),round(best[1],2),round(z*end/len(S),2) if S else ""])
