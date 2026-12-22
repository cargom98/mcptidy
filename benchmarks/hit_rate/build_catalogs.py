"""Build catalogs (lists of IndexedTool dicts) from dumped tools/list output."""

import json
from pathlib import Path

D = Path(__file__).parent / "dump"
C = Path(__file__).parent / "catalogs"
C.mkdir(exist_ok=True)

def load(server, fname):
    out = []
    for t in json.load(open(D / fname)):
        out.append({
            "server": server, "name": t["name"], "description": t.get("description"),
            "input_schema": t.get("inputSchema") or {}, "title": t.get("title"),
        })
    return out

real_small_parts = [("filesystem", "fs.json"), ("github", "github.json"), ("memory", "memory.json"),
                    ("fetch", "fetch.json"), ("git", "git.json"), ("time", "time.json"),
                    ("sequential-thinking", "seqthink.json")]
small = [x for s, f in real_small_parts for x in load(s, f)]
large = small + load("playwright", "playwright.json")
mock62 = load("n60", "mock62.json")
mock102 = load("n100", "mock102.json")
for name, cat in [("real73", small), ("real98", large), ("mock62", mock62), ("mock102", mock102)]:
    json.dump(cat, open(C / f"{name}.json", "w"), indent=1)
    print(name, len(cat), sorted({t["server"] for t in cat}))
