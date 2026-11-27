"""Merge evaluation shards: python scripts/merge_shards.py out.json shard1.json shard2.json ..."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from channelwatch.run import summarize  # noqa: E402

results = [r for p in sys.argv[2:] for r in json.loads(Path(p).read_text())["results"]]
s = summarize(results)
Path(sys.argv[1]).write_text(json.dumps({"summary": s, "results": results}, indent=1, default=str))
print(json.dumps(s, indent=1))
