#!/usr/bin/env python3
"""usage-sync: feed aggregated slot session usage into CC Switch's usage DB.

Prototype for "all codex-auto-switch accounts' usage shown as ONE provider
card (codex-auto-switch) in CC Switch's Usage page":

- Incrementally parse every slot's rollout JSONL (~/codex-slots/*/sessions),
  exactly the logs Codex itself writes; no network calls, no token refresh.
- Import each request (token_count event) into CC Switch's tables:
  - proxy_request_logs: per-request detail with session_id (per-session
    drill-down), data_source='cas_slot_session', provider_id='codex-auto-switch'
  - session_usage_dedup: idempotency across re-runs
  - usage_daily_rollups: per-day/model aggregates the Usage page reads
- Field conventions mirror CC Switch's own codex_session importer
  (input_token_semantics=1: input_tokens includes cached; pricing_model='',
  costs computed from the model_pricing table).

CC Switch keeps its own ~/.codex/sessions imports untouched (data_source
'codex_session'), so nothing is double-counted.

Usage:
  python3 tools/usage-sync.py --dry-run            # parse + report, no writes
  python3 tools/usage-sync.py --limit-files 2      # small real batch
  python3 tools/usage-sync.py                      # full incremental sync
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

HOME = Path.home()
SLOTS_ROOT = Path(os.environ.get("CODEX_SLOTS_DIR", HOME / "codex-slots"))
CC_DB = HOME / ".cc-switch" / "cc-switch.db"
STATE_FILE = HOME / ".local/share/codex-auto-switch/usage-sync-state.json"
DEFAULT_PROVIDER = "codex-auto-switch"
DATA_SOURCE = "cas_slot_session"
PROVIDER_TYPE = "codex_session_slot"
INPUT_TOKEN_SEMANTICS = 1  # codex: input_tokens includes cached_input_tokens
MAX_LATENCY_SEC = 3600  # sanity bound for timestamp-gap latency estimates


def normalize_model(model):
    """Mirror CC Switch's model-id normalization (docs: 定价匹配规则)."""
    m = str(model or "").strip()
    if not m:
        return ""
    m = m.rsplit("/", 1)[-1].lower()
    m = m.split(":", 1)[0]
    m = m.replace("@", "-")
    m = m.removesuffix("[1m]")
    m = re.sub(r"-(?:20\d{2}-\d{2}-\d{2}|20\d{6})$", "", m)
    return m


def load_pricing(conn):
    out = {}
    try:
        for mid, i, o, cr, cw in conn.execute(
                "select model_id, input_cost_per_million, output_cost_per_million,"
                " cache_read_cost_per_million, cache_creation_cost_per_million"
                " from model_pricing"):
            try:
                out[str(mid).lower()] = (float(i), float(o), float(cr), float(cw))
            except (TypeError, ValueError):
                continue
    except sqlite3.Error:
        pass
    return out


def row_cost(pricing, model, inp, out_t, cr, cw):
    """(total_cost_usd, priced: bool) for one request row."""
    p = pricing.get(normalize_model(model))
    if not p:
        return 0.0, False
    pi, po, pcr, pcw = p
    total = (inp / 1e6 * pi + out_t / 1e6 * po
             + cr / 1e6 * pcr + cw / 1e6 * pcw)
    return round(total, 7), True


def parse_iso_ts(ts):
    try:
        return datetime.datetime.fromisoformat(
            str(ts).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


# ---------------- rollout parsing ----------------
def parse_rollout(fh, st):
    """Parse the newly-read lines of one rollout file (fh already seeked).

    st: per-file mutable state {seq, session_id, model, prev_ts}
    Yields dicts: {line_no(rel), ts, session_id, model, inp, cached,
    cache_w, out, latency_ms}. line_no is relative to the newly-read region
    and combined with the caller's base line for stable request ids.
    """
    rel = 0
    for raw in fh:
        rel += 1
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ts = parse_iso_ts(obj.get("timestamp"))
        typ = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        if typ == "session_meta":
            sid = payload.get("session_id") or payload.get("id")
            if sid:
                st["session_id"] = str(sid)
            if ts:
                st["prev_ts"] = ts
            continue
        if typ == "turn_context":
            if payload.get("model"):
                st["model"] = str(payload["model"])
            if ts:
                st["prev_ts"] = ts
            continue
        if typ != "event_msg" or payload.get("type") != "token_count":
            if ts:
                st["prev_ts"] = ts
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        usage = info.get("last_token_usage")
        if not isinstance(usage, dict):
            continue
        inp = int(usage.get("input_tokens") or 0)
        cached = int(usage.get("cached_input_tokens") or 0)
        cache_w = int(usage.get("cache_write_input_tokens") or 0)
        out_t = int(usage.get("output_tokens") or 0)
        if inp == 0 and out_t == 0 and cached == 0 and cache_w == 0:
            if ts:
                st["prev_ts"] = ts
            continue  # empty turn, not a billable request
        latency = 0
        if ts and st.get("prev_ts"):
            gap = (ts - st["prev_ts"]) * 1000
            if 0 <= gap <= MAX_LATENCY_SEC * 1000:
                latency = int(gap)
        if ts:
            st["prev_ts"] = ts
        st["seq"] += 1
        yield {
            "line_no": rel,
            "ts": ts,
            "session_id": st.get("session_id") or "",
            "model": st.get("model") or "",
            "inp": inp, "cached": cached, "cache_w": cache_w, "out": out_t,
            "latency_ms": latency,
        }


def slot_session_dirs(only_slots):
    dirs = []
    if not SLOTS_ROOT.is_dir():
        return dirs
    for d in sorted(SLOTS_ROOT.iterdir()):
        if not d.is_dir():
            continue
        if only_slots and d.name not in only_slots:
            continue
        sdir = d / "codex-home" / "sessions"
        if not sdir.is_dir():
            sdir = d / "sessions"  # shared rollout store sits at the top level
        if sdir.is_dir():
            dirs.append((d.name, sdir))
    return dirs


def find_rollouts(sdir):
    return sorted(sdir.glob("*/*/*/rollout-*.jsonl"))


def collect_jobs(only_slots):
    """[(slot, realpath)] — slot session dirs are symlinks to the shared
    global store, so dedupe by resolved path (first slot wins; with the
    global store a session's owning slot can't be told from the path)."""
    jobs = []
    seen = set()
    for slot, sdir in slot_session_dirs(only_slots):
        for p in find_rollouts(sdir):
            try:
                real = p.resolve()
            except OSError:
                real = p
            if real in seen:
                continue
            seen.add(real)
            jobs.append((slot, real))
    return jobs


# ---------------- CC Switch DB writes ----------------
def insert_rows(conn, rows, pricing, provider_id, batch=2000):
    """Insert rows in short transactions; returns (inserted, priced)."""
    inserted = 0
    priced = 0
    for i in range(0, len(rows), batch):
        ins, pr = _insert_batch(conn, rows[i:i + batch], pricing, provider_id)
        inserted += ins
        priced += pr
    return inserted, priced


def _insert_batch(conn, rows, pricing, provider_id):
    cur = conn.cursor()
    inserted = 0
    priced = 0
    rollups = {}
    cur.execute("BEGIN IMMEDIATE")
    try:
        for r in rows:
            request_id = r["request_id"]
            cur.execute("select 1 from session_usage_dedup"
                        " where data_source=? and request_id=?",
                        (DATA_SOURCE, request_id))
            if cur.fetchone():
                continue
            cur.execute("select 1 from proxy_request_logs where request_id=?",
                        (request_id,))
            if cur.fetchone():
                continue
            total, is_priced = row_cost(pricing, r["model"], r["inp"],
                                        r["out"], r["cached"], r["cache_w"])
            if is_priced:
                priced += 1
            cur.execute(
                "insert or ignore into proxy_request_logs ("
                " request_id, provider_id, app_type, model, request_model,"
                " pricing_model, input_tokens, output_tokens,"
                " cache_read_tokens, cache_creation_tokens,"
                " input_token_semantics,"
                " input_cost_usd, output_cost_usd, cache_read_cost_usd,"
                " cache_creation_cost_usd, total_cost_usd,"
                " latency_ms, status_code, error_message, session_id,"
                " provider_type, is_streaming, cost_multiplier, created_at,"
                " data_source, reasoning_effort, pricing_tier)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, provider_id, "codex", r["model"], r["model"], "",
                 r["inp"], r["out"], r["cached"], r["cache_w"],
                 INPUT_TOKEN_SEMANTICS,
                 0, 0, 0, 0, total,
                 r["latency_ms"], 200, None, r["session_id"],
                 PROVIDER_TYPE, 1, "1.0", r["created_at"],
                 DATA_SOURCE, "", None))
            if cur.rowcount:
                inserted += 1
                cur.execute(
                    "insert or ignore into session_usage_dedup"
                    " (data_source, request_id, semantic_id, has_entry_id)"
                    " values (?,?,?,0)",
                    (DATA_SOURCE, request_id, request_id))
                key = (r["date"], "codex", provider_id, r["model"],
                       r["model"], "")
                agg = rollups.setdefault(key, {
                    "n": 0, "ok": 0, "inp": 0, "out": 0, "cr": 0, "cw": 0,
                    "cost": 0.0, "lat": 0.0})
                agg["n"] += 1
                agg["ok"] += 1
                agg["inp"] += r["inp"]
                agg["out"] += r["out"]
                agg["cr"] += r["cached"]
                agg["cw"] += r["cache_w"]
                agg["cost"] += total
                agg["lat"] += r["latency_ms"]
        for (date, app, pid, model, req_model, pm), a in rollups.items():
            cur.execute(
                "insert into usage_daily_rollups (date, app_type, provider_id,"
                " model, request_model, pricing_model, request_count,"
                " success_count, input_tokens, output_tokens,"
                " cache_read_tokens, cache_creation_tokens, total_cost_usd,"
                " avg_latency_ms, input_token_semantics)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " on conflict(date, app_type, provider_id, model,"
                "            request_model, pricing_model) do update set"
                " request_count = request_count + excluded.request_count,"
                " success_count = success_count + excluded.success_count,"
                " input_tokens = input_tokens + excluded.input_tokens,"
                " output_tokens = output_tokens + excluded.output_tokens,"
                " cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,"
                " cache_creation_tokens = cache_creation_tokens + excluded.cache_creation_tokens,"
                " total_cost_usd = cast(cast(total_cost_usd as real)"
                "   + excluded.total_cost_usd as text),"
                " avg_latency_ms = case when (request_count + excluded.request_count) > 0"
                "   then (avg_latency_ms * request_count + excluded.avg_latency_ms)"
                "        / (request_count + excluded.request_count)"
                "   else excluded.avg_latency_ms end",
                (date, app, pid, model, req_model, pm, a["n"], a["ok"],
                 a["inp"], a["out"], a["cr"], a["cw"], repr(a["cost"]),
                 (a["lat"] / a["n"]) if a["n"] else 0.0,
                 INPUT_TOKEN_SEMANTICS))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return inserted, priced


# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="parse and report only; no DB writes")
    ap.add_argument("--slot", action="append", default=[],
                    help="restrict to slot dir name (repeatable; default all)")
    ap.add_argument("--limit-files", type=int, default=0,
                    help="max rollout files parsed this run (0 = all)")
    ap.add_argument("--max-days", type=int, default=30,
                    help="only import requests from the last N days"
                    " (0 = all history; skipped rows are never re-imported)")
    ap.add_argument("--db", default=str(CC_DB))
    ap.add_argument("--state", default=str(STATE_FILE))
    ap.add_argument("--provider-id", default=DEFAULT_PROVIDER)
    ap.add_argument("--debug", action="store_true",
                    help="print per-file parse stats")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"CC Switch DB not found: {db_path}", file=sys.stderr)
        return 2
    state_path = Path(args.state)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    files_state = state.setdefault("files", {})

    conn = None
    pricing = {}
    if not args.dry_run:
        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.execute("pragma busy_timeout = 30000")
        n = conn.execute(
            "select count(*) from providers where app_type='codex' and id=?",
            (args.provider_id,)).fetchone()[0]
        if not n:
            print(f"WARN: provider row '{args.provider_id}' (app codex) not"
                  " in CC Switch DB; rows still import but the Usage page"
                  " may not label them", file=sys.stderr)
        pricing = load_pricing(conn)

    only = set(args.slot)
    jobs = collect_jobs(only)
    if args.limit_files:
        jobs.sort(key=lambda jp: jp[1].stat().st_mtime, reverse=True)
        jobs = jobs[:args.limit_files]

    all_rows = []
    skipped_old = 0
    per_session = {}
    touched = {}
    max_age = (time.time() - 86400 * args.max_days) if args.max_days else 0
    for slot, path in jobs:
        key = str(path)
        fst = files_state.get(key) or {"offset": 0, "line": 0, "seq": 0}
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size < fst.get("offset", 0):
            fst = {"offset": 0, "line": 0, "seq": 0}  # truncated/rotated
        st = {"seq": fst.get("seq", 0), "session_id": "", "model": "",
              "prev_ts": None}
        new_rows = []
        new_offset = fst.get("offset", 0)
        consumed = 0
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(fst.get("offset", 0))
                for r in parse_rollout(fh, st):
                    r["line_abs"] = fst.get("line", 0) + r.pop("line_no")
                    new_rows.append(r)
                new_offset = fh.tell()
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(fst.get("offset", 0))
                consumed = sum(1 for _ in fh)
        except OSError as e:
            print(f"WARN read {path}: {e}", file=sys.stderr)
            continue
        touched[key] = {"offset": new_offset,
                        "line": fst.get("line", 0) + consumed,
                        "seq": st["seq"]}
        if args.debug:
            print(f"  DBG slot={slot} off0={fst.get('offset', 0)} "
                  f"+{consumed} lines, {len(new_rows)} events: {path.name}")
        for r in new_rows:
            sess = r["session_id"] or hashlib.sha1(key.encode()).hexdigest()[:12]
            # request_id from session + request content (NOT file/line):
            # resumed rollouts replay the parent session's history, so the
            # same logical request appears in several files and must dedup
            # by content; the token_count seq can also shift across forks.
            h = hashlib.sha1("|".join((
                str(r["ts"]), str(r["inp"]), str(r["cached"]),
                str(r["cache_w"]), str(r["out"]), r["model"],
            )).encode()).hexdigest()[:16]
            r["request_id"] = f"cas_slot:{sess}:{h}"
            r["slot"] = slot
            r["src"] = key
            ts = r["ts"]
            r["created_at"] = int(ts) if ts else int(time.time())
            r["date"] = datetime.datetime.fromtimestamp(
                r["created_at"]).strftime("%Y-%m-%d")
            if max_age and r["created_at"] < max_age:
                skipped_old += 1
                continue
            all_rows.append(r)
            agg = per_session.setdefault((slot, sess), {
                "model": r["model"], "n": 0, "inp": 0, "cached": 0,
                "out": 0, "last": ts})
            agg["n"] += 1
            agg["inp"] += r["inp"]
            agg["cached"] += r["cached"]
            agg["out"] += r["out"]
            if ts:
                agg["last"] = ts

    total_tok = sum(r["inp"] + r["cached"] + r["out"] for r in all_rows)
    print(f"slots scanned: {len(slot_session_dirs(only))}, files: {len(jobs)}, "
          f"new requests: {len(all_rows)}"
          + (f", skipped(>{args.max_days}d): {skipped_old}" if skipped_old else "")
          + f", tokens(total): {total_tok:,}")
    for (slot, sid), a in sorted(per_session.items()):
        print(f"  [{slot}] {sid} model={a['model'] or '?'} "
              f"req={a['n']} in={a['inp']:,}(cached {a['cached']:,}) "
              f"out={a['out']:,}")

    if args.dry_run:
        print("DRY-RUN: nothing written. Sample rows:")
        for r in all_rows[:3]:
            print("   ", json.dumps({k: r[k] for k in
                  ("request_id", "session_id", "model", "inp", "cached",
                   "out", "date", "created_at", "latency_ms")},
                  ensure_ascii=False))
        return 0

    if all_rows:
        backup = db_path.with_name(db_path.name + ".bak-cas-usage")
        if not backup.exists():
            import shutil
            shutil.copy2(db_path, backup)
            print(f"one-time DB backup: {backup}")
        inserted, priced = insert_rows(conn, all_rows, pricing,
                                       args.provider_id)
    else:
        inserted, priced = 0, 0
        print("nothing new to import")
    # advance the incremental state for fully-read files regardless of
    # insert count: the dedup table makes re-imports harmless.
    for k, v in touched.items():
        files_state[k] = v
    state["last_sync"] = time.time()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(state_path)
    print(f"inserted: {inserted} rows, priced: {priced}, "
          f"skipped(dup): {len(all_rows) - inserted}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
