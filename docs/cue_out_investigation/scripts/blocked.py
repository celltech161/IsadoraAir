import json
from datetime import timedelta
from django.utils import timezone
from library.models import *
since=timezone.now()-timedelta(days=30)
q=PlayEvent.objects.filter(started_at__gte=since).order_by("started_at","pk").values_list("track_id","started_at","ended_at","source","duration_evidence_state","category_kind","log_item_id_snapshot","duration_played_seconds")
print(json.dumps({"now":timezone.now().timestamp()}))
for x in q: print(json.dumps([x[0],x[1].timestamp(),x[2].timestamp() if x[2] else None,*x[3:]]))
