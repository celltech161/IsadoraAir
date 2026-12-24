"""``compare.py A.json B.json``: how many files gave the same values, with which outcomes and programs."""
import json
import sys
from collections import Counter

a, b = (json.load(open(name)) for name in sys.argv[1:])
assert len(a) == len(b)
print(len(a), "files; same values", sum(bool(x["measures"]) and x["measures"] == y["measures"] for x, y in zip(a, b)),
      "; same programs", sum(x["programs"] == y["programs"] for x, y in zip(a, b)),
      "; untouched", all(x["untouched"] for x in a + b))
print("  ", Counter(((x["outcome"], x["completeness"]), (y["outcome"], y["completeness"])) for x, y in zip(a, b)))
