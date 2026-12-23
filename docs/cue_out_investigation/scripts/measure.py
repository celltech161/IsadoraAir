"""Measure the selection with the prototype on r0174's analyzer. Read-only on the media. measure.py part parts"""
import json,math,os,subprocess,sys
R="/path/to/checkout"; sys.path[:0]=[R,R+"/docs/cue_out_investigation/prototype"]
os.environ["DJANGO_SETTINGS_MODULE"]="isadoraair.settings"
import numpy as np
from integrate import analyze
from tail_scan import TailScan,cue_out,MONO_GAIN
LV=(-100,-90,-80,-70)
class Research(TailScan):
    """adds: last 10 ms RMS window above each level, native rate"""
    def __init__(s,rate,ch=2):
        super().__init__(rate,ch); s.w=rate//100; s.buf=b""; s.win=0; s.rms={l:0 for l in LV}; s.g=MONO_GAIN if ch==1 else 1
    def add(s,chunk):
        super().add(chunk); s.buf+=bytes(chunk); n=len(s.buf)//(8*s.w)
        if n<8: return
        a=np.frombuffer(s.buf,"<i4",n*s.w*2).reshape(n,s.w,2).astype(np.float32)/2**31; s.buf=s.buf[n*s.w*8:]
        p=np.einsum("ijk,ijk->ik",a,a).max(axis=1)/s.w
        for l in LV:
            i=np.nonzero(p>(10**(l/20)*s.g)**2)[0]
            if len(i): s.rms[l]=(s.win+int(i[-1])+1)/100
        s.win+=n
part,parts=int(sys.argv[1]),int(sys.argv[2])
for n,o in enumerate(sorted(json.load(open("results/selection.json")),key=lambda o:-o["len"])):
    if n%parts!=part: continue
    try:
        q=json.loads(subprocess.run(["ffprobe","-v","error","-select_streams","a:0","-show_entries","stream=codec_name,profile,channels,sample_rate,bits_per_raw_sample","-of","json",o["path"]],capture_output=True,text=True).stdout)["streams"][0]
        r,s=analyze(o["path"],q["channels"],scan_class=Research)
    except Exception as e: print(json.dumps(dict(id=o["id"],error=str(e)[:200]))); continue
    e=s.ends(); red={}
    for l in (-119.9,*LV):
        i=[k for k,d in enumerate(r.envelope_db) if d>l]; red[l]=round(r.times[i[-1]]+r.window_seconds/2,3) if i else 0
    print(json.dumps(dict(id=o["id"],codec=q["codec_name"],profile=q.get("profile"),ch=q["channels"],rate=int(q["sample_rate"]),bits=q.get("bits_per_raw_sample"),strategy=r.strategy,duration=round(s.duration,3),
      peak={str(l):round(e[l],3) for l in (None,*LV)},ladder={str(k):round(v,3) for k,v in e.items()},rms={str(l):s.rms[l] for l in LV},reduced={str(l):v for l,v in red.items()},
      cue={str(l):cue_out(e,s.duration,l,not_before=o["ns"] or 0) for l in (None,*LV)})),flush=True)
