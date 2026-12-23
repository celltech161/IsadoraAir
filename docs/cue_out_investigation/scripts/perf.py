"""One analysis per process, alternating plain r0174 and r0174 + prototype. perf.py worker id mode | perf.py"""
import json,os,resource,statistics as st,subprocess,sys,time
R="/path/to/checkout"
S={o["id"]:o for o in json.load(open("results/selection.json"))}
if len(sys.argv)>1:
    sys.path[:0]=[R,R+"/docs/cue_out_investigation/prototype"]; os.environ["DJANGO_SETTINGS_MODULE"]="isadoraair.settings"
    from integrate import analyze
    from library.services import audio_identity,stereo_analysis
    import numpy
    o=S[int(sys.argv[2])]; p=o["path"]; t=time.perf_counter(); c=time.process_time()
    if sys.argv[3]=="plain": stereo_analysis.analyze(p,audio_identity.stat_source(p),4410,.05,1000)
    else: analyze(p,2)
    s,k=resource.getrusage(resource.RUSAGE_SELF),resource.getrusage(resource.RUSAGE_CHILDREN)
    print(json.dumps([time.perf_counter()-t,time.process_time()-c,k.ru_utime+k.ru_stime,s.ru_maxrss/1024])); sys.exit()
for i,n in ((5421,7),(885,7),(33353,7),(1169,7),(30748,5),(22568,5),(37911,3),(35654,3)):
    v={"plain":[],"scan":[]}
    for k in range(n+1):
        for m in (("plain","scan") if k%2 else ("scan","plain")):
            x=json.loads(subprocess.run([sys.executable,"-B",__file__,"worker",str(i),m],capture_output=True,text=True,check=True).stdout.splitlines()[-1])
            if k: v[m].append(x)
    a,b=[[round(st.median(x[j] for x in v[m]),3) for j in range(4)] for m in("plain","scan")]
    print(i,S[i]["cat"],round(S[i]["len"]),"s | wall",a[0],b[0],"| python cpu",a[1],b[1],"| ffmpeg cpu",a[2],b[2],"| MB",a[3],b[3],flush=True)
