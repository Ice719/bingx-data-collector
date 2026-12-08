#!/usr/bin/env bash
# 盤口 session 結束後產出當晚報告 → reports/book_<ET日期>.md（由 commit_push 一併提交；2026-12-09 裁決：每晚報告落 repo）。
#   session_report.sh <run_id>
# 只對「該 run_id 的 scheduled_window 且 status=completed」產出；DST 雙胞胎中未開火的那一個、或失敗/降級前中止者 → 不產出（rc=0）。
# 報告失敗只記 WARN，不影響收集器 rc 與資料提交。
set -u
RID="$1"
ET=$(python3 - "$RID" <<'PY'
import json, sys
rid = sys.argv[1]
d = ""
try:
    for line in open("data/book_depth/_sessions.jsonl"):
        r = json.loads(line)
        if r.get("run_id") == rid and r.get("mode") == "scheduled_window" and r.get("status") == "completed":
            d = r.get("session_et_date", "")
except OSError:
    pass
print(d)
PY
)
if [ -z "$ET" ]; then echo "session_report: no completed scheduled_window row for $RID → skip"; exit 0; fi
mkdir -p reports
if python3 scripts/book_summary.py "$ET" --run-id-prefix "$RID" --md "reports/book_$ET.md" >/dev/null; then
  echo "session_report: reports/book_$ET.md"
else
  echo "WARN session_report failed for $RID ($ET)"
fi
exit 0
