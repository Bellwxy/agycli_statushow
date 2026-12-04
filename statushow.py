#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agy-statusline: Zero-inflation real-time context & compaction monitor for Antigravity CLI.

Reads the authoritative server-pushed CheckpointConfig.max_context_tokens directly
from ~/.gemini/antigravity-cli/conversations/<conversation_id>.db (Protobuf wire fields:
gen_metadata f1.f9.f10.f4 and executor_metadata f10.f2.f5), so any backend limit
change (e.g. 256K -> 512K -> 900K -> 1M) is reflected automatically on Turn 1
without hardcoding model limits.
"""

import glob
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import quote


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _display_width(text):
    clean = _ANSI_RE.sub("", text)
    w = 0
    for ch in clean:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _pack_lines(parts, sep, max_w):
    if not parts:
        return []
    sep_w = _display_width(sep)
    widths = [_display_width(p) for p in parts]
    total_w = sum(widths) + sep_w * (len(parts) - 1)
    if total_w <= max_w:
        return [sep.join(parts)], True

    line1 = [parts[0]]
    w1 = widths[0]
    split_idx = 1
    for i in range(1, len(parts)):
        if w1 + sep_w + widths[i] <= max_w:
            line1.append(parts[i])
            w1 += sep_w + widths[i]
            split_idx = i + 1
        else:
            break

    if split_idx >= len(parts):
        return [sep.join(line1)], w1 <= max_w

    line2 = parts[split_idx:]
    w2 = sum(widths[split_idx:]) + sep_w * (len(line2) - 1)
    return [sep.join(line1), sep.join(line2)], (w1 <= max_w and w2 <= max_w)


def _render_adaptive(tiers, sep, max_w):
    # 优先单行显示各降级档位，避免 TPS 等尾部字段被挤到第二行
    for parts in tiers:
        if not parts:
            continue
        lines, fits = _pack_lines(parts, sep, max_w)
        if fits and len(lines) == 1:
            return lines
    for parts in tiers:
        if not parts:
            continue
        lines, fits = _pack_lines(parts, sep, max_w)
        if fits:
            return lines
    lines, _ = _pack_lines(tiers[-1], sep, max_w)
    return lines


def fmt_tok(n):
    n = int(n or 0)
    if n >= 1000000:
        val = n / 1048576.0 if n % 1048576 == 0 else n / 1000000.0
        s = "{:.1f}".format(val)
        return (s[:-2] if s.endswith(".0") else s) + "M"
    if n >= 1000:
        s = "{:.1f}".format(n / 1000.0)
        return (s[:-2] if s.endswith(".0") else s) + "K"
    return str(n)


def fmt_tps(val):
    v = float(val or 0.0)
    return "{:.0f}".format(v) if v >= 100.0 else "{:.1f}".format(v)


def fmt_ttft(sec):
    s = float(sec or 0.0)
    if s < 1.0:
        return "{:.0f}ms".format(s * 1000.0)
    if s < 60.0:
        return "{:.1f}s".format(s)
    return "{:.0f}s".format(s)


def _parse_iso_ts(iso_str):
    """Parses an RFC3339 / ISO-8601 UTC timestamp string into Unix epoch seconds (Python 3.8+)."""
    if not iso_str or not isinstance(iso_str, str):
        return None
    s = iso_str.strip()
    if not s:
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _fmt_reset_eta(seconds):
    """Formats seconds until quota reset into a compact human-readable duration."""
    if seconds is None:
        return ""
    sec = int(seconds)
    if sec <= 0:
        return ""
    if sec >= 86400:
        days = sec // 86400
        hours = (sec % 86400) // 3600
        return "{}d{}h".format(days, hours) if hours > 0 else "{}d".format(days)
    if sec >= 3600:
        hours = sec // 3600
        mins = (sec % 3600) // 60
        return "{}h{}m".format(hours, mins) if mins > 0 else "{}h".format(hours)
    if sec >= 60:
        return "{}m".format(sec // 60)
    return "<1m"


def _fmt_quota_pct(frac):
    pct = max(0.0, min(1.0, float(frac))) * 100.0
    if pct >= 99.95:
        return "100%"
    if 0.0 < pct < 10.0:
        return "{:.1f}%".format(pct)
    return "{:.0f}%".format(pct)


def _quota_pool_key(bucket_id):
    bid = str(bucket_id or "").lower()
    if "argon" in bid:
        return "argon"
    if re.search(r"claude|gpt|openai|\b3p\b|third[_-]?party", bid):
        return "claude"
    if "gemini" in bid:
        return "gemini"
    return ""


def _model_quota_pool(model_name, available_pools):
    raw = str(model_name or "").strip()
    if not raw:
        return ""
    if re.match(r"^orchestrator\b", raw, re.I):
        m = re.search(r"\(([^)]+)\)", raw)
        if m and m.group(1).strip():
            raw = m.group(1).strip()
    low = raw.lower()
    if "argon" in low and (not available_pools or "argon" in available_pools):
        return "argon"
    if re.search(r"claude|gpt|openai|\b3p\b", low):
        return "claude"
    if re.search(r"gemini|orchestrator|argon", low):
        return "gemini"
    return ""


def _quota_window(bucket_id, info, reset_secs):
    win = str(info.get("window") or "").strip().lower()
    if win in ("5h", "weekly"):
        return win
    bid = str(bucket_id or "").lower()
    if re.search(r"weekly|week|\b7d\b", bid):
        return "weekly"
    if re.search(r"5h|5hr|5[_-]?hour|short|rolling", bid):
        return "5h"
    if reset_secs is not None:
        if reset_secs > 6 * 3600:
            return "weekly"
        if reset_secs > 0:
            return "5h"
    return ""


def resolve_quota_status(data, model_name, cache):
    """Extracts 5h and weekly quota buckets for the active model from the CLI payload."""
    raw_quota = data.get("quota")
    now = time.time()
    email = str(data.get("email") or "").strip().lower()
    cached_age = 0.0

    if isinstance(raw_quota, dict) and raw_quota:
        quota_map = raw_quota
        if email:
            prev_lq = cache.get("_last_quota")
            if (
                not isinstance(prev_lq, dict)
                or prev_lq.get("email") != email
                or prev_lq.get("quota") != raw_quota
                or (now - float(prev_lq.get("ts") or 0.0)) >= 60.0
            ):
                cache["_last_quota"] = {"email": email, "ts": round(now, 1), "quota": raw_quota}
    elif email:
        lq = cache.get("_last_quota")
        if (
            isinstance(lq, dict)
            and lq.get("email") == email
            and isinstance(lq.get("quota"), dict)
            and 0.0 <= (now - float(lq.get("ts") or 0.0)) < 300.0
        ):
            quota_map = lq["quota"]
            cached_age = max(0.0, now - float(lq.get("ts") or now))
        else:
            return None
    else:
        return None

    parsed = []
    for bucket_id, info in quota_map.items():
        if not isinstance(info, dict) or info.get("disabled") is True:
            continue

        raw_frac = info.get("remaining_fraction")
        if raw_frac is None:
            raw_frac = info.get("remainingFraction")
        frac = None
        if isinstance(raw_frac, (int, float)) and not isinstance(raw_frac, bool):
            frac = max(0.0, min(1.0, float(raw_frac)))

        raw_amt = info.get("remaining_amount")
        if raw_amt is None:
            raw_amt = info.get("remainingAmount")
        amount = None
        if isinstance(raw_amt, (int, float)) and not isinstance(raw_amt, bool):
            amount = float(raw_amt)

        if frac is None and amount is None:
            continue

        reset_ts = _parse_iso_ts(info.get("reset_time") or info.get("resetTime"))
        raw_rsec = info.get("reset_in_seconds")
        if raw_rsec is None:
            raw_rsec = info.get("resetInSeconds")

        reset_secs = None
        if reset_ts is not None:
            reset_secs = max(0, int(round(reset_ts - now)))
        elif isinstance(raw_rsec, (int, float)) and not isinstance(raw_rsec, bool):
            reset_secs = max(0, int(round(float(raw_rsec) - cached_age)))

        parsed.append({
            "id": str(bucket_id),
            "pool": _quota_pool_key(bucket_id),
            "window": _quota_window(bucket_id, info, reset_secs),
            "fraction": frac,
            "amount": amount,
            "reset_secs": reset_secs,
        })

    if not parsed:
        return None

    available_pools = set(b["pool"] for b in parsed if b["pool"])
    target_pool = _model_quota_pool(model_name, available_pools)

    def _pick_bucket(candidates):
        if not candidates:
            return None
        # Prefer the tightest (lowest remaining fraction) bucket when multiple match
        return min(
            candidates,
            key=lambda b: (
                0 if b["fraction"] is not None else 1,
                b["fraction"] if b["fraction"] is not None else float("inf"),
                b["id"],
            ),
        )

    def _select_for_window(win_name):
        by_win = [b for b in parsed if b["window"] == win_name]
        if not by_win:
            return None
        if target_pool:
            exact = [b for b in by_win if b["pool"] == target_pool]
            if exact:
                return _pick_bucket(exact)
            if target_pool == "argon":
                gem = [b for b in by_win if b["pool"] == "gemini"]
                if gem:
                    return _pick_bucket(gem)
            generic = [b for b in by_win if not b["pool"]]
            if generic:
                return _pick_bucket(generic)
            return None
        generic = [b for b in by_win if not b["pool"]]
        return _pick_bucket(generic or by_win)

    b5 = _select_for_window("5h")
    bw = _select_for_window("weekly")
    if b5 is None and bw is None:
        # Fallback if bucket IDs don't declare a recognizable 5h/weekly window
        if target_pool:
            scoped = [b for b in parsed if b["pool"] == target_pool] or [b for b in parsed if not b["pool"]]
        else:
            scoped = parsed
        other = _pick_bucket(scoped)
        return {"5h": None, "weekly": None, "other": other} if other else None

    return {"5h": b5, "weekly": bw, "other": None}


def _read_git_head_branch(start_dir):
    """Reads current Git branch (or short SHA) by walking up to .git/HEAD without subprocess."""
    if not start_dir or not os.path.isdir(start_dir):
        return ""
    cur = os.path.abspath(start_dir)
    for _ in range(32):
        dot_git = os.path.join(cur, ".git")
        git_dir = ""
        if os.path.isdir(dot_git):
            git_dir = dot_git
        elif os.path.isfile(dot_git):
            try:
                with open(dot_git, "r", encoding="utf-8", errors="ignore") as gf:
                    first = gf.readline().strip()
                if first.lower().startswith("gitdir:"):
                    target = first[7:].strip()
                    git_dir = target if os.path.isabs(target) else os.path.normpath(os.path.join(cur, target))
            except Exception:
                return ""
        if git_dir:
            head_file = os.path.join(git_dir, "HEAD")
            try:
                with open(head_file, "r", encoding="utf-8", errors="ignore") as hf:
                    head = hf.readline().strip()
                if head.startswith("ref:"):
                    ref = head[4:].strip()
                    if ref.startswith("refs/heads/"):
                        return ref[11:]
                    return ref.rsplit("/", 1)[-1]
                if len(head) >= 7:
                    return head[:7]
            except Exception:
                return ""
            return ""
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def resolve_git_branch(data):
    """Resolves Git branch from payload metadata or workspace directory."""
    wt = data.get("worktree")
    if isinstance(wt, dict) and wt.get("branch"):
        return str(wt["branch"]).strip()
    if data.get("git_branch"):
        return str(data["git_branch"]).strip()

    candidates = []
    if data.get("cwd"):
        candidates.append(data["cwd"])
    ws = data.get("workspace")
    if isinstance(ws, dict):
        if ws.get("current_dir"):
            candidates.append(ws["current_dir"])
        if ws.get("project_dir"):
            candidates.append(ws["project_dir"])
    elif isinstance(ws, str) and ws:
        candidates.append(ws)
    if data.get("project_dir"):
        candidates.append(data["project_dir"])
    try:
        candidates.append(os.getcwd())
    except Exception:
        pass

    for path in candidates:
        branch = _read_git_head_branch(path)
        if branch:
            return branch
    return ""


# ─── Minimal Protobuf Wire Decoder (Zero External Dependencies) ──────────────
def _decode_varint(buf, o):
    res = 0
    shift = 0
    n = len(buf)
    while o < n:
        b = buf[o]
        o += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, o
        shift += 7
    return None, o


def _pb_iter(buf):
    if not buf:
        return
    o = 0
    n = len(buf)
    while o < n:
        tag, o = _decode_varint(buf, o)
        if tag is None:
            break
        fn = tag >> 3
        wire = tag & 7
        if wire == 0:
            v, o = _decode_varint(buf, o)
            if v is None:
                break
            yield fn, wire, v
        elif wire == 2:
            ln, o = _decode_varint(buf, o)
            if ln is None or o + ln > n:
                break
            yield fn, wire, buf[o : o + ln]
            o += ln
        elif wire == 1:
            if o + 8 > n:
                break
            o += 8
        elif wire == 5:
            if o + 4 > n:
                break
            o += 4
        else:
            break


def _pb_get_sub(buf, field_num):
    for fn, wire, val in _pb_iter(buf):
        if fn == field_num and wire == 2:
            return val
    return None


def _pb_get_varint(buf, field_num):
    for fn, wire, val in _pb_iter(buf):
        if fn == field_num and wire == 0:
            return val
    return None


def _pb_parse_ts(buf):
    """Decodes google.protobuf.Timestamp (f1=seconds, f2=nanos) to float seconds."""
    if not buf:
        return 0.0
    sec = 0
    nsec = 0
    for fn, wire, val in _pb_iter(buf):
        if wire == 0:
            if fn == 1:
                sec = val
            elif fn == 2:
                nsec = val
    return float(sec) + float(nsec) / 1e9 if sec > 0 else 0.0


def _pb_parse_duration(buf):
    """Decodes google.protobuf.Duration (f1=seconds, f2=nanos) to float seconds."""
    if not buf:
        return 0.0
    sec = 0
    nsec = 0
    for fn, wire, val in _pb_iter(buf):
        if wire == 0:
            if fn == 1:
                sec = val
            elif fn == 2:
                nsec = val
    if sec >= (1 << 63) or nsec >= (1 << 63):
        return 0.0
    total = float(sec) + float(nsec) / 1e9
    return total if total > 0.0 else 0.0


def _parse_step_tps_sample(meta):
    """Extracts (output_tokens, duration_seconds) from a PLANNER_RESPONSE step metadata blob."""
    if not meta:
        return None
    t_start = 0.0
    t_end = 0.0
    t_end_fb = 0.0
    out_tokens = 0
    for fn, wire, val in _pb_iter(meta):
        if wire != 2:
            continue
        if fn == 1:
            t_start = _pb_parse_ts(val)
        elif fn == 7:
            t_end = _pb_parse_ts(val)
        elif fn in (8, 32) and t_end_fb == 0.0:
            t_end_fb = _pb_parse_ts(val)
        elif fn == 9:
            v = _pb_get_varint(val, 3)
            if v:
                out_tokens = int(v)
    t_finish = t_end or t_end_fb
    dt = t_finish - t_start
    if out_tokens > 0 and 0.05 < dt < 3600.0:
        return out_tokens, dt
    return None


def _sqlite_ro_uri(db_path):
    norm = os.path.abspath(db_path).replace("\\", "/")
    if not norm.startswith("/"):
        norm = "/" + norm
    return "file:{}?mode=ro".format(quote(norm, safe="/:"))


def _extract_limit_from_conn(conn):
    """Reads server-pushed CheckpointConfig.max_context_tokens from an open SQLite connection."""
    # 1. Latest generation metadata (f1.f9.f10.f4) reflects active turn's live limit
    row = conn.execute("SELECT data FROM gen_metadata ORDER BY idx DESC LIMIT 1").fetchone()
    if row and row[0]:
        b = _pb_get_sub(row[0], 1)
        b = _pb_get_sub(b, 9)
        b = _pb_get_sub(b, 10)
        lim = _pb_get_varint(b, 4)
        if lim and 16000 <= lim <= 10000000:
            return int(lim)
    # 2. Executor CascadeConfig.CheckpointConfig.max_context_tokens (f10.f2.f5)
    erow = conn.execute("SELECT data FROM executor_metadata ORDER BY idx DESC LIMIT 1").fetchone()
    if erow and erow[0]:
        b = _pb_get_sub(erow[0], 10)
        b = _pb_get_sub(b, 2)
        lim = _pb_get_varint(b, 5)
        if lim and 16000 <= lim <= 10000000:
            return int(lim)
    return None


def _extract_ttft_from_conn(conn):
    """Reads latest valid TTFT (seconds) from gen_metadata (f1.f11) on an open SQLite connection."""
    rows = conn.execute("SELECT data FROM gen_metadata ORDER BY idx DESC LIMIT 5").fetchall()
    for (blob,) in rows:
        if not blob:
            continue
        chat = _pb_get_sub(blob, 1)
        if not chat:
            continue
        ttft_s = _pb_parse_duration(_pb_get_sub(chat, 11))
        if 0.01 <= ttft_s < 3600.0:
            return round(ttft_s, 3)
    return None


def _extract_limit_from_db(db_path):
    """Reads server-pushed CheckpointConfig.max_context_tokens from conversation SQLite DB."""
    if not db_path or not os.path.isfile(db_path):
        return None
    conn = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.15)
        return _extract_limit_from_conn(conn)
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return None


def _update_tps_from_conn(conn, entry):
    """Incrementally scans completed PLANNER_RESPONSE steps (step_type=15, status=3) for TPS."""
    last_idx = int(entry.get("last_idx", -1))
    turns = int(entry.get("turns", 0))
    tot_out = int(entry.get("tot_out", 0))
    tot_dt = float(entry.get("tot_dt", 0.0))
    last_tps = float(entry.get("last_tps", 0.0))

    rows = conn.execute(
        "SELECT idx, metadata FROM steps WHERE step_type = 15 AND status = 3 AND idx > ? ORDER BY idx ASC",
        (last_idx,),
    ).fetchall()
    for idx, meta in rows:
        last_idx = int(idx)
        sample = _parse_step_tps_sample(meta)
        if sample:
            out_tok, dt = sample
            turns += 1
            tot_out += out_tok
            tot_dt += dt
            last_tps = float(out_tok) / dt

    return {
        "last_idx": last_idx,
        "turns": turns,
        "tot_out": tot_out,
        "tot_dt": round(tot_dt, 4),
        "last_tps": round(last_tps, 2),
    }


def _resolve_app_dirs(conv_id, t_path):
    """解析候选数据根目录与会话 ID，兼容 agy 传入 .gemini/antigravity 路径的情况。"""
    candidates = []
    if t_path:
        expanded = os.path.expanduser(t_path).replace("\\", "/")
        marker = "/brain/"
        pos = expanded.find(marker)
        if pos > 0:
            t_base = expanded[:pos]
            if not conv_id:
                conv_id = expanded[pos + len(marker) :].split("/")[0]
            if t_base.rstrip("/").endswith("/antigravity"):
                candidates.append(t_base.rstrip("/") + "-cli")
            candidates.append(t_base)

    candidates.append(os.path.expanduser("~/.gemini/antigravity-cli"))
    candidates.append(os.path.expanduser("~/.gemini/antigravity"))

    seen = set()
    uniq = []
    for c in candidates:
        nc = os.path.normpath(os.path.abspath(c))
        key = os.path.normcase(nc)
        if key not in seen:
            seen.add(key)
            uniq.append(nc)
    return conv_id, uniq


def resolve_db_metrics(conv_id, t_path, cache):
    """Resolves server compaction limit and incremental TPS stats for the active conversation."""
    conv_id, base_dirs = _resolve_app_dirs(conv_id, t_path)
    conv_dir = ""
    db_path = ""
    if conv_id:
        for bd in base_dirs:
            cand_dir = os.path.join(bd, "conversations")
            cand_db = os.path.join(cand_dir, "{}.db".format(conv_id))
            if os.path.isfile(cand_db):
                conv_dir = cand_dir
                db_path = os.path.normpath(cand_db)
                break
    if not conv_dir:
        for bd in base_dirs:
            cand_dir = os.path.join(bd, "conversations")
            if os.path.isdir(cand_dir):
                conv_dir = cand_dir
                break

    tps_stats = None
    last_ttft = None

    if db_path and os.path.isfile(db_path):
        try:
            db_sz = os.path.getsize(db_path)
            wal_path = db_path + "-wal"
            wal_sz = os.path.getsize(wal_path) if os.path.isfile(wal_path) else 0
            sig = "{}:{}".format(db_sz, wal_sz)
        except Exception:
            sig = ""

        db_cache = cache.setdefault("_db_limits", {})
        tps_cache = cache.setdefault("_db_tps", {})
        ttft_cache = cache.setdefault("_db_ttft", {})
        cached_lim = db_cache.get(db_path)
        cached_tps = tps_cache.get(db_path)
        cached_ttft = ttft_cache.get(db_path)

        lim_hit = isinstance(cached_lim, dict) and cached_lim.get("sig") == sig and cached_lim.get("limit")
        tps_hit = isinstance(cached_tps, dict) and cached_tps.get("sig") == sig
        ttft_hit = isinstance(cached_ttft, dict) and cached_ttft.get("sig") == sig
        if lim_hit and tps_hit and ttft_hit:
            return int(cached_lim["limit"]), cached_tps, cached_ttft.get("ttft")

        lim = int(cached_lim["limit"]) if lim_hit else None
        last_ttft = cached_ttft.get("ttft") if ttft_hit else None
        conn = None
        try:
            conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.15)
            if not lim_hit:
                lim = _extract_limit_from_conn(conn)
            if not tps_hit:
                base_entry = cached_tps if isinstance(cached_tps, dict) else {}
                tps_stats = _update_tps_from_conn(conn, base_entry)
                tps_stats["sig"] = sig
                if len(tps_cache) > 16 and db_path not in tps_cache:
                    tps_cache.pop(next(iter(tps_cache)), None)
                tps_cache[db_path] = tps_stats
            else:
                tps_stats = cached_tps
            if not ttft_hit:
                last_ttft = _extract_ttft_from_conn(conn)
                if len(ttft_cache) > 16 and db_path not in ttft_cache:
                    ttft_cache.pop(next(iter(ttft_cache)), None)
                ttft_cache[db_path] = {"sig": sig, "ttft": last_ttft}
        except Exception:
            tps_stats = cached_tps if isinstance(cached_tps, dict) else None
            last_ttft = cached_ttft.get("ttft") if isinstance(cached_ttft, dict) else None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if lim:
            if len(db_cache) > 16 and db_path not in db_cache:
                db_cache.pop(next(iter(db_cache)), None)
            db_cache[db_path] = {"sig": sig, "limit": lim}
            cache["_last_known_limit"] = lim
            return lim, tps_stats, last_ttft

    # Brand-new session before Turn 1: inherit most recent conversation DB's server limit
    if cache.get("_last_known_limit"):
        return int(cache["_last_known_limit"]), tps_stats, last_ttft

    if os.path.isdir(conv_dir):
        try:
            dbs = sorted(
                glob.glob(os.path.join(conv_dir, "*.db")),
                key=os.path.getmtime,
                reverse=True,
            )[:5]
            for cand in dbs:
                lim = _extract_limit_from_db(cand)
                if lim:
                    cache["_last_known_limit"] = lim
                    return lim, tps_stats, last_ttft
        except Exception:
            pass

    return 512000, tps_stats, last_ttft


def _cache_path():
    uid = getattr(os, "getuid", lambda: 0)()
    return os.path.join(tempfile.gettempdir(), "agy_ctx_status_{}.json".format(uid))


def load_cache():
    cache_file = _cache_path()
    try:
        if os.path.isfile(cache_file):
            with open(cache_file, "r", encoding="utf-8") as cf:
                return cache_file, (json.load(cf) or {})
    except Exception:
        pass
    return cache_file, {}


def save_cache(cache_file, cache):
    try:
        tmp_file = "{}.{}".format(cache_file, os.getpid())
        with open(tmp_file, "w", encoding="utf-8") as cf:
            json.dump(cache, cf)
        os.replace(tmp_file, cache_file)
    except Exception:
        pass


def scan_transcript_incremental(t_path, cache, conv_id=""):
    """Incrementally scans transcript.jsonl for checkpoints, peak context, and last turn."""
    conv_id, base_dirs = _resolve_app_dirs(conv_id, t_path)
    resolved_t = ""
    if t_path:
        exp_t = os.path.normpath(os.path.expanduser(t_path))
        if os.path.isfile(exp_t):
            resolved_t = exp_t
    if not resolved_t and conv_id:
        for bd in base_dirs:
            cand_t = os.path.join(bd, "brain", conv_id, ".system_generated", "logs", "transcript.jsonl")
            if os.path.isfile(cand_t):
                resolved_t = os.path.normpath(cand_t)
                break
    if not resolved_t:
        return None
    t_path = resolved_t

    try:
        st = os.stat(t_path)
        f_ino = int(getattr(st, "st_ino", 0))
        f_size = int(st.st_size)
    except Exception:
        return None

    t_map = cache.setdefault("_transcripts", {})
    entry = t_map.get(t_path)
    if (
        isinstance(entry, dict)
        and entry.get("ino") == f_ino
        and isinstance(entry.get("offset"), int)
        and 0 <= entry["offset"] <= f_size
    ):
        offset = entry["offset"]
        ckpts = int(entry.get("ckpts") or 0)
        peak_ctx = int(entry.get("peak_ctx") or 0)
        tot_out = int(entry.get("tot_out") or 0)
        last_turn = entry.get("last_turn")
    else:
        offset = 0
        ckpts = 0
        peak_ctx = 0
        tot_out = 0
        last_turn = None

    if offset < f_size:
        try:
            with open(t_path, "rb") as f:
                f.seek(offset)
                raw_bytes = f.read()
            last_nl = raw_bytes.rfind(b"\n")
            if last_nl >= 0:
                chunk = raw_bytes[: last_nl + 1]
                offset += last_nl + 1
                for bline in chunk.splitlines():
                    if b'"CHECKPOINT"' in bline:
                        try:
                            obj = json.loads(bline.decode("utf-8", "ignore"))
                            if obj.get("type") == "CHECKPOINT":
                                ckpts += 1
                        except Exception:
                            pass
                    elif b'"input_tokens"' in bline and b'"PLANNER_RESPONSE"' in bline:
                        try:
                            obj = json.loads(bline.decode("utf-8", "ignore"))
                        except Exception:
                            continue
                        if obj.get("type") == "PLANNER_RESPONSE" and isinstance(obj.get("input_tokens"), int):
                            inp = int(obj.get("input_tokens") or 0)
                            c_read = int(obj.get("cache_read_tokens") or 0)
                            c_create = int(obj.get("cache_creation_tokens") or 0)
                            out = int(obj.get("output_tokens") or 0)
                            tot_out += out
                            turn_total = inp + c_create + c_read + out
                            if turn_total > peak_ctx:
                                peak_ctx = turn_total
                            last_turn = {
                                "input_tokens": inp,
                                "cache_read_input_tokens": c_read,
                                "cache_creation_input_tokens": c_create,
                                "output_tokens": out,
                            }
                if len(t_map) > 12 and t_path not in t_map:
                    t_map.pop(next(iter(t_map)), None)
                t_map[t_path] = {
                    "ino": f_ino,
                    "offset": offset,
                    "ckpts": ckpts,
                    "peak_ctx": peak_ctx,
                    "tot_out": tot_out,
                    "last_turn": last_turn,
                }
        except Exception:
            pass

    return {
        "ckpts": ckpts,
        "peak_ctx": peak_ctx,
        "tot_out": tot_out,
        "last_turn": last_turn,
    }


# ─── Multi-Theme 24-bit TrueColor Pixel & Neon Border Engine ─────────────────
_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"

THEME_ORDER = ("frost", "cyber", "aurora", "sakura", "classic")
DEFAULT_THEME = "frost"

PIXEL_THEMES = {
    "frost": {
        "name": "冰霜流光 Frost",
        "desc": "星雪飘落 + 顶框薄积雪 + 翡翠冰青霓虹扫光 + 双像素宠",
        "border_base": [(20, 118, 114), (24, 198, 168), (56, 214, 232)],
        "beam_peak": (224, 255, 250),
        "dim_border": (44, 58, 74),
        "bar_ok": [(16, 240, 175), (34, 211, 238), (125, 211, 252)],
        "pill_bg": (26, 35, 48),
        "sky_mode": "snow",
        "snow_colors": [(195, 224, 248), (225, 242, 255), (155, 198, 232)],
        "star_colors": [(148, 185, 218), (218, 240, 255), (108, 218, 226)],
    },
    "cyber": {
        "name": "赛博霓虹 Cyber",
        "desc": "电光青 ↔ 赛博紫 ↔ 霓虹粉扫光 + 霓虹微粒 + 双像素宠",
        "border_base": [(56, 189, 248), (168, 85, 247), (244, 114, 182)],
        "beam_peak": (252, 232, 255),
        "dim_border": (54, 42, 76),
        "bar_ok": [(56, 189, 248), (168, 85, 247), (244, 114, 182)],
        "pill_bg": (34, 26, 52),
        "sky_mode": "spark",
        "snow_colors": [(168, 85, 247), (56, 189, 248), (244, 114, 182)],
        "star_colors": [(192, 132, 252), (56, 228, 248), (244, 114, 182)],
    },
    "aurora": {
        "name": "极光暖焰 Aurora",
        "desc": "翡翠绿 ↔ 天青 ↔ 鎏金极光波纹 + 双像素宠",
        "border_base": [(34, 197, 94), (45, 212, 191), (250, 204, 21)],
        "beam_peak": (254, 249, 215),
        "dim_border": (44, 58, 56),
        "bar_ok": [(34, 197, 94), (45, 212, 191), (250, 204, 21)],
        "pill_bg": (24, 38, 36),
        "sky_mode": "aurora",
        "snow_colors": [(94, 234, 212), (134, 239, 172), (253, 224, 71)],
        "star_colors": [(134, 239, 172), (94, 234, 212), (253, 224, 71)],
    },
    "sakura": {
        "name": "樱花暖暮 Sakura",
        "desc": "樱花粉 ↔ 蜜桃暖橘 ↔ 淡紫飘瓣 + 暖光扫框 + 双像素宠",
        "border_base": [(244, 114, 182), (251, 146, 160), (192, 132, 252)],
        "beam_peak": (255, 241, 246),
        "dim_border": (68, 44, 58),
        "bar_ok": [(244, 114, 182), (251, 168, 132), (192, 132, 252)],
        "pill_bg": (46, 28, 40),
        "sky_mode": "sakura",
        "snow_colors": [(251, 182, 206), (253, 212, 228), (216, 180, 254)],
        "star_colors": [(249, 168, 212), (253, 186, 116), (216, 180, 254)],
    },
}


def _theme_config_path():
    return os.path.join(
        os.path.abspath(os.path.expanduser("~/.gemini/antigravity-cli")),
        "statushow_theme.json",
    )


def load_saved_theme():
    path = _theme_config_path()
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                t = str(obj.get("theme") or "").strip().lower()
                if t in THEME_ORDER:
                    return t
    except Exception:
        pass
    return DEFAULT_THEME


def save_theme_config(theme_name):
    theme_name = str(theme_name or "").strip().lower()
    if theme_name not in THEME_ORDER:
        raise ValueError("未知主题: {}（可选: {}）".format(theme_name, ", ".join(THEME_ORDER)))
    path = _theme_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = "{}.tmp.{}".format(path, os.getpid())
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump({"theme": theme_name}, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, path)
    return path


def resolve_active_theme(cli_theme=None):
    for cand in (cli_theme, os.environ.get("AGY_STATUS_THEME")):
        if cand:
            t = str(cand).strip().lower()
            if t in THEME_ORDER:
                return t
    return load_saved_theme()


def _fg(r, g, b):
    return "\033[38;2;{};{};{}m".format(int(r), int(g), int(b))


def _bg(r, g, b):
    return "\033[48;2;{};{};{}m".format(int(r), int(g), int(b))


def _lerp_rgb(c1, c2, t):
    t = max(0.0, min(1.0, float(t)))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _multi_grad(stops, t):
    t = max(0.0, min(1.0, float(t)))
    if len(stops) == 1:
        return stops[0]
    pos = t * (len(stops) - 1)
    idx = min(int(pos), len(stops) - 2)
    return _lerp_rgb(stops[idx], stops[idx + 1], pos - idx)


def _beam_color(base_stops, peak_rgb, pos_norm, beam_pos, beam_width=0.14):
    base = _multi_grad(base_stops, pos_norm)
    d = abs(pos_norm - beam_pos)
    d = min(d, 1.0 - d)
    if d < beam_width:
        glow = math.cos((d / beam_width) * (math.pi * 0.5)) ** 2
        return _lerp_rgb(base, peak_rgb, glow * 0.92)
    return base


def _render_beam_segment(chars, base_stops, peak_rgb, start_pos, span, beam_pos):
    n = max(1, len(chars))
    out = []
    for i, ch in enumerate(chars):
        p = (start_pos + (i / float(n)) * span) % 1.0
        r, g, b = _beam_color(base_stops, peak_rgb, p, beam_pos)
        out.append(_fg(r, g, b) + ch)
    out.append(_RESET)
    return "".join(out)


def _render_neon_bar(pct, width, theme):
    pct = max(0.0, min(100.0, float(pct)))
    if pct >= 85.0:
        stops = [(255, 196, 61), (255, 107, 74), (255, 51, 102)]
        tip_rgb = (255, 235, 220)
    elif pct >= 65.0:
        stops = [(74, 222, 128), (250, 204, 21), (251, 146, 60)]
        tip_rgb = (255, 250, 210)
    else:
        stops = theme["bar_ok"]
        tip_rgb = theme["beam_peak"]

    exact = pct / 100.0 * width
    full = int(exact)
    rem = exact - full
    empty_rgb = (50, 62, 78)

    out = []
    for i in range(width):
        t = i / float(max(1, width - 1))
        r, g, b = _multi_grad(stops, t)
        if i < full:
            if i == full - 1 and full > 0 and rem < 0.25:
                r, g, b = _lerp_rgb((r, g, b), tip_rgb, 0.55)
            out.append(_fg(r, g, b) + "█")
        elif i == full and pct > 0:
            if rem >= 0.75:
                ch = "▓"
            elif rem >= 0.50:
                ch = "▒"
            elif rem >= 0.25:
                ch = "░"
            else:
                ch = "·"
            c = _lerp_rgb((r, g, b), tip_rgb, 0.45) if ch != "·" else empty_rgb
            out.append(_fg(*c) + ch)
        else:
            out.append(_fg(*empty_rgb) + "·")
    out.append(_RESET)
    return "".join(out)


def _render_mini_gauge(frac, width=4):
    frac = max(0.0, min(1.0, float(frac)))
    if frac < 0.10:
        c_hi, c_lo = (255, 68, 102), (255, 120, 120)
    elif frac < 0.25:
        c_hi, c_lo = (251, 146, 60), (250, 204, 21)
    else:
        c_hi, c_lo = (16, 232, 165), (56, 212, 240)
    exact = frac * width
    full = int(exact)
    rem = exact - full
    empty_rgb = (54, 66, 82)
    out = []
    for i in range(width):
        rgb = _lerp_rgb(c_hi, c_lo, i / float(max(1, width - 1)))
        if i < full:
            out.append(_fg(*rgb) + "█")
        elif i == full and frac > 0 and rem >= 0.35:
            out.append(_fg(*rgb) + ("▓" if rem >= 0.7 else "░"))
        else:
            out.append(_fg(*empty_rgb) + "·")
    out.append(_RESET)
    return "".join(out)


def _render_halfblock_sprite(rows, palette):
    lines = []
    for y in range(0, len(rows), 2):
        top_row = rows[y]
        bot_row = rows[y + 1] if y + 1 < len(rows) else "." * len(top_row)
        buf = []
        for x in range(len(top_row)):
            tc = palette.get(top_row[x])
            bc = palette.get(bot_row[x])
            if tc is None and bc is None:
                buf.append(_RESET + " ")
            elif tc is not None and bc is None:
                buf.append(_RESET + _fg(*tc) + "▀")
            elif tc is None and bc is not None:
                buf.append(_RESET + _fg(*bc) + "▄")
            elif tc == bc:
                buf.append(_RESET + _fg(*tc) + "█")
            else:
                buf.append(_fg(*tc) + _bg(*bc) + "▀")
        buf.append(_RESET)
        lines.append("".join(buf))
    return lines


def _render_dual_pets_and_cactus(agent_state, ctx_pct, tick=0):
    """25 列 × 4 像素高（2 终端行）：暖橘小宠 + 薰衣草紫猫（摇尾巴）+ 陶盆小仙人掌。"""
    st = str(agent_state or "idle").lower()
    alert = (st == "error") or (ctx_pct >= 85.0)
    working = st in ("working", "thinking")
    tool = st == "tool_use"
    blink = (tick % 6 == 5)
    wag = (tick % 2 == 1)

    orange_body = (242, 92, 92) if st == "error" else (232, 118, 72)
    purple_body = (255, 130, 150) if st == "error" else (156, 132, 245)

    if alert:
        eye_o = (255, 250, 235)
        eye_p = (255, 250, 235)
        mood_o = _fg(255, 100, 120) + _BOLD + "!" + _RESET
        mood_p = _fg(255, 180, 90) + _BOLD + "!" + _RESET
    elif working:
        eye_o = (255, 245, 165)
        eye_p = (110, 255, 235)
        mood_o = _fg(255, 224, 102) + ("*" if tick % 2 == 0 else "+") + _RESET
        mood_p = _fg(56, 248, 226) + ("+" if tick % 2 == 0 else "*") + _RESET
    elif tool:
        eye_o = (255, 235, 175)
        eye_p = (74, 245, 220)
        mood_o = _fg(186, 160, 255) + "*" + _RESET
        mood_p = _fg(56, 228, 248) + ("+" if tick % 2 == 0 else "*") + _RESET
    else:
        eye_o = (24, 16, 20)
        eye_p = (24, 16, 40)
        mood_o = _fg(198, 178, 148) + ("~" if tick % 2 == 0 else ".") + _RESET
        mood_p = _fg(178, 168, 220) + ("." if tick % 2 == 0 else "~") + _RESET

    # 眼睛放在 Row 1（正上方 Row 0 为身体色），半块渲染为亮色额头+清晰像素眼，绝不会“掉色隐身”
    # 9 列橘宠 + 2 列空隙 + 9 列紫猫（含摇尾巴）+ 1 列空隙 + 4 列仙人掌 = 25 列
    o_r0 = "O.OOOOO.O"
    o_r1 = "OOOOOOOOO" if (blink and not alert) else "OOKOOOKOO"
    o_r2 = "OOOOOOOOO"
    o_r3 = ".O.O.O.O."

    p_tail0 = "P" if ((working or tool) and wag) else "."
    p_tail1 = "P" if (not (working or tool) and wag) or ((working or tool) and not wag) else "."
    p_r0 = "P.PPPPP." + p_tail0
    p_r1 = ("PPPPPPP." if (blink and not alert) else "PPLPPLP.") + p_tail1
    p_r2 = "PPPPPPPP."
    p_r3 = ".P.P.P..."

    rows = [
        o_r0 + ".." + p_r0 + "." + ".G..",
        o_r1 + ".." + p_r1 + "." + "GG.G",
        o_r2 + ".." + p_r2 + "." + ".GG.",
        o_r3 + ".." + p_r3 + "." + ".TT.",
    ]
    rows = [r[:25].ljust(25, ".") for r in rows]

    palette = {
        "O": orange_body,
        "K": eye_o,
        "P": purple_body,
        "L": eye_p,
        "G": (74, 222, 128),
        "T": (182, 108, 72),
    }
    return _render_halfblock_sprite(rows, palette), mood_o, mood_p


def _render_sky_and_drift(width, theme, agent_state, tick=0):
    """全单宽安全字符（纯 ASCII 星雪 + 等宽 ▁▂▃ 积雪波浪），避免 Windows 中文回退字体把宠物顶偏。"""
    if width <= 0:
        return "", ""
    mode = theme["sky_mode"]
    star_cols = theme["star_colors"]
    snow_cols = theme["snow_colors"]
    working = str(agent_state or "").lower() in ("working", "thinking", "tool_use")
    shift = tick if working else (tick // 2)

    glyphs = [".", "*", "+", ".", "*"]

    row0 = []
    for x in range(width):
        h = (x * 37 + shift * 11 + 7) % 53
        if h in (0, 17):
            g = glyphs[(x + tick) % len(glyphs)]
            c = star_cols[(x + shift) % len(star_cols)]
            row0.append(_fg(*c) + g)
        elif h == 31 and working:
            c = star_cols[(x * 3 + tick) % len(star_cols)]
            row0.append(_fg(*c) + ".")
        else:
            row0.append(" ")
    row0.append(_RESET)

    row1 = []
    if mode == "snow":
        wave_chars = [" ", "▁", "▂", "▃", "▂", "▁", "▁", "▂", "▁", " "]
        for x in range(width):
            if x < 2 or x >= width - 2:
                row1.append(" ")
                continue
            idx = (x + int(math.sin(x * 0.22) * 2)) % len(wave_chars)
            ch = wave_chars[idx]
            if ch == " ":
                row1.append(" ")
            else:
                c = _multi_grad(snow_cols, x / float(max(1, width - 1)))
                row1.append(_fg(*c) + ch)
    elif mode == "sakura":
        petal_chars = [" ", "▁", ".", " ", "▂", "▁", " ", "*", " ", " "]
        for x in range(width):
            if x < 2 or x >= width - 2:
                row1.append(" ")
                continue
            ch = petal_chars[(x * 3 + shift) % len(petal_chars)]
            if ch == " ":
                row1.append(" ")
            else:
                c = _multi_grad(snow_cols, (x / float(max(1, width - 1)) + tick * 0.03) % 1.0)
                row1.append(_fg(*c) + ch)
    elif mode == "spark":
        for x in range(width):
            h = (x * 29 + tick * 7) % 31
            if h == 0 and 2 <= x < width - 2:
                c = _multi_grad(snow_cols, (x / float(max(1, width - 1)) + tick * 0.05) % 1.0)
                row1.append(_fg(*c) + "▁")
            elif h == 13 and 2 <= x < width - 2:
                c = star_cols[(x + tick) % len(star_cols)]
                row1.append(_fg(*c) + ".")
            else:
                row1.append(" ")
    else:  # aurora
        wave_chars = [" ", "▁", "▂", "▁", " ", " ", "▁", " ", " "]
        for x in range(width):
            if x < 2 or x >= width - 2:
                row1.append(" ")
                continue
            ch = wave_chars[(x + tick // 2) % len(wave_chars)]
            if ch == " ":
                row1.append(" ")
            else:
                c = _multi_grad(snow_cols, (x / float(max(1, width - 1)) + tick * 0.04) % 1.0)
                row1.append(_fg(*c) + ch)
    row1.append(_RESET)
    return "".join(row0), "".join(row1)


def _make_pill(text, fg_rgb, bg_rgb, bold=False):
    return _bg(*bg_rgb) + _fg(*fg_rgb) + (_BOLD if bold else "") + " " + text + " " + _RESET


def render_pixel_frame(ctx, theme_name, cols, tick=0):
    """渲染 5 行 24 位真彩像素流光框（星雪/积雪 + 双像素宠与仙人掌 + 胶囊徽章 + 彗星扫光边框）。"""
    theme = PIXEL_THEMES.get(theme_name, PIXEL_THEMES[DEFAULT_THEME])
    max_inner = max(68, cols - 2)

    state = ctx.get("agent_state") or "idle"
    model_name = ctx.get("model_name") or ""
    branch = ctx.get("branch") or ""
    cycle_mode = ctx.get("cycle_mode") or ""
    active_ctx = int(ctx.get("active_ctx") or 0)
    has_turn = bool(ctx.get("has_turn"))
    effective_limit = int(ctx.get("effective_limit") or 512000)
    real_pct = float(ctx.get("real_pct") or 0.0)
    ckpts = int(ctx.get("ckpts") or 0)
    peak_ctx = int(ctx.get("peak_ctx") or 0)
    prompt_ctx = int(ctx.get("prompt_ctx") or 0)
    c_read = int(ctx.get("c_read") or 0)
    tot_out = int(ctx.get("tot_out") or 0)
    tps_stats = ctx.get("tps_stats")
    last_ttft = ctx.get("last_ttft")
    quota_stats = ctx.get("quota_stats")
    cost_usd = float(ctx.get("cost_usd") or 0.0)

    alert = (str(state).lower() == "error") or (real_pct >= 85.0)
    if alert:
        border_stops = [(220, 48, 86), (255, 112, 74), (255, 196, 61)]
        peak_rgb = (255, 240, 232)
    else:
        border_stops = theme["border_base"]
        peak_rgb = theme["beam_peak"]

    beam_pos = (tick * 0.055) % 1.0
    pill_bg = theme["pill_bg"]
    dot = _fg(88, 102, 122) + " · " + _RESET
    pct_rgb = (255, 92, 118) if real_pct >= 85.0 else ((250, 204, 21) if real_pct >= 65.0 else (56, 224, 248))

    def _fmt_q_bucket(lbl, bucket, show_gauge=True, show_eta=True):
        frac = bucket.get("fraction")
        if frac is not None:
            q_rgb = (255, 92, 118) if frac < 0.10 else ((250, 204, 21) if frac < 0.25 else (74, 232, 148))
            val_str = _fmt_quota_pct(frac)
            gauge = (_render_mini_gauge(frac, 4) + " ") if show_gauge else ""
        else:
            q_rgb = (56, 218, 248)
            val_str = fmt_tok(bucket.get("amount"))
            gauge = ""
        eta_str = ""
        if show_eta:
            rsec = bucket.get("reset_secs")
            if rsec and rsec > 0:
                eta = _fmt_reset_eta(rsec)
                if eta:
                    eta_str = _fg(108, 124, 146) + "({})".format(eta) + _RESET
        lp = (_fg(148, 163, 184) + lbl + " " + _RESET) if lbl else ""
        return "{lp}{g}{qc}{b}{v}{r}{eta}".format(
            lp=lp, g=gauge, qc=_fg(*q_rgb), b=_BOLD, v=val_str, r=_RESET, eta=eta_str
        )

    def _build_content(bar_w=15, compact=False, drop_extras=False, drop_gauges=False):
        segs = []
        bar = _render_neon_bar(real_pct, bar_w, theme)
        if active_ctx > 0 or has_turn:
            tok_lbl = "{}/{}".format(fmt_tok(active_ctx), fmt_tok(effective_limit))
            segs.append(
                _fg(148, 163, 184) + "ctx " + _RESET + bar + " "
                + _fg(*pct_rgb) + _BOLD + "{:.1f}%".format(real_pct) + _RESET
                + _fg(108, 124, 146) + " (" + tok_lbl + ")" + _RESET
            )
        else:
            segs.append(
                _fg(148, 163, 184) + "ctx " + _RESET + bar + " "
                + _fg(226, 232, 240) + _BOLD + "0.0%" + _RESET
                + _fg(108, 124, 146) + " (上限 " + fmt_tok(effective_limit) + ")" + _RESET
            )

        if ckpts > 0:
            if not compact and peak_ctx > 0:
                segs.append(_fg(250, 204, 21) + "压缩×{}".format(ckpts) + _fg(108, 124, 146) + "(峰{})".format(fmt_tok(peak_ctx)) + _RESET)
            else:
                segs.append(_fg(250, 204, 21) + "压缩×{}".format(ckpts) + _RESET)

        if prompt_ctx > 0:
            cache_pct = c_read * 100.0 / float(prompt_ctx)
            c_rgb = (74, 232, 148) if cache_pct >= 50.0 else (148, 163, 184)
            segs.append(_fg(148, 163, 184) + "缓存 " + _fg(*c_rgb) + "{:.0f}%".format(cache_pct) + _RESET)

        if not drop_extras and not compact and tot_out > 0:
            segs.append(_fg(148, 163, 184) + "输出 " + _fg(226, 232, 240) + _BOLD + fmt_tok(tot_out) + _RESET)

        if isinstance(tps_stats, dict) and float(tps_stats.get("last_tps") or 0.0) > 0:
            last_tps = float(tps_stats["last_tps"])
            tps_rgb = (52, 245, 178) if last_tps >= 60.0 else ((56, 211, 248) if last_tps >= 25.0 else (250, 204, 21))
            segs.append(_fg(*tps_rgb) + "▸" + _BOLD + fmt_tps(last_tps) + _RESET + _fg(108, 124, 146) + "t/s" + _RESET)

        if not drop_extras and isinstance(last_ttft, (int, float)) and last_ttft > 0:
            ttft_rgb = (255, 92, 118) if last_ttft >= 20.0 else ((250, 204, 21) if last_ttft >= 8.0 else ((56, 218, 248) if last_ttft >= 3.0 else (74, 232, 148)))
            segs.append(_fg(148, 163, 184) + "首字 " + _fg(*ttft_rgb) + fmt_ttft(last_ttft) + _RESET)

        if isinstance(quota_stats, dict):
            q_parts = []
            show_g = not drop_gauges and not compact
            show_e = not compact
            if quota_stats.get("5h"):
                q_parts.append(_fmt_q_bucket("5h", quota_stats["5h"], show_g, show_e))
            if quota_stats.get("weekly"):
                q_parts.append(_fmt_q_bucket("周", quota_stats["weekly"], show_g, show_e))
            if not q_parts and quota_stats.get("other"):
                q_parts.append(_fmt_q_bucket("", quota_stats["other"], show_g, show_e))
            if q_parts:
                q_sep = _fg(88, 102, 122) + (" / " if not compact else "/") + _RESET
                segs.append(q_sep.join(q_parts))

        if not drop_extras and not compact and cost_usd > 0:
            usd_fmt = "${:.3f}".format(cost_usd) if cost_usd < 0.01 else "${:.2f}".format(cost_usd)
            segs.append(_fg(226, 232, 240) + _BOLD + usd_fmt + _RESET)

        return " " + dot.join(segs) + " "

    # 自适应内容档位，保证严格不超出终端宽度
    content = ""
    for bw, cmp_flag, drop_ex, drop_g in (
        (15, False, False, False),
        (12, False, False, True),
        (10, True, False, True),
        (8, True, True, True),
    ):
        cand = _build_content(bw, cmp_flag, drop_ex, drop_g)
        content = cand
        if _display_width(cand) <= max_inner:
            break
    c_w = _display_width(content)

    # 顶框标题标签（贴合细框线不突兀，告警/模式保留高亮胶囊）
    def _build_pills(include_branch=True, short_model=False):
        ps = []
        if model_name:
            m_lbl = model_name[:22] + "..." if (short_model and len(model_name) > 25) else model_name
            ps.append(" " + _fg(226, 200, 255) + _BOLD + "◈ " + m_lbl + _RESET + " ")
        if include_branch and branch:
            ps.append(" " + _fg(125, 196, 255) + "(" + branch + ")" + _RESET + " ")
        if cycle_mode == "plan":
            ps.append(_make_pill("PLAN", (56, 238, 248), (18, 52, 68), bold=True))
        elif cycle_mode == "auto":
            ps.append(_make_pill("AUTO", (253, 224, 71), (62, 48, 18), bold=True))
        elif cycle_mode == "accept-edits":
            ps.append(_make_pill("EDITS" if short_model else "ACCEPT-EDITS", (74, 242, 148), (18, 56, 38), bold=True))
        elif cycle_mode:
            ps.append(_make_pill(cycle_mode.upper(), (216, 180, 254), pill_bg, bold=True))
        if real_pct >= 85.0:
            ps.append(_make_pill("即将压缩", (255, 130, 148), (74, 20, 32), bold=True))
        elif str(state).lower() == "error":
            ps.append(_make_pill("ERROR", (255, 130, 148), (74, 20, 32), bold=True))
        p_sep = _fg(*theme["dim_border"]) + "─" + _RESET
        return p_sep.join(ps)

    pills_str = _build_pills(True, False)
    if _display_width(pills_str) + 4 > max_inner:
        pills_str = _build_pills(False, False)
    if _display_width(pills_str) + 4 > max_inner:
        pills_str = _build_pills(False, True)
    pills_w = _display_width(pills_str)

    pet_lines, mood_o, mood_p = _render_dual_pets_and_cactus(state, real_pct, tick)
    pet_w = _display_width(pet_lines[0])  # 25

    # 全宽自适应：与上方 agy 输入框左右拉齐，不留半截空白
    inner_w = max(max_inner, c_w, pills_w + 4, pet_w + 14)
    if c_w <= max_inner and pills_w + 4 <= max_inner and pet_w + 14 <= max_inner:
        inner_w = max_inner

    sky_w = max(4, inner_w - pet_w - 2)
    sky0, sky1 = _render_sky_and_drift(sky_w, theme, state, tick)
    mood_tag = mood_o + " " + mood_p + " "
    m_w = _display_width(mood_tag)
    if sky_w > m_w + 2:
        sky0_trim, _ = _render_sky_and_drift(sky_w - m_w, theme, state, tick)
        row_top_0 = " " + sky0_trim + mood_tag + pet_lines[0]
    else:
        row_top_0 = " " + sky0 + pet_lines[0]
    row_top_1 = " " + sky1 + pet_lines[1]

    if pills_str:
        right_fill = max(1, inner_w - 1 - pills_w)
        top_border = (
            _render_beam_segment("╭─", border_stops, peak_rgb, 0.0, 0.04, beam_pos)
            + pills_str
            + _render_beam_segment("─" * right_fill + "╮", border_stops, peak_rgb, 0.25, 0.25, beam_pos)
        )
    else:
        top_border = _render_beam_segment("╭" + "─" * inner_w + "╮", border_stops, peak_rgb, 0.0, 0.50, beam_pos)

    pad_right = max(0, inner_w - c_w)
    side_l = _fg(*_beam_color(border_stops, peak_rgb, 0.96, beam_pos)) + "│" + _RESET
    side_r = _fg(*_beam_color(border_stops, peak_rgb, 0.50, beam_pos)) + "│" + _RESET
    mid_line = side_l + content + (" " * pad_right) + side_r

    lit = max(2, int(round(inner_w * min(100.0, max(0.0, real_pct)) / 100.0)))
    dim_len = max(0, inner_w - lit)
    bot_beam_pos = (1.0 - beam_pos) % 1.0
    bot_border = (
        _render_beam_segment("╰" + "━" * lit, border_stops, peak_rgb, 0.52, 0.44 * (lit / float(max(1, inner_w))), bot_beam_pos)
        + _fg(*theme["dim_border"]) + ("─" * dim_len) + "╯" + _RESET
    )
    return [row_top_0, row_top_1, top_border, mid_line, bot_border]


def _build_demo_context(agent_state="working", pct=58.0, cycle_mode="plan"):
    eff = 512000
    act = int(round(eff * pct / 100.0))
    return {
        "agent_state": agent_state,
        "model_name": "Gemini 4 Neon (High)",
        "branch": "feat/ui" if cycle_mode else "main",
        "cycle_mode": cycle_mode,
        "active_ctx": act,
        "has_turn": True,
        "effective_limit": eff,
        "real_pct": pct,
        "ckpts": 0,
        "peak_ctx": act,
        "prompt_ctx": int(act * 0.95),
        "c_read": int(act * 0.90),
        "tot_out": 28400,
        "tps_stats": {"turns": 3, "tot_out": 12000, "tot_dt": 110.0, "last_tps": 116.3},
        "last_ttft": 2.1,
        "quota_stats": {
            "5h": {"fraction": 0.76, "amount": None, "reset_secs": 9900},
            "weekly": {"fraction": 0.91, "amount": None, "reset_secs": 554400},
            "other": None,
        },
        "cost_usd": 0.42,
    }


def _render_classic_from_ctx(ctx, cols):
    R, B, DIM = "\033[0m", "\033[1m", "\033[2m"
    RED, GREEN, YELLOW, CYAN, MAGENTA, BLUE = "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[35m", "\033[94m"
    model_name = ctx.get("model_name") or ""
    branch = ctx.get("branch") or ""
    cycle_mode = ctx.get("cycle_mode") or ""
    active_ctx = int(ctx.get("active_ctx") or 0)
    has_turn = bool(ctx.get("has_turn"))
    effective_limit = int(ctx.get("effective_limit") or 512000)
    real_pct = float(ctx.get("real_pct") or 0.0)
    ckpts = int(ctx.get("ckpts") or 0)
    peak_ctx = int(ctx.get("peak_ctx") or 0)
    prompt_ctx = int(ctx.get("prompt_ctx") or 0)
    c_read = int(ctx.get("c_read") or 0)
    tot_out = int(ctx.get("tot_out") or 0)
    tps_stats = ctx.get("tps_stats")
    last_ttft = ctx.get("last_ttft")
    quota_stats = ctx.get("quota_stats")
    cost_usd = float(ctx.get("cost_usd") or 0.0)

    pct_color = RED if real_pct >= 85.0 else (YELLOW if real_pct >= 65.0 else CYAN)
    sep = "{dim} · {r}".format(dim=DIM, r=R)

    def build_parts(compact=False, include_model=True, drop_extras=False):
        segs = []
        if include_model and model_name:
            segs.append("{m}◈ {name}{r}".format(m=MAGENTA, name=model_name, r=R))
        if branch:
            segs.append("{blue}({br}){r}".format(blue=BLUE, br=branch, r=R))
        if cycle_mode:
            if cycle_mode == "plan":
                cm_color, cm_lbl = CYAN, "PLAN"
            elif cycle_mode == "auto":
                cm_color, cm_lbl = YELLOW, "AUTO"
            elif cycle_mode == "accept-edits":
                cm_color, cm_lbl = GREEN, ("EDITS" if compact else "ACCEPT-EDITS")
            else:
                cm_color, cm_lbl = MAGENTA, cycle_mode.upper()
            segs.append("{cc}{b}[{lbl}]{r}".format(cc=cm_color, b=B, lbl=cm_lbl, r=R))

        if active_ctx > 0 or has_turn:
            tok_lbl = "{}/{}".format(fmt_tok(active_ctx), fmt_tok(effective_limit))
            segs.append("{dim}context{r} {pc}{b}{pct:.1f}%{r} {dim}({tok}){r}".format(
                dim=DIM, r=R, pc=pct_color, b=B, pct=real_pct, tok=tok_lbl
            ))
        else:
            segs.append("{dim}context{r} {b}0.0%{r} {dim}(上限 {lim}){r}".format(
                dim=DIM, r=R, b=B, lim=fmt_tok(effective_limit)
            ))

        if ckpts > 0:
            if not compact and peak_ctx > 0:
                segs.append("{y}压缩×{n}{r}{dim}(峰{pk}){r}".format(
                    y=YELLOW, n=ckpts, r=R, dim=DIM, pk=fmt_tok(peak_ctx)
                ))
            else:
                segs.append("{y}压缩×{n}{r}".format(y=YELLOW, n=ckpts, r=R))

        if prompt_ctx > 0:
            cache_pct = c_read * 100.0 / float(prompt_ctx)
            cache_color = GREEN if cache_pct >= 50.0 else DIM
            if not compact and ckpts == 0:
                segs.append("{dim}缓存{r} {cc}{pct:.0f}%{r} {dim}({cr}){r}".format(
                    dim=DIM, r=R, cc=cache_color, pct=cache_pct, cr=fmt_tok(c_read)
                ))
            else:
                segs.append("{dim}缓存{r} {cc}{pct:.0f}%{r}".format(
                    dim=DIM, r=R, cc=cache_color, pct=cache_pct
                ))

        if not drop_extras and tot_out > 0:
            segs.append("{dim}输出{r} {b}{out}{r}".format(dim=DIM, r=R, b=B, out=fmt_tok(tot_out)))

        if isinstance(tps_stats, dict) and float(tps_stats.get("last_tps") or 0.0) > 0:
            last_tps = float(tps_stats["last_tps"])
            tps_color = GREEN if last_tps >= 60.0 else (CYAN if last_tps >= 25.0 else YELLOW)
            tps_dt = float(tps_stats.get("tot_dt") or 0.0)
            tps_out = int(tps_stats.get("tot_out") or 0)
            avg_tps = (float(tps_out) / tps_dt) if tps_dt > 0 and tps_out > 0 else 0.0
            if not compact and int(tps_stats.get("turns") or 0) >= 2 and avg_tps > 0:
                segs.append("{dim}TPS{r} {tc}{cur}{r}{dim}(均{avg}){r}".format(
                    dim=DIM, r=R, tc=tps_color, cur=fmt_tps(last_tps), avg=fmt_tps(avg_tps)
                ))
            else:
                segs.append("{dim}TPS{r} {tc}{cur}{r}".format(
                    dim=DIM, r=R, tc=tps_color, cur=fmt_tps(last_tps)
                ))

        if not drop_extras and isinstance(last_ttft, (int, float)) and last_ttft > 0:
            ttft_color = RED if last_ttft >= 20.0 else (YELLOW if last_ttft >= 8.0 else (CYAN if last_ttft >= 3.0 else GREEN))
            segs.append("{dim}首字{r} {tc}{val}{r}".format(
                dim=DIM, r=R, tc=ttft_color, val=fmt_ttft(last_ttft)
            ))

        if isinstance(quota_stats, dict):
            def _fmt_bucket(lbl, bucket):
                frac = bucket.get("fraction")
                if frac is not None:
                    q_color = RED if frac < 0.10 else (YELLOW if frac < 0.25 else GREEN)
                    val_str = _fmt_quota_pct(frac)
                else:
                    q_color = CYAN
                    val_str = fmt_tok(bucket.get("amount"))
                eta_str = ""
                if not compact:
                    rsec = bucket.get("reset_secs")
                    if rsec and rsec > 0:
                        eta = _fmt_reset_eta(rsec)
                        if eta:
                            eta_str = "{dim}({e}){r}".format(dim=DIM, e=eta, r=R)
                if drop_extras:
                    lp = "{dim}{l}{r}".format(dim=DIM, l=lbl, r=R) if lbl else ""
                    return "{lp}{qc}{v}{r}".format(lp=lp, qc=q_color, v=val_str, r=R)
                lp = "{dim}{l}{r} ".format(dim=DIM, l=lbl, r=R) if lbl else ""
                if not compact:
                    return "{lp}{qc}{b}{v}{r}{eta}".format(
                        lp=lp, qc=q_color, b=B, v=val_str, r=R, eta=eta_str
                    )
                return "{lp}{qc}{v}{r}".format(lp=lp, qc=q_color, v=val_str, r=R)

            q_parts = []
            if quota_stats.get("5h"):
                q_parts.append(_fmt_bucket("5h", quota_stats["5h"]))
            if quota_stats.get("weekly"):
                q_parts.append(_fmt_bucket("周", quota_stats["weekly"]))
            if not q_parts and quota_stats.get("other"):
                q_parts.append(_fmt_bucket("", quota_stats["other"]))
            if q_parts:
                if drop_extras:
                    segs.append("{dim}/{r}".format(dim=DIM, r=R).join(q_parts))
                elif compact:
                    segs.append("{dim}配额{r} ".format(dim=DIM, r=R) + "{dim}/{r}".format(dim=DIM, r=R).join(q_parts))
                else:
                    segs.append("{dim}配额{r} ".format(dim=DIM, r=R) + " {dim}/{r} ".format(dim=DIM, r=R).join(q_parts))

        if not drop_extras and cost_usd > 0:
            usd_fmt = "${:.3f}".format(cost_usd) if cost_usd < 0.01 else "${:.2f}".format(cost_usd)
            segs.append("{dim}费用{r} {b}{u}{r}".format(dim=DIM, r=R, b=B, u=usd_fmt))

        if real_pct >= 85.0:
            segs.append("{red}{b}即将触发压缩{r}".format(red=RED, b=B, r=R))

        return segs

    max_w = max(36, cols - 2)
    return _render_adaptive(
        [
            build_parts(compact=False, include_model=True),
            build_parts(compact=True, include_model=True),
            build_parts(compact=True, include_model=False),
            build_parts(compact=True, include_model=False, drop_extras=True),
        ],
        sep,
        max_w,
    )


def preview_themes(animate=False, only_theme=None):
    """在终端直接预览所有内置主题或动态扫光效果。"""
    active = resolve_active_theme(None)
    if animate:
        t_name = only_theme if only_theme in PIXEL_THEMES else (active if active in PIXEL_THEMES else DEFAULT_THEME)
        scenes = [
            ("空闲待机 idle", _build_demo_context("idle", 31.3, "")),
            ("高速输出 working + PLAN", _build_demo_context("working", 58.0, "plan")),
            ("逼近压缩红线 88.9% + AUTO", _build_demo_context("tool_use", 88.9, "auto")),
        ]
        sys.stdout.write("\033[?25l")
        try:
            for frame in range(36):
                lbl, ctx = scenes[(frame // 12) % len(scenes)]
                lines = render_pixel_frame(ctx, t_name, 118, tick=frame)
                if frame > 0:
                    sys.stdout.write("\033[{}A".format(len(lines) + 1))
                hdr = "▶ 动态演示 [{}]：{}".format(t_name, lbl)
                sys.stdout.write("\033[2K" + _fg(148, 163, 184) + _BOLD + hdr + _RESET + "\n")
                for ln in lines:
                    sys.stdout.write("\033[2K" + ln + "\n")
                sys.stdout.flush()
                time.sleep(0.22)
        finally:
            sys.stdout.write("\033[?25h")
        return 0

    ctx = _build_demo_context("working", 58.0, "plan")
    keys = [only_theme] if only_theme in THEME_ORDER else list(THEME_ORDER)
    print(_fg(125, 211, 252) + _BOLD + "agycli_statushow 内置主题预览（当前已启用：{}）".format(active) + _RESET)
    print(_fg(148, 163, 184) + "切换主题命令：python statushow.py --theme <主题名>" + _RESET + "\n")
    for k in keys:
        mark = _fg(74, 232, 148) + " [当前]" + _RESET if k == active else ""
        if k == "classic":
            print(_fg(226, 232, 240) + _BOLD + "• classic" + _RESET + mark + _fg(148, 163, 184) + " — 极简原版单行（兼容 16 色终端与超紧凑视图）" + _RESET)
            for ln in _render_classic_from_ctx(ctx, 118):
                print("  " + ln)
        else:
            info = PIXEL_THEMES[k]
            print(_fg(226, 232, 240) + _BOLD + "• {} ({})".format(k, info["name"]) + _RESET + mark + _fg(148, 163, 184) + " — " + info["desc"] + _RESET)
            for ln in render_pixel_frame(ctx, k, 118, tick=3):
                print(ln)
        print()
    return 0


def main(cli_theme=None):
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    raw = sys.stdin.read().strip()
    if not raw:
        return
    data = json.loads(raw)

    cols = int(data.get("terminal_width") or 100)

    model_obj = data.get("model")
    model_name = ""
    if isinstance(model_obj, dict):
        model_name = model_obj.get("display_name") or model_obj.get("id") or ""
        effort = model_obj.get("effort") or ""
        if effort and effort.lower() not in model_name.lower():
            model_name = "{} ({})".format(model_name, effort)
    elif isinstance(model_obj, str):
        model_name = model_obj

    cache_file, cache = load_cache()
    before_snapshot = json.dumps(cache, sort_keys=True)

    conv_id = data.get("conversation_id") or data.get("session_id") or ""
    t_path = data.get("transcript_path") or ""

    t_stats = scan_transcript_incremental(t_path, cache, conv_id)
    ckpts = int(t_stats["ckpts"]) if t_stats else 0
    peak_ctx = int(t_stats["peak_ctx"]) if t_stats else 0

    server_limit, tps_stats, last_ttft = resolve_db_metrics(conv_id, t_path, cache)
    quota_stats = resolve_quota_status(data, model_name, cache)

    if json.dumps(cache, sort_keys=True) != before_snapshot:
        save_cache(cache_file, cache)

    cw = data.get("context_window") or {}
    raw_win_size = int(cw.get("context_window_size") or 0)
    raw_used_pct = float(cw.get("used_percentage") or 0.0)
    tot_out = int(cw.get("total_output_tokens") or 0)
    if not tot_out and t_stats:
        tot_out = int(t_stats.get("tot_out") or 0)

    cur = cw.get("current_usage")
    if not isinstance(cur, dict) and t_stats and isinstance(t_stats.get("last_turn"), dict):
        cur = t_stats["last_turn"]

    has_turn = isinstance(cur, dict)
    inp = int(cur.get("input_tokens") or 0) if has_turn else 0
    c_create = int(cur.get("cache_creation_input_tokens") or 0) if has_turn else 0
    c_read = int(cur.get("cache_read_input_tokens") or 0) if has_turn else 0
    turn_out = int(cur.get("output_tokens") or 0) if has_turn else 0

    prompt_ctx = inp + c_create + c_read
    active_ctx = prompt_ctx + turn_out

    if active_ctx == 0 and raw_used_pct > 0 and raw_win_size > 0:
        active_ctx = int(round(raw_win_size * raw_used_pct / 100.0))

    if active_ctx > peak_ctx:
        peak_ctx = active_ctx

    # Effective ceiling = min(model physical window, server-pushed CheckpointConfig.max_context_tokens)
    if raw_win_size > 0 and server_limit > 0:
        effective_limit = min(raw_win_size, server_limit)
    else:
        effective_limit = server_limit or raw_win_size or 512000

    real_pct = (active_ctx * 100.0 / float(effective_limit)) if active_ctx > 0 else 0.0

    branch = resolve_git_branch(data)
    if branch and len(branch) > 28:
        branch = branch[:25] + "..."
    cycle_mode = str(data.get("cycle_mode") or "").strip().lower()
    agent_state = str(data.get("agent_state") or "idle").strip().lower()

    cost_obj = data.get("cost")
    cost_usd = 0.0
    if isinstance(cost_obj, dict) and cost_obj.get("total_usd") is not None:
        try:
            cost_usd = float(cost_obj.get("total_usd") or 0.0)
        except Exception:
            cost_usd = 0.0

    ctx = {
        "agent_state": agent_state,
        "model_name": model_name,
        "branch": branch,
        "cycle_mode": cycle_mode,
        "active_ctx": active_ctx,
        "has_turn": has_turn,
        "effective_limit": effective_limit,
        "real_pct": real_pct,
        "ckpts": ckpts,
        "peak_ctx": peak_ctx,
        "prompt_ctx": prompt_ctx,
        "c_read": c_read,
        "tot_out": tot_out,
        "tps_stats": tps_stats,
        "last_ttft": last_ttft,
        "quota_stats": quota_stats,
        "cost_usd": cost_usd,
    }

    active_theme = resolve_active_theme(cli_theme)
    if active_theme in PIXEL_THEMES and cols >= 72:
        tick = int(time.time() * 2.5) % 40
        lines = render_pixel_frame(ctx, active_theme, cols, tick=tick)
    else:
        lines = _render_classic_from_ctx(ctx, cols)
    sys.stdout.write("\n".join(lines) + "\n")


def install_plugin(cli_theme=None):
    """将插件安装到 ~/.gemini/antigravity-cli 并自动写入启用配置。"""
    base_dir = os.path.abspath(os.path.expanduser("~/.gemini/antigravity-cli"))
    os.makedirs(base_dir, exist_ok=True)

    target_script = os.path.abspath(os.path.join(base_dir, "statushow.py"))
    src_script = os.path.abspath(__file__)
    if os.path.normcase(src_script) != os.path.normcase(target_script):
        shutil.copy2(src_script, target_script)

    settings_path = os.path.join(base_dir, "settings.json")
    cfg = {}
    if os.path.isfile(settings_path):
        bak_path = os.path.join(base_dir, "settings.json.bak_statusline")
        if not os.path.exists(bak_path):
            shutil.copy2(settings_path, bak_path)
        with open(settings_path, "r", encoding="utf-8") as sf:
            loaded = json.load(sf)
        if not isinstance(loaded, dict):
            raise ValueError("settings.json 根节点必须为 JSON 对象")
        cfg = loaded

    cmd_target = '"{}"'.format(target_script) if " " in target_script else target_script
    sl = cfg.get("statusLine")
    if not isinstance(sl, dict):
        sl = {}
    sl["type"] = "command"
    sl["command"] = "python {}".format(cmd_target)
    sl["enabled"] = True
    sl.setdefault("stack_with_default", True)
    cfg["statusLine"] = sl

    tmp_path = "{}.tmp.{}".format(settings_path, os.getpid())
    with open(tmp_path, "w", encoding="utf-8") as sf:
        json.dump(cfg, sf, indent=2, ensure_ascii=False)
        sf.write("\n")
    os.replace(tmp_path, settings_path)

    if cli_theme:
        theme_path = save_theme_config(cli_theme)
        active_theme = cli_theme
    else:
        active_theme = load_saved_theme()
        theme_path = _theme_config_path()

    print("已安装插件脚本: {}".format(target_script))
    print("已启用状态栏配置: {}".format(settings_path))
    print("当前主题: {}（配置文件: {}）".format(active_theme, theme_path))
    print("切换主题: python {} --theme <{}>".format(cmd_target, "|".join(THEME_ORDER)))
    print("预览全部主题: python {} --themes".format(cmd_target))
    return 0


def _parse_cli_theme(argv):
    for i, arg in enumerate(argv):
        if arg.startswith("--theme="):
            return arg.split("=", 1)[1].strip().lower()
        if arg == "--theme" and i + 1 < len(argv):
            return argv[i + 1].strip().lower()
    return None


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    args = sys.argv[1:]
    cli_theme = _parse_cli_theme(args)

    if "--install" in args:
        if cli_theme and cli_theme not in THEME_ORDER:
            sys.stderr.write("未知主题: {}，可选主题: {}\n".format(cli_theme, ", ".join(THEME_ORDER)))
            sys.exit(2)
        sys.exit(install_plugin(cli_theme=cli_theme))

    if "--themes" in args or "--preview" in args or "--list-themes" in args:
        sys.exit(preview_themes(animate=False, only_theme=cli_theme))

    if "--animate" in args:
        sys.exit(preview_themes(animate=True, only_theme=cli_theme))

    if cli_theme and sys.stdin.isatty():
        if cli_theme not in THEME_ORDER:
            sys.stderr.write("未知主题: {}，可选主题: {}\n".format(cli_theme, ", ".join(THEME_ORDER)))
            sys.exit(2)
        cfg_path = save_theme_config(cli_theme)
        print("已切换主题为: {}（立即生效，配置文件: {}）\n".format(cli_theme, cfg_path))
        sys.exit(preview_themes(animate=False, only_theme=cli_theme))

    try:
        main(cli_theme=cli_theme)
    except Exception:
        sys.stdout.write("\n")
        sys.exit(0)
