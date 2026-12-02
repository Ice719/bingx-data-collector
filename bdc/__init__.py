import json
from pathlib import Path

WATCHLIST = json.loads((Path(__file__).resolve().parent.parent / "watchlist.json").read_text())
