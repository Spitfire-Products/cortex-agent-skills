#!/usr/bin/env bash
# handoff-extract.sh <session-id> — SESSION HANDOFF step 3 (resume-session §3b). Pulls, from an OLD Claude Code session JSONL, only the
# cheap derived artifacts a fresh session needs (never the whole file): the last N compaction summaries, the files touched since the last
# compaction boundary, and the last user prompts. Output: $WORKSPACE/.claude/handoff/<date>-<sid8>/ (durable, workspace disk).
set -euo pipefail
SID="${1:?usage: handoff-extract.sh <session-id> [n-summaries]}"; N="${2:-2}"
J=$(ls $WORKSPACE/.claude/projects/*/"$SID".jsonl 2>/dev/null | head -1); [ -f "$J" ] || { echo "no session $SID"; exit 1; }
OUT=$WORKSPACE/.claude/handoff/$(date +%Y-%m-%d)-${SID:0:8}; mkdir -p "$OUT"
txt='.message.content | if type=="string" then . else map(.text // "") | join("") end'
grep '"isCompactSummary":true' "$J" | tail -"$N" | jq -rR "fromjson? | \"=== compaction summary ===\n\" + ($txt)" > "$OUT/summaries.md"
# the segment after the LAST compaction boundary = the un-summarised tail
L=$(grep -n '"subtype":"compact_boundary"' "$J" | tail -1 | cut -d: -f1); L=${L:-1}
tail -n +"$L" "$J" | jq -rcR 'fromjson? | select(.type=="assistant").message.content[]? | select(.type=="tool_use") | .input.file_path // empty' | sort | uniq -c | sort -rn > "$OUT/files-touched-tail.txt"
tail -n +"$L" "$J" | jq -rcR 'fromjson? | select(.type=="user" and (.isMeta|not)).message.content | if type=="string" then . else empty end' | grep -v '^<' | tail -15 > "$OUT/last-user-prompts.txt"
{ echo "session: $SID"; echo "jsonl: $J"; echo "size: $(du -h "$J" | cut -f1)"; echo "compactions: $(grep -c '"subtype":"compact_boundary"' "$J")"; echo "extracted: $(date '+%F %I:%M %p %Z')"; } > "$OUT/README.txt"
ls -la "$OUT"; echo "HANDOFF_DIR=$OUT"
