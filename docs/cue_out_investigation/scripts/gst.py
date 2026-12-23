"""Does GStreamer (which plays the file) put the last audible sample where ffmpeg (which measures it) does? Isolated decode to a pipe."""
import json,subprocess,glob,sys,math
import numpy as np
S={o["id"]:o for o in json.load(open("results/selection.json"))}
M={m["id"]:m for f in glob.glob("results/measure?.jsonl") for m in map(json.loads,open(f)) if "error" not in m}
ids=[i for i,m in M.items() if m["duration"]<420]
pick=[i for i in ids if m["codec"] !="flac"] if False else [i for i in ids if M[i]["codec"]!="flac"]+[i for i in ids if M[i]["codec"]=="flac"][:6]+[i for i in ids if M[i]["codec"]=="flac" and M[i]["ch"]==1][:3]
part=int(sys.argv[1])
for n,i in enumerate(dict.fromkeys(pick)):
    if n%3!=part: continue
    m=M[i]; g=subprocess.run(["gst-launch-1.0","-q","filesrc",f"location={S[i]['path']}","!","decodebin","!","audioconvert","!",f"audio/x-raw,format=S32LE,channels=2,rate={m['rate']},layout=interleaved","!","fdsink","fd=1"],capture_output=True).stdout
    a=np.frombuffer(g[:len(g)//8*8],"<i4").reshape(-1,2); p=np.maximum(a.max(axis=1).astype(np.int64),-a.min(axis=1).astype(np.int64)) if len(a) else np.zeros(0)
    k=np.nonzero(p>10**(-90/20)*2**31)[0]; end=(k[-1]+1)/m["rate"] if len(k) else 0
    print(json.dumps(dict(id=i,codec=m["codec"],profile=m["profile"],ch=m["ch"],rate=m["rate"],ff=m["peak"]["-90"],gst=round(end,3),delta=round(end-m["peak"]["-90"],3),len_delta=round(len(a)/m["rate"]-m["duration"],3))),flush=True)
