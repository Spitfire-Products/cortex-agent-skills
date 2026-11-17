#!/usr/bin/env python3
"""
session-split.py — split a Claude Code session transcript (JSONL) at its auto-compaction points into compressed, indexed parts
(operator 2026-11-15: "Build the session splitter first and split up the files then we will look at zipping").

A compaction writes a `system` record with subtype `compact_boundary`, followed by a `user` record with `isCompactSummary: true` (the
summary the next context starts from). Each part starts AT a boundary (part 0 = the start of the session up to the first boundary), so every
part after the first opens with its own summary.

Output (default .claude/session-archive/<session-id>/):
  part-000.jsonl.gz … part-NNN.jsonl.gz   each part's bytes exactly as in the original, gzip-compressed
  index.json                              per part: lines, byte range, sha256 + size of the raw bytes, first/last timestamp, record counts,
                                          first user prompt (200 chars), the boundary's trigger + token counts, the summary (600 chars)
  index.md                                the same as a table a person reads
The ORIGINAL file is never modified. A verify pass decompresses every part and checks that their concatenation is byte-identical to the
original (sha256) before it reports success.

Safety:
  - streams line by line (a 900 MB file never sits in memory);
  - refuses a file modified in the last 30 minutes (a live session) unless --closed-only, which splits only up to the LAST boundary
    (the open tail is left for Claude Code to keep appending to);
  - refuses when the estimated output would leave less than --min-free-mb (default 800) of workspace quota (EDQUOT 11-14);
  - never prints record contents to stdout except the short index fields.
Usage: session-split.py <session.jsonl> [--out DIR] [--closed-only] [--min-free-mb N] [--level 6]
"""
import argparse, gzip, hashlib, json, os, sys, time

QGROUP = '/sys/fs/btrfs/dc454e66-938a-4d85-abfb-71f7c0176a2f/qgroups/1_1'
WORKSPACE = '$WORKSPACE'


def free_mb():
    try:
        mx = int(open(os.path.join(QGROUP, 'max_referenced')).read()); ref = int(open(os.path.join(QGROUP, 'referenced')).read())
        return (mx - ref) // 1048576
    except Exception:
        st = os.statvfs(WORKSPACE); return st.f_bavail * st.f_frsize // 1048576


def text_of(msg):
    c = (msg or {}).get('content')
    if isinstance(c, str): return c
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str): return b['text']
    return ''


def is_real_prompt(r):
    """A person's prompt: a user record that is not a compaction summary, not a tool result, not meta/system-injected."""
    if r.get('type') != 'user' or r.get('isCompactSummary') or r.get('isMeta') or r.get('isSidechain'): return False
    c = (r.get('message') or {}).get('content')
    if isinstance(c, list) and any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in c): return False
    t = text_of(r.get('message')).strip()
    return bool(t) and not t.startswith('<') and not t.startswith('[Request interrupted')


def find_last_boundary_offset(path):
    last = None; off = 0
    with open(path, 'rb') as fh:
        for line in fh:
            if b'"compact_boundary"' in line:
                try:
                    if json.loads(line).get('subtype') == 'compact_boundary': last = off
                except Exception: pass
            off += len(line)
    return last


def new_part(idx, out, level, line_no, off):
    p = os.path.join(out, f'part-{idx:03d}.jsonl.gz')
    return {'idx': idx, 'path': p, 'gz': gzip.open(p, 'wb', compresslevel=level), 'sha': hashlib.sha256(),
            'meta': {'part': idx, 'file': os.path.basename(p), 'line_start': line_no, 'byte_start': off, 'records': {},
                     'first_ts': None, 'last_ts': None, 'first_prompt': None, 'boundary': None, 'summary': None, 'raw_bytes': 0}}


def close_part(cur, line_no, off):
    cur['gz'].close()
    m = cur['meta']; m['line_end'] = line_no - 1; m['byte_end'] = off; m['sha256'] = cur['sha'].hexdigest()
    m['gz_bytes'] = os.path.getsize(cur['path'])
    return m


def split(path, out, level, stop_at):
    os.makedirs(out, exist_ok=True)
    whole = hashlib.sha256(); parts = []; idx = 0; off = 0; line_no = 0
    cur = new_part(idx, out, level, 0, 0)
    expect_summary = False
    with open(path, 'rb') as fh:
        for line in fh:
            if stop_at is not None and off >= stop_at: break
            try: rec = json.loads(line)          # every line: record counts + timestamps need it
            except Exception: rec = None         # a torn last line (crashed write) is kept as bytes, just not counted
            if rec is not None and rec.get('type') == 'system' and rec.get('subtype') == 'compact_boundary' and line_no > 0:
                parts.append(close_part(cur, line_no, off)); idx += 1
                cur = new_part(idx, out, level, line_no, off)
            m = cur['meta']
            if rec is not None:
                t = rec.get('type') or '?'; m['records'][t] = m['records'].get(t, 0) + 1
                ts = rec.get('timestamp')
                if isinstance(ts, str):
                    m['first_ts'] = m['first_ts'] or ts; m['last_ts'] = ts
                if rec.get('type') == 'system' and rec.get('subtype') == 'compact_boundary':
                    cm = rec.get('compactMetadata') or {}
                    m['boundary'] = {k: cm.get(k) for k in ('trigger', 'preTokens', 'postTokens', 'durationMs')}
                    expect_summary = True
                elif expect_summary and rec.get('isCompactSummary'):
                    m['summary'] = text_of(rec.get('message'))[:600]; expect_summary = False
                elif m['first_prompt'] is None and is_real_prompt(rec):
                    m['first_prompt'] = text_of(rec.get('message')).strip().replace('\n', ' ')[:200]
            cur['gz'].write(line); cur['sha'].update(line); whole.update(line); m['raw_bytes'] += len(line)
            off += len(line); line_no += 1
    parts.append(close_part(cur, line_no, off))
    return parts, whole.hexdigest(), off, line_no


def verify(parts, out, expect_sha):
    h = hashlib.sha256()
    for m in parts:
        ph = hashlib.sha256()
        with gzip.open(os.path.join(out, m['file']), 'rb') as g:
            while True:
                b = g.read(1 << 20)
                if not b: break
                h.update(b); ph.update(b)
        if ph.hexdigest() != m['sha256']: return False, f"part {m['part']} sha mismatch"
    return h.hexdigest() == expect_sha, 'concatenation sha256 ' + ('matches' if h.hexdigest() == expect_sha else 'DIFFERS from') + ' the original'


def write_index(out, src, parts, total_bytes, total_lines, sha, closed_only):
    idx = {'source': src, 'source_bytes': os.path.getsize(src), 'split_bytes': total_bytes, 'split_lines': total_lines,
           'source_sha256_of_split_range': sha, 'closed_only': closed_only, 'created': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
           'parts': parts}
    json.dump(idx, open(os.path.join(out, 'index.json'), 'w'), indent=1)
    rows = ['| part | lines | raw MB | gz MB | from | to | compaction (pre→post tokens) | first prompt |', '|---|---|---|---|---|---|---|---|']
    for m in parts:
        b = m['boundary'] or {}
        comp = f"{b.get('trigger', '')} {b.get('preTokens', '')}→{b.get('postTokens', '')}" if b else 'session start'
        fp = (m['first_prompt'] or '').replace('|', '/')[:90]
        rows.append(f"| {m['part']:03d} | {m['line_start']}–{m['line_end']} | {m['raw_bytes'] / 1e6:.1f} | {m['gz_bytes'] / 1e6:.1f} | "
                    f"{(m['first_ts'] or '')[:16]} | {(m['last_ts'] or '')[:16]} | {comp} | {fp} |")
    head = (f"# Session {os.path.basename(src)} — {len(parts)} parts\n\nSource {idx['source_bytes'] / 1e6:.1f} MB (split range "
            f"{total_bytes / 1e6:.1f} MB, {total_lines} lines){' — closed segments only, open tail left in place' if closed_only else ''}.\n"
            f"Each part after the first starts at a compaction boundary; its summary is in index.json (`summary`, 600 chars).\n\n")
    open(os.path.join(out, 'index.md'), 'w').write(head + '\n'.join(rows) + '\n')


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('session'); ap.add_argument('--out'); ap.add_argument('--closed-only', action='store_true')
    ap.add_argument('--min-free-mb', type=int, default=800); ap.add_argument('--level', type=int, default=6)
    a = ap.parse_args()
    src = os.path.abspath(a.session)
    if not os.path.isfile(src): sys.exit(f'no such file: {src}')
    sid = os.path.basename(src).removesuffix('.jsonl')
    out = os.path.abspath(a.out or os.path.join(WORKSPACE, '.claude', 'session-archive', sid))
    age_min = (time.time() - os.path.getmtime(src)) / 60
    stop_at = None
    if age_min < 30:
        if not a.closed_only: sys.exit(f'refused: {sid} was written {age_min:.0f} min ago (a live session). Use --closed-only to split up to its last compaction.')
        stop_at = find_last_boundary_offset(src)
        if not stop_at: sys.exit('refused: live session with no compaction yet — nothing closed to split')
    if os.path.exists(os.path.join(out, 'index.json')): sys.exit(f'refused: {out} already holds a split (remove it first to redo)')
    est = (stop_at or os.path.getsize(src)) / 1048576 / 5.0   # transcripts compress ~6-10x; budget at 5x
    have = free_mb()
    if have - est < a.min_free_mb: sys.exit(f'refused: about {est:.0f} MB of output would leave {have - est:.0f} MB free (< {a.min_free_mb} MB)')
    t0 = time.time()
    parts, sha, nbytes, nlines = split(src, out, a.level, stop_at)
    ok, why = verify(parts, out, sha)
    write_index(out, src, parts, nbytes, nlines, sha, stop_at is not None)
    gz = sum(m['gz_bytes'] for m in parts)
    print(f'{"OK" if ok else "VERIFY FAILED"}: {sid} → {len(parts)} parts in {out}  ({nbytes / 1e6:.1f} MB → {gz / 1e6:.1f} MB gz, '
          f'{time.time() - t0:.0f} s; {why}). Original untouched.')
    sys.exit(0 if ok else 2)


if __name__ == '__main__':
    main()
