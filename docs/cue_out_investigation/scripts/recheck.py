"""The faster scan must give the recorded results on real files."""
import json,glob,os,sys
R="/path/to/checkout"; sys.path[:0]=[R,R+"/docs/cue_out_investigation/prototype"]; os.environ["DJANGO_SETTINGS_MODULE"]="isadoraair.settings"
from integrate import analyze
S={o["id"]:o for n in("","2") for o in json.load(open(f"results/selection{n}.json"))}
M=[m for f in sorted(glob.glob("results/measure?.jsonl")+glob.glob("results/second?.jsonl")) for m in map(json.loads,open(f)) if "error" not in m]
part=int(sys.argv[1]); n=bad=0
for m in M[part::3]:
    if m["duration"]>700: continue
    _,s=analyze(S[m["id"]]["path"],m["ch"]); n+=1
    if {str(k):round(v,3) for k,v in s.ends().items()}!=m["ladder"]: bad+=1; print("DIFFERS",m["id"])
print("part",part,"files",n,"different",bad)
