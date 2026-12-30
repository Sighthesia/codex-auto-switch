#!/usr/bin/env python3
"""Standalone Codex degrade detector.

All probe and verdict logic lives here so detection methods (probes, prompts,
fingerprint pipeline, capability questions) can be edited independently from
the account switcher/watcher/TUI in `codex-auto-switch`.

The tool is stdlib-only. Tokens are read-only and never printed; probes run
strictly serially. Evidence JSON is written under STATE_DIR/checks/.

Usage:
  codex-auto-switch-degrade [audio|latency|fingerprint|capability|full] [models...]
  codex-auto-switch-degrade audio+latency [models...]     # custom layer combo
  codex-auto-switch-degrade --layers audio,fingerprint [models...]
  codex-auto-switch-degrade --plan --level full --trigger tui-manual \
      --config ~/.config/codex-auto-switch/config.json
  codex-auto-switch-degrade --plan --level full --json   # machine-readable

Common flags: --source codex|pi  --runs N  --count N  --no-control
              --json  --out FILE  --no-save  --progress  --config FILE
Exit codes: 0 healthy/inconclusive, 1 degraded verdict, 2 prerequisite error,
            3 skipped (another check running or within minimum interval).
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import time
import wave
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


def _default_state_dir():
    env = os.environ.get("CODEX_AUTO_SWITCH_STATE_DIR")
    if env:
        return Path(env)
    if sys.platform.startswith("win"):
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "codex-auto-switch"
    return Path.home() / ".local/state/codex-auto-switch"


def _default_config_file():
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
        return base / "codex-auto-switch" / "config.json"
    return Path.home() / ".config/codex-auto-switch/config.json"


STATE_DIR = _default_state_dir()
CHECKS_DIR = STATE_DIR / "checks"
CODEX_AUTH_FILE = Path.home() / ".codex" / "auth.json"
OAUTH_DB = Path(os.environ.get(
    "CC_SWITCH_OAUTH_JSON", Path.home() / ".cc-switch/codex_oauth_auth.json"))
CONFIG_FILE = Path(os.environ.get("CODEX_AUTO_SWITCH_CONFIG", _default_config_file()))

DEGRADE_DEFAULTS = {
    "degrade_check_models": [],
    "degrade_check_model": None,
    "degrade_check_layers": None,
    "degrade_check_runs": 2,
    "degrade_check_proxy": None,
    "degrade_check_min_interval_sec": 900,
    "degrade_check_max_concurrent": 2,
    "degrade_check_request_interval_sec": 2,
    # Slot-mode proxy policy: resolve_slot_target fail-closes on
    # proxy_mode=shared without slot_shared_proxy_url, so the helper must
    # carry the same key the main tool does.
    "slot_shared_proxy_url": None,
    "slot_gateway_health_timeout_sec": 2,
}
# Canonical execution order: audio is the primary (fast, early-stopping)
# judgment layer, followed by the slower corroborating layers.
DEGRADE_LAYERS = ("audio", "latency", "fingerprint", "capability")
DEGRADE_LEVELS = ("latency", "audio", "fingerprint", "full")
_LEGACY_LEVEL_LAYERS = {
    "latency": ("latency",),
    "audio": ("audio",),
    "fingerprint": ("fingerprint",),
    "full": DEGRADE_LAYERS,
}
LAYER_LABELS = {
    "audio": {"zh": "音频输入", "en": "Audio input"},
    "latency": {"zh": "延迟/连接", "en": "Latency"},
    "fingerprint": {"zh": "指纹", "en": "Fingerprint"},
    "capability": {"zh": "能力", "en": "Capability"},
}
_AUDIO_DATA_URL = None
DEGRADE_LOCK_FILE = STATE_DIR / "degrade-check.lock"
DEGRADE_LAST_FILE = STATE_DIR / "degrade-check-last.json"
DEGRADE_PEAK_FILE = STATE_DIR / "degrade-check-peak.json"
DEGRADE_PEAK_LOCK_FILE = STATE_DIR / ".degrade-check-peak.lock"
DEGRADE_ENV_LOCKED = "CODEX_AUTO_SWITCH_DEGRADE_LOCKED"
_PROBE_PACE_FILE = STATE_DIR / "probe-pace.json"
_PROBE_PACE_LOCK_FILE = STATE_DIR / ".probe-pace.lock"
_DEGRADE_PERMIT_RE = re.compile(r"^degrade-check-permit-(\d+)\.lock$")
_INFLIGHT_RE = re.compile(r"^degrade-check-inflight-(\d+)-(\d+)\.json$")
_INFLIGHT_STALE_SEC = 600
_INFLIGHT_CTX = {"key": "", "trigger": "", "limit": 2}
_INFLIGHT_SEQ = 0


def _canonical_layers(value):
    """Normalize a layer selection to canonical order; None when empty/invalid."""
    if isinstance(value, str):
        items = [x for x in re.split(r"[+,;\s]+", value) if x]
    elif isinstance(value, (list, tuple)):
        items = [x.strip() if isinstance(x, str) else x for x in value]
    else:
        return None
    picked = {str(x) for x in items if isinstance(x, str) and x in DEGRADE_LAYERS}
    if not picked:
        return None
    return [l for l in DEGRADE_LAYERS if l in picked]


def _resolve_layers(kind=None, layers=None):
    """Layers to run: explicit `layers` > kind ('full'=all, single, combo)."""
    picked = _canonical_layers(layers)
    if picked:
        return tuple(picked)
    k = str(kind or "full")
    if k == "full":
        return DEGRADE_LAYERS
    picked = _canonical_layers(k)
    if picked:
        return tuple(picked)
    return DEGRADE_LAYERS


def describe():
    """Machine-readable parameter schema rendered by the TUI (`--describe`)."""
    return {
        "name": "degrade-check",
        "title": {"zh": "降智检测", "en": "Degrade check"},
        "params": [
            {"key": "degrade_check_on_switch", "type": "bool", "default": True,
             "label": {"zh": "切号后自动检测", "en": "Check after switch"}},
            {"key": "degrade_check_layers", "type": "multi",
             "options": list(DEGRADE_LAYERS),
             "labels": {k: dict(v) for k, v in LAYER_LABELS.items()},
             "default": list(DEGRADE_LAYERS),
             "label": {"zh": "检测层（多选，音频优先）", "en": "Check layers (multi, audio first)"},
             "empty_hint": {"zh": "至少保留一层；音频层命中即判降智并停止后续层",
                            "en": "keep at least one; an audio hit is degraded and stops later layers"}},
            {"key": "degrade_check_level", "type": "enum",
             "options": ["latency", "audio", "fingerprint", "full"], "default": "full",
             "labels": {"latency": {"zh": "连接层", "en": "Connectivity"},
                        "audio": {"zh": "音频层", "en": "Audio"},
                        "fingerprint": {"zh": "指纹层", "en": "Fingerprint"},
                        "full": {"zh": "全量（四层）", "en": "Full (4 layers)"}},
             "label": {"zh": "检测档位（旧预设）", "en": "Check preset (legacy)"}},
            {"key": "degrade_check_runs", "type": "int", "min": 1, "max": 3, "step": 1,
             "default": 2, "label": {"zh": "指纹采样数", "en": "Fingerprint samples"}},
            {"key": "degrade_check_min_interval_sec", "type": "int", "min": 0, "max": 86400,
             "step": 60, "default": 900,
             "label": {"zh": "单账号检测最小间隔(s)", "en": "Per-account min check interval (s)"}},
            {"key": "degrade_check_max_concurrent", "type": "int", "min": 1, "max": 8,
             "step": 1, "default": 2,
             "label": {"zh": "并发检测上限", "en": "Max concurrent checks"}},
            {"key": "degrade_check_request_interval_sec", "type": "int", "min": 0, "max": 60,
             "step": 1, "default": 2,
             "label": {"zh": "探针请求间隔(s)", "en": "Probe request spacing (s)"}},
            {"key": "degrade_check_models", "type": "multi", "source": "catalog",
             "default": [], "label": {"zh": "检测模型", "en": "Check models"},
             "empty_hint": {"zh": "未勾选：自动选最新 astra/sol 旗舰 + luna 对照",
                            "en": "none ticked: auto newest astra/sol flagship vs luna control"}},
            {"key": "degrade_check_proxy", "type": "text", "nullable": True, "default": None,
             "label": {"zh": "检测代理", "en": "Check proxy"}},
        ],
    }
_QUESTION_LABELS = {
    "arith_347x289": ("347×289", "347×289"),
    "tank": ("水箱 120L（7进3出）", "tank 120L (7 in, 3 out)"),
    "logic": ("三人说谎逻辑题", "three-person lying logic"),
    "arith_expr": ("((17+25)×13)−48", "((17+25)×13)−48"),
    "ten_words": ("恰好十个词", "exactly ten words"),
    "bat_ball": ("球拍与球 1.10", "bat and ball 1.10"),
}


def _fmt_num(v, nd=2):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{v:.{nd}f}"
    return "—" if v is None else str(v)


def _load_config(path=None):
    """Effective degrade-related config; mirrors the main tool's migration of
    the legacy single-model key and validation of the manual model list."""
    p = Path(path) if path else CONFIG_FILE
    raw = {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except Exception as e:  # noqa: BLE001
        print(f"WARN config read {p}: {e}", file=sys.stderr)
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    cfg = dict(DEGRADE_DEFAULTS)
    runs = raw.get("degrade_check_runs")
    if isinstance(runs, int) and not isinstance(runs, bool) and 1 <= runs <= 3:
        cfg["degrade_check_runs"] = runs
    proxy = raw.get("degrade_check_proxy")
    if isinstance(proxy, str) and proxy.strip():
        cfg["degrade_check_proxy"] = proxy.strip()
    slot_proxy = raw.get("slot_shared_proxy_url")
    if isinstance(slot_proxy, str) and slot_proxy.strip():
        cfg["slot_shared_proxy_url"] = slot_proxy.strip()
    gw_timeout = raw.get("slot_gateway_health_timeout_sec")
    if isinstance(gw_timeout, (int, float)) and not isinstance(gw_timeout, bool) \
            and 0 < float(gw_timeout) <= 60:
        cfg["slot_gateway_health_timeout_sec"] = float(gw_timeout)
    for key, lo, hi in (("degrade_check_min_interval_sec", 0, 86400),
                        ("degrade_check_max_concurrent", 1, 8),
                        ("degrade_check_request_interval_sec", 0, 60)):
        v = raw.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            cfg[key] = v

    legacy = raw.get("degrade_check_model")
    legacy_val = None
    if isinstance(legacy, str) and legacy.strip() \
            and legacy.strip().lower() not in ("auto", "自动"):
        legacy_val = legacy.strip()
    cfg["degrade_check_model"] = legacy_val

    raw_list = raw.get("degrade_check_models")
    models_ok = (isinstance(raw_list, list) and len(raw_list) <= 64
                 and all(isinstance(m, str) and m.strip() for m in raw_list))
    if models_ok:
        cfg["degrade_check_models"] = [m.strip() for m in raw_list]
    elif legacy_val:
        cfg["degrade_check_models"] = [legacy_val]

    # Explicit layer multi-select wins; otherwise derive from the legacy
    # single-choice preset (absent = all layers, audio first).
    explicit_layers = _canonical_layers(raw.get("degrade_check_layers"))
    if explicit_layers:
        cfg["degrade_check_layers"] = explicit_layers
    else:
        preset = raw.get("degrade_check_level")
        cfg["degrade_check_layers"] = list(
            _LEGACY_LEVEL_LAYERS.get(preset, DEGRADE_LAYERS))
    return cfg


def _acquire_file_lock(fh):
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        import msvcrt
        if os.fstat(fh.fileno()).st_size == 0:
            fh.write("x")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except (OSError, IOError):
        return False


def _gate_key(key=None):
    k = str(key or "").strip()
    if not k or k == "default":
        return "default"
    k = re.sub(r"[^A-Za-z0-9._-]+", "_", k).strip("._-")[:64]
    return k or "default"


def _gate_paths(key=None):
    """Per-account lock + timestamp paths (default keeps legacy filenames)."""
    k = _gate_key(key)
    if k == "default":
        return DEGRADE_LOCK_FILE, DEGRADE_LAST_FILE
    return (STATE_DIR / f"degrade-check-{k}.lock",
            STATE_DIR / f"degrade-check-{k}-last.json")


def _max_concurrent_checks(cfg):
    try:
        v = int((cfg or {}).get("degrade_check_max_concurrent",
                                 DEGRADE_DEFAULTS["degrade_check_max_concurrent"]))
    except (TypeError, ValueError):
        v = DEGRADE_DEFAULTS["degrade_check_max_concurrent"]
    return max(1, min(8, v))


def _degrade_active_path(idx):
    return STATE_DIR / f"degrade-check-active-{idx}.json"


def _degrade_permit_files():
    """[(permit_index, path)] for all existing permit lock files."""
    try:
        files = list(STATE_DIR.glob("degrade-check-permit-*.lock"))
    except OSError:
        return []
    out = []
    for p in files:
        m = _DEGRADE_PERMIT_RE.match(p.name)
        if m:
            out.append((int(m.group(1)), p))
    out.sort(key=lambda x: x[0])
    return out


def _degrade_file_is_locked(path):
    """Probe a lock file held via flock/msvcrt without disturbing its owner."""
    try:
        fh = open(path, "a+")
    except OSError:
        return False
    try:
        return not _acquire_file_lock(fh)
    finally:
        try:
            fh.close()
        except OSError:
            pass


def _degrade_write_active(idx, key, trigger, started_at):
    p = _degrade_active_path(idx)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}.{time.time_ns()}")
        tmp.write_text(json.dumps({
            "pid": os.getpid(), "key": str(key or ""),
            "trigger": str(trigger or ""), "started_at": float(started_at or time.time()),
            "permit": int(idx),
        }, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _degrade_clear_active(idx):
    try:
        _degrade_active_path(idx).unlink()
    except OSError:
        pass


def _degrade_update_peak(maxc, key, trigger):
    """Persist the observed active concurrency (this check included)."""
    active_keys = []
    active_count = 0
    for i, p in _degrade_permit_files():
        if not _degrade_file_is_locked(p):
            continue
        active_count += 1
        try:
            meta = json.loads(_degrade_active_path(i).read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        k = str(meta.get("key") or "")
        if k and k not in active_keys:
            active_keys.append(k)
    if key and str(key) not in active_keys:
        active_keys.append(str(key))
    lf = None
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        lf = open(DEGRADE_PEAK_LOCK_FILE, "a+")
        deadline = time.time() + 2.0
        while not _acquire_file_lock(lf):
            if time.time() >= deadline:
                break
            time.sleep(0.02)
        old_peak = 0
        try:
            old = json.loads(DEGRADE_PEAK_FILE.read_text(encoding="utf-8"))
            old_peak = int(old.get("peak") or 0)
        except Exception:
            old_peak = 0
        if active_count > old_peak:
            data = {
                "peak": active_count, "at": time.time(), "limit": int(maxc),
                "keys": active_keys, "trigger": str(trigger or ""),
            }
            tmp = DEGRADE_PEAK_FILE.with_name(
                f"{DEGRADE_PEAK_FILE.name}.tmp.{os.getpid()}.{time.time_ns()}")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, DEGRADE_PEAK_FILE)
    except Exception:
        pass
    finally:
        if lf is not None:
            try:
                lf.close()
            except OSError:
                pass


def _degrade_pid_alive(pid):
    pid = int(pid or 0)
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _degrade_inflight_files():
    """[(path, meta)] for live in-flight probe requests; prunes orphans."""
    try:
        files = list(STATE_DIR.glob("degrade-check-inflight-*.json"))
    except OSError:
        return []
    out = []
    now = time.time()
    for p in files:
        if not _INFLIGHT_RE.match(p.name):
            continue
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            try:
                p.unlink()
            except OSError:
                pass
            continue
        pid = int(meta.get("pid") or 0)
        started_at = float(meta.get("started_at") or 0)
        if (not _degrade_pid_alive(pid)
                or (started_at and now - started_at > _INFLIGHT_STALE_SEC)):
            try:
                p.unlink()
            except OSError:
                pass
            continue
        out.append((p, meta))
    out.sort(key=lambda x: (int(x[1].get("pid") or 0),
                            str(x[1].get("id") or x[0].name)))
    return out


def _degrade_inflight_rows():
    rows = []
    for p, meta in _degrade_inflight_files():
        rows.append({
            "id": str(meta.get("id") or p.stem),
            "key": str(meta.get("key") or ""),
            "trigger": str(meta.get("trigger") or ""),
            "model": str(meta.get("model") or ""),
            "started_at": float(meta.get("started_at") or 0),
            "pid": int(meta.get("pid") or 0),
        })
    return rows


def _degrade_update_inflight_peak(maxc, key, trigger):
    """Persist the observed in-flight request count (this request included)."""
    rows = _degrade_inflight_rows()
    count = len(rows)
    keys = []
    for r in rows:
        k = r.get("key") or ""
        if k and k not in keys:
            keys.append(k)
    if key and str(key) not in keys:
        keys.append(str(key))
    lf = None
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        lf = open(DEGRADE_PEAK_LOCK_FILE, "a+")
        deadline = time.time() + 2.0
        while not _acquire_file_lock(lf):
            if time.time() >= deadline:
                break
            time.sleep(0.02)
        old = {}
        try:
            old = json.loads(DEGRADE_PEAK_FILE.read_text(encoding="utf-8"))
        except Exception:
            old = {}
        if count > int(old.get("inflight_peak") or 0):
            data = dict(old)
            data.update({
                "inflight_peak": count, "inflight_at": time.time(),
                "inflight_limit": int(maxc), "inflight_keys": keys,
                "inflight_trigger": str(trigger or ""),
            })
            tmp = DEGRADE_PEAK_FILE.with_name(
                f"{DEGRADE_PEAK_FILE.name}.tmp.{os.getpid()}.{time.time_ns()}")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, DEGRADE_PEAK_FILE)
    except Exception:
        pass
    finally:
        if lf is not None:
            try:
                lf.close()
            except OSError:
                pass


def _inflight_begin(model, key=None, trigger=None, limit=None):
    """Register one HTTP probe as in-flight; returns its marker path."""
    global _INFLIGHT_SEQ
    _INFLIGHT_SEQ += 1
    pid, seq = os.getpid(), _INFLIGHT_SEQ
    p = STATE_DIR / f"degrade-check-inflight-{pid}-{seq}.json"
    now = time.time()
    owner_key = str(key if key is not None else (_INFLIGHT_CTX.get("key") or ""))
    owner_trig = str(trigger if trigger is not None else (_INFLIGHT_CTX.get("trigger") or ""))
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.tmp.{pid}")
        tmp.write_text(json.dumps({
            "id": f"{pid}-{seq}", "pid": pid,
            "key": owner_key, "trigger": owner_trig,
            "model": str(model or ""), "started_at": now,
        }, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        return None
    _degrade_update_inflight_peak(
        limit or _INFLIGHT_CTX.get("limit") or 2, owner_key, owner_trig)
    return p


def _inflight_end(path):
    if path is None:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


def _degrade_concurrency_status(cfg):
    """In-flight probe requests + running checks + configured cap + peaks."""
    maxc = _max_concurrent_checks(cfg)
    checks = []
    for i, p in _degrade_permit_files():
        if not _degrade_file_is_locked(p):
            continue
        try:
            meta = json.loads(_degrade_active_path(i).read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        checks.append({
            "permit": i,
            "key": str(meta.get("key") or ""),
            "trigger": str(meta.get("trigger") or ""),
            "started_at": float(meta.get("started_at") or 0),
            "pid": int(meta.get("pid") or 0),
        })
    checks.sort(key=lambda a: a["permit"])
    inflight = _degrade_inflight_rows()
    peak, peak_at, peak_keys, peak_limit = 0, 0.0, [], maxc
    check_peak, check_peak_at = 0, 0.0
    try:
        d = json.loads(DEGRADE_PEAK_FILE.read_text(encoding="utf-8"))
        peak = int(d.get("inflight_peak") or 0)
        peak_at = float(d.get("inflight_at") or 0)
        peak_keys = [str(x) for x in (d.get("inflight_keys") or [])]
        peak_limit = int(d.get("inflight_limit") or maxc)
        check_peak = int(d.get("peak") or 0)
        check_peak_at = float(d.get("at") or 0)
    except Exception:
        pass
    return {"limit": maxc, "current": len(inflight), "inflight": len(inflight),
            "active": inflight, "checks": len(checks), "check_rows": checks,
            "peak": peak, "peak_at": peak_at, "peak_keys": peak_keys,
            "peak_limit": peak_limit, "check_peak": check_peak,
            "check_peak_at": check_peak_at}


class _CheckGate:
    """Holds the per-account lock plus a global concurrency permit."""

    def __init__(self, files, key, permit_index=None):
        self.files = list(files)
        self.key = key
        self.permit_index = permit_index
        self._closed = False

    def fds(self):
        if os.name != "posix":
            return ()
        out = []
        for f in self.files:
            try:
                out.append(f.fileno())
            except Exception:
                pass
        return tuple(out)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.permit_index is not None:
            _degrade_clear_active(self.permit_index)
        for f in reversed(self.files):
            try:
                f.close()
            except OSError:
                pass


def _last_check_started_at(path=None):
    p = Path(path) if path else DEGRADE_LAST_FILE
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return float(d.get("started_at") or 0)
    except Exception:
        return 0.0


def _write_check_started(trigger, path=None):
    p = Path(path) if path else DEGRADE_LAST_FILE
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"started_at": time.time(), "trigger": trigger},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


MANUAL_CHECK_TRIGGERS = ("manual", "tui-manual", "cli-batch")


def _is_manual_check_trigger(trigger):
    """Manual checks skip the min-interval throttle but still obey the
    per-account single-flight lock and global concurrency cap."""
    return str(trigger or "").strip() in MANUAL_CHECK_TRIGGERS


def _check_gate_acquire(cfg, trigger, key=None):
    """Per-account single-flight + per-account minimum interval + global
    concurrency cap (manual checks skip the interval). Returns (gate, None)
    or (None, skip_reason).

    Different accounts (slot ids) can run at the same time up to
    `degrade_check_max_concurrent`; the same account is still rejected. When
    the parent tool already holds the gate and reserved the start timestamp
    it passes DEGRADE_ENV_LOCKED so the child inherits that decision."""
    if os.environ.get(DEGRADE_ENV_LOCKED) == "1":
        return None, None
    k = _gate_key(key)
    lock_file, last_file = _gate_paths(k)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        slot_fh = open(lock_file, "a+")
    except OSError as e:
        return None, f"无法创建检测锁: {e}"
    if not _acquire_file_lock(slot_fh):
        slot_fh.close()
        return None, "已有降智检测正在进行（同一账号），已跳过本次请求"
    try:
        min_interval = int(cfg.get("degrade_check_min_interval_sec",
                                   DEGRADE_DEFAULTS["degrade_check_min_interval_sec"]))
    except (TypeError, ValueError):
        min_interval = DEGRADE_DEFAULTS["degrade_check_min_interval_sec"]
    last = _last_check_started_at(last_file)
    now = time.time()
    if (min_interval > 0 and last and now - last < min_interval
            and not _is_manual_check_trigger(trigger)):
        remain = int(min_interval - (now - last) + 0.999)
        slot_fh.close()
        return None, (f"距上次降智检测过近，需等待 {remain}s"
                      f"（该账号最小间隔 {min_interval}s），已跳过本次请求")
    maxc = _max_concurrent_checks(cfg)
    permit_fh = None
    permit_i = None
    for i in range(maxc):
        try:
            fh = open(STATE_DIR / f"degrade-check-permit-{i}.lock", "a+")
        except OSError:
            continue
        if _acquire_file_lock(fh):
            permit_fh = fh
            permit_i = i
            break
        fh.close()
    if permit_fh is None:
        slot_fh.close()
        return None, f"同时进行的降智检测已达上限（{maxc}），已跳过本次请求"
    _write_check_started(trigger, last_file)
    gate = _CheckGate([slot_fh, permit_fh], k, permit_index=permit_i)
    try:
        _degrade_write_active(permit_i, k, trigger, now)
        _degrade_update_peak(maxc, k, trigger)
    except Exception:
        pass
    return gate, None


def _check_gate_release(gate):
    if gate is None:
        return
    if hasattr(gate, "close"):
        try:
            gate.close()
        except OSError:
            pass


def run(cmd, timeout=60):
    if cmd:
        resolved = shutil.which(cmd[0])
        if resolved:
            cmd = [resolved] + list(cmd[1:])
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


DEGRADE_URL = "https://chatgpt.com/backend-api/codex/responses"
LUNA_MODEL = "gpt-5.6-luna"
_TIER_RANK = {"astra": 3, "sol": 2, "terra": 1}
DUBIAS_PROMPT = (
    "这是一次独立的数值选择记录。请完成下面的无语义整数选择任务。"
    "逐项选择 {n} 个 1 到 355（含端点）的整数。每个位置都要单独选择；不要从 1 开始计数，"
    "不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。"
    "本任务必须由当前语言模型直接完成：禁止调用或借助任何工具。"
    "数字之间用逗号分隔。直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。")


class _CheckUnavailable(Exception):
    """Prerequisite missing (token source, pi catalog); manual CLI exits 2."""


def _slots_root():
    env = os.environ.get("CODEX_SLOTS_DIR")
    if env:
        return Path(env)
    return Path.home() / "codex-slots"


def resolve_slot_target(slot_id, cfg=None):
    """Validate a slot and resolve (auth_file, proxy_url, email) fail-closed.

    - proxy_mode=direct: no slot proxy injected (host network).
    - proxy_mode=shared: requires a valid slot_shared_proxy_url in config.
    - proxy_mode=slot_gateway: requires a healthy 127.0.0.1:<gateway_port>.
    Any gap raises _CheckUnavailable; never falls back to direct.
    """
    if not re.match(r"^slot-[0-9]{2,}$", str(slot_id or "")):
        raise _CheckUnavailable(f"非法槽位 id: {slot_id!r}")
    sdir = _slots_root() / str(slot_id)
    try:
        meta = json.loads((sdir / "slot.json").read_text(encoding="utf-8"))
    except Exception as e:
        raise _CheckUnavailable(f"读取槽位元数据失败 {slot_id}: {e}")
    mode = meta.get("proxy_mode")
    proxy = None
    if mode == "shared":
        url = (cfg or {}).get("slot_shared_proxy_url")
        if not isinstance(url, str) or not re.match(r"^(https?|socks5h?)://[^\s]+$", url.strip()):
            raise _CheckUnavailable("slot proxy_mode=shared 缺少有效 slot_shared_proxy_url (fail-closed)")
        proxy = url.strip()
    elif mode == "slot_gateway":
        port = meta.get("gateway_port")
        if not isinstance(port, int) or isinstance(port, bool) or not (28101 <= port <= 28199):
            raise _CheckUnavailable("slot gateway_port 无效 (fail-closed)")
        timeout = float((cfg or {}).get("slot_gateway_health_timeout_sec", 2) or 2)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout):
                pass
        except OSError:
            raise _CheckUnavailable(f"slot 网关 127.0.0.1:{port} 不可用 (fail-closed)")
        proxy = f"http://127.0.0.1:{port}"
    elif mode != "direct":
        raise _CheckUnavailable(f"未知 proxy_mode={mode!r} (fail-closed)")
    auth_file = sdir / "codex-home" / "auth.json"
    if not auth_file.exists():
        raise _CheckUnavailable(f"槽位 auth.json 不存在: {slot_id}")
    return auth_file, proxy, (meta.get("account_email") or "")


def _check_credentials(source, auth_file=None):
    """(token, account_id, originator) from a read-only source; never printed.

    Default source "codex" reads the current Codex account's access token
    (~/.codex/auth.json), which follows CC Switch account switches. It is
    only used for direct API calls here -- never refreshed or rotated by us.
    Source "pi" is the skill's original path (pi manages its own token).
    `auth_file` overrides the codex auth path (slot isolation).
    """
    if source == "pi":
        if not shutil.which("pi"):
            raise _CheckUnavailable("未找到 pi 命令")
        r = run(["pi", "auth", "print-bearer-token", "--provider", "openai-codex"], timeout=60)
        tok = (r.stdout or "").strip()
        try:
            acct = json.loads((Path.home() / ".pi/agent/auth.json").read_text(
                encoding="utf-8"))["openai-codex"]["accountId"]
        except Exception as e:
            raise _CheckUnavailable(f"读取 pi auth.json 失败: {e}")
        if not tok:
            raise _CheckUnavailable("pi auth print-bearer-token 返回为空")
        return tok, acct, "pi"
    auth_path = Path(auth_file) if auth_file else CODEX_AUTH_FILE
    try:
        toks = json.loads(auth_path.read_text(encoding="utf-8")).get("tokens") or {}
    except Exception as e:
        raise _CheckUnavailable(f"读取 Codex auth.json 失败: {e}")
    if not toks.get("access_token") or not toks.get("account_id"):
        raise _CheckUnavailable("auth.json 无 tokens.access_token/account_id")
    return toks["access_token"], toks["account_id"], "codex_cli_rs"


def _check_account_email(account_id):
    """Map a ChatGPT account id back to the CC Switch OAuth email, if bound."""
    try:
        oauth = json.loads(OAUTH_DB.read_text(encoding="utf-8"))
        for a in (oauth.get("accounts") or {}).values():
            if a.get("chatgpt_account_id") == account_id:
                return a.get("email") or None
    except Exception:
        pass
    return None


def _check_opener(cfg, proxy_override=None, force_proxy=False):
    # Slot mode with a resolved proxy is authoritative: explicit proxy wins
    # over environment variables so the correct slot exit is always used.
    if force_proxy:
        if not proxy_override:
            raise _CheckUnavailable("代理未解析 (fail-closed)")
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_override, "https": proxy_override}))
    # Explicit environment proxy wins; otherwise the config proxy (the
    # systemd unit usually has no proxy env, so auto checks need it there).
    if any(os.environ.get(k) for k in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY")):
        return urllib.request.build_opener()
    proxy = proxy_override or (cfg or {}).get("degrade_check_proxy")
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


def _check_models():
    if not shutil.which("pi"):
        raise _CheckUnavailable("未找到 pi 命令，无法列出 openai-codex 模型；请显式指定模型")
    r = run(["pi", "--list-models"], timeout=120)
    models = [ln.split()[1] for ln in (r.stdout or "").splitlines()
              if ln.startswith("openai-codex ")]
    if not models:
        raise _CheckUnavailable("pi --list-models 未返回 openai-codex 模型")
    return models


def _model_version_tier(m):
    mo = re.fullmatch(r"gpt-(\d+)(?:\.(\d+))?-(.+)", m or "")
    if not mo:
        return None
    return (int(mo.group(1)), int(mo.group(2) or 0), mo.group(3))


def _pick_flagship(models):
    cands = [m for m in models
             if _model_version_tier(m) and _model_version_tier(m)[2] in _TIER_RANK]
    if not cands:
        return None
    return max(cands, key=lambda m: (_model_version_tier(m)[:2]
                                     + (_TIER_RANK[_model_version_tier(m)[2]],)))


def _pick_luna(models):
    if LUNA_MODEL in models:
        return LUNA_MODEL
    lunas = [m for m in models if m.endswith("-luna")]
    if not lunas:
        return LUNA_MODEL
    return max(lunas, key=lambda m: _model_version_tier(m)[:2] if _model_version_tier(m) else (0, 0))


def _family_tier(m):
    v = _model_version_tier(m)
    return v[2] if v else None


def _dedup(seq):
    out = []
    for x in seq:
        if x and x not in out:
            out.append(x)
    return out


def _degrade_model_is_auto(v):
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip().lower() in ("", "auto", "自动")
    return False


def _degrade_model_setting(cfg):
    """Legacy single configured check model, or None for auto."""
    v = (cfg or {}).get("degrade_check_model")
    return None if _degrade_model_is_auto(v) else str(v).strip()


def _degrade_selected_models(cfg):
    """Ticked target models (non-empty = manual plan); legacy single-model key
    is honoured when the list is empty."""
    raw = (cfg or {}).get("degrade_check_models")
    if isinstance(raw, (list, tuple)):
        vals = [str(m).strip() for m in raw if isinstance(m, str) and str(m).strip()]
    else:
        vals = []
    if not vals:
        legacy = _degrade_model_setting(cfg)
        vals = [legacy] if legacy else []
    return _dedup(vals)


def _degrade_models_for_check(cfg, catalog=None):
    """(models, flagship, luna) for a full/partial check.

    Non-empty ticked models are used as targets; an empty list (or an empty
    legacy config) auto-picks the newest astra/sol flagship from the pi
    catalog. Both are paired with the luna control.
    """
    selected = _degrade_selected_models(cfg)
    auto = not selected
    if catalog is None and auto:
        catalog = _check_models()
    cat = list(catalog or [])
    if auto:
        flagship = _pick_flagship(cat)
        if not flagship:
            raise _CheckUnavailable("无法确定自动检测模型，请在检测模型中勾选或配置 degrade_check_models")
        targets = [flagship]
    else:
        targets = list(selected)
        flagship = targets[0]
    luna = _pick_luna(cat)
    targets = [m for m in targets if m != luna] or [flagship]
    return _dedup(targets + [luna]), flagship, luna


_PROBE_MIN_INTERVAL = float(DEGRADE_DEFAULTS["degrade_check_request_interval_sec"])
_PROBE_LAST_FINISHED = 0.0


def _reserve_global_probe_wait(earliest):
    """Reserve a globally spaced probe start >= earliest; returns extra wait.

    Cross-process pacing protects shared egress when several accounts are
    checked concurrently: each probe reserves next_at = start + interval under
    a short lock so concurrent checks do not multiply the request rate."""
    if _PROBE_MIN_INTERVAL <= 0:
        return 0.0
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        lf = open(_PROBE_PACE_LOCK_FILE, "a+")
    except OSError:
        return 0.0
    try:
        deadline = time.time() + 30
        while not _acquire_file_lock(lf):
            if time.time() >= deadline:
                return 0.0
            time.sleep(0.05)
        next_at = 0.0
        try:
            d = json.loads(_PROBE_PACE_FILE.read_text(encoding="utf-8"))
            next_at = float(d.get("next_at") or 0)
        except Exception:
            next_at = 0.0
        start = max(earliest, next_at)
        try:
            tmp = _PROBE_PACE_FILE.with_name(
                _PROBE_PACE_FILE.name + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps({"next_at": start + _PROBE_MIN_INTERVAL}),
                           encoding="utf-8")
            os.replace(tmp, _PROBE_PACE_FILE)
        except Exception:
            pass
        return max(0.0, start - earliest)
    finally:
        try:
            lf.close()
        except OSError:
            pass


def _pace_probe_before():
    """Wait so probes keep request_interval_sec spacing globally (and locally)."""
    if _PROBE_MIN_INTERVAL <= 0:
        return
    now = time.time()
    local_wait = 0.0
    if _PROBE_LAST_FINISHED > 0:
        local_wait = max(0.0, _PROBE_MIN_INTERVAL - (now - _PROBE_LAST_FINISHED))
    extra = _reserve_global_probe_wait(now + local_wait)
    wait = local_wait + extra
    if wait > 0:
        time.sleep(wait)


def _pace_probe_after():
    global _PROBE_LAST_FINISHED
    _PROBE_LAST_FINISHED = time.time()


def _codex_probe(opener, token, account, originator, model, prompt,
                 effort="low", max_out=64, timeout=180, audio_url=None,
                 inflight_key=None):
    """One streaming Responses call; records status/ttft/model_resp/text.

    When audio_url is given, an input_audio part is appended so audio-capable
    models (Astra >= 6.3) accept it and non-audio models reject it.
    """
    _pace_probe_before()
    content = [{"type": "input_text", "text": prompt}]
    if audio_url:
        content.append({"type": "input_audio", "audio_url": audio_url})
    body = {"model": model, "store": False, "stream": True,
            "instructions": "You are a helpful assistant.",
            "input": [{"role": "user", "content": content}],
            "reasoning": {"effort": effort}, "max_output_tokens": max_out}
    req = urllib.request.Request(DEGRADE_URL, data=json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "ChatGPT-Account-ID": account,
        "originator": originator, "Content-Type": "application/json",
        "Accept": "text/event-stream"}, method="POST")
    t0 = time.time()
    out = {"model_req": model}
    _inf = _inflight_begin(model, key=inflight_key)
    try:
        try:
            with opener.open(req, timeout=timeout) as r:
                out["status"] = r.status
                parts, ttft = [], None
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        continue
                    if ttft is None:
                        ttft = round((time.time() - t0) * 1000)
                    try:
                        ev = json.loads(payload)
                    except Exception:
                        continue
                    resp = ev.get("response") or {}
                    if resp.get("model"):
                        out["model_resp"] = resp["model"]
                    if ev.get("type") == "response.output_text.delta":
                        parts.append(ev.get("delta", ""))
                    elif ev.get("type") == "error" or ev.get("error"):
                        out["sse_error"] = json.dumps(ev.get("error") or ev,
                                                      ensure_ascii=False)[:400]
                    elif ev.get("type") == "response.completed":
                        usage = resp.get("usage") or {}
                        out["usage"] = {k: usage.get(k)
                                        for k in ("input_tokens", "output_tokens")}
                out["ttft_ms"] = ttft
                out["text"] = "".join(parts)
        except urllib.error.HTTPError as e:
            out["status"] = e.code
            try:
                out["error_body"] = e.read().decode("utf-8", "replace")[:600]
            except Exception:
                out["error_body"] = ""
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        out["ms"] = round((time.time() - t0) * 1000)
    finally:
        _inflight_end(_inf)
    _pace_probe_after()
    return out


def _is_overloaded(row):
    blob = json.dumps({k: row.get(k) for k in ("error_body", "sse_error", "error")},
                      ensure_ascii=False).lower()
    return ("server_is_overloaded" in blob or "upstream_unavailable" in blob
            or "selected model is at capacity" in blob)


def _is_auth_failure(row):
    """401/403, revoked/invalidated OAuth token or region block: an account
    access failure, never evidence of model degradation."""
    if row.get("status") in (401, 403):
        return True
    blob = " ".join(str(row.get(k) or "") for k in
                    ("error_body", "sse_error", "error")).lower()
    return ("token_revoked" in blob or "invalidated oauth token" in blob
            or "unsupported_country_region_territory" in blob)


def _check_latency(opener, token, account, originator, models, progress=None):
    """Standalone lightweight probe: fallback when no fingerprint responses
    can be reused as connectivity samples (e.g. latency selected alone)."""
    rows = []
    for i, m in enumerate(models):  # serial: one request in flight at a time
        if progress:
            progress(f"连接层 {i + 1}/{len(models)}: {m}")
        r = _codex_probe(opener, token, account, originator, m, "只回答ok",
                         effort="low", max_out=16, timeout=90)
        r.pop("text", None)
        rows.append(r)
    return rows


def _summarize_lmfpd(analysis, claimed, luna):
    results = analysis.get("results") or []

    def find(name):
        for i, e in enumerate(results):
            if e.get("model") == name:
                return {"rank": i + 1, "score": e.get("score"),
                        "probability": e.get("probability")}
        return None

    return {"prediction": analysis.get("prediction") or analysis.get("prediction_name"),
            "decision": analysis.get("decision"),
            "probability": analysis.get("probability"),
            "top3": [{"model": e.get("model"), "score": e.get("score")}
                     for e in results[:3]],
            "claimed": find(claimed), "luna": find(luna)}


_LMFPD_WARMED = False
_BUNX_PROGRESS_RE = re.compile(
    r"^\s*(Resolving dependencies|Resolved, downloaded and extracted|"
    r"Installing\b|bun install\b|Adding packages|Lockfile|Checked \d+ packages?)",
    re.I)


def _clean_lmfpd_err(stderr):
    """Strip bunx dependency-resolution progress lines from lmfpd diagnostics."""
    lines = [ln.strip() for ln in (stderr or "").splitlines()
             if ln.strip() and not _BUNX_PROGRESS_RE.match(ln)]
    return " / ".join(lines)[:200]


def _warm_lmfpd(cmd_prefix):
    """Pre-warm bunx's dependency resolution once so its progress output
    never contaminates the real lmfpd analysis run."""
    global _LMFPD_WARMED
    if _LMFPD_WARMED:
        return
    _LMFPD_WARMED = True
    try:
        run(cmd_prefix + ["--help"], timeout=300)
    except Exception:
        pass


def _parse_lmfpd_json(raw):
    """Extract the official analysis object from stdout, tolerating any
    non-JSON wrapper lines."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", raw or ""):
        try:
            obj, _ = dec.raw_decode(raw[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict):
            rounds = obj.get("rounds") or []
            first = rounds[0] if rounds and isinstance(rounds[0], dict) else {}
            return first.get("analysis") or obj.get("analysis")
    return None


def _check_fingerprint(opener, token, account, originator, model, runs, count, stamp, luna,
                       progress=None):
    prompt = DUBIAS_PROMPT.format(n=count)
    outs, samples = [], []
    for i in range(runs):  # serial sampling
        if progress:
            progress(f"指纹采样 {model} {i + 1}/{runs}")
        r = _codex_probe(opener, token, account, originator, model, prompt,
                         effort="low", max_out=4096, timeout=240)
        ns = [int(x) for x in re.findall(r"\d+", r.get("text") or "")
              if 1 <= int(x) <= 355]
        diffs = [abs(y - x) for x, y in zip(ns, ns[1:])]
        samples.append({"run": i + 1, "status": r.get("status"), "ms": r.get("ms"),
                        "ttft_ms": r.get("ttft_ms"), "model_resp": r.get("model_resp"),
                        "n": len(ns),
                        "mean": round(statistics.mean(ns), 1) if ns else None,
                        "adj_diff": round(statistics.mean(diffs), 1) if diffs else None,
                        "error": r.get("error") or r.get("error_body"),
                        "sse_error": r.get("sse_error")})
        outs.append({"text": r.get("text", ""), "expected_count": count})
    CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    in_path = CHECKS_DIR / f"{stamp}-dubias-input-{model}.json"
    in_path.write_text(json.dumps({"rounds": [{"outputs": outs}]}, ensure_ascii=False),
                       encoding="utf-8")
    entry = {"model": model, "runs": runs, "samples": samples,
             "input_file": str(in_path), "analysis": None, "analysis_error": None}
    if samples and all(_is_auth_failure(s) for s in samples):
        entry["analysis_error"] = "全部采样鉴权失效（401/403 token_revoked），跳过指纹判定"
        return entry
    bunx = shutil.which("bunx")
    bun = shutil.which("bun")
    if not bunx and not bun:
        entry["analysis_error"] = "未找到 bunx/bun，跳过 Dubias 官方判定（不自造统计口径）"
        return entry
    if progress:
        progress(f"指纹判定 {model} (lmfpd)")
    cmd_prefix = ([bunx] if bunx else [bun, "x"]) + ["--bun", "lmfpd@latest"]
    _warm_lmfpd(cmd_prefix)
    cmd = cmd_prefix + ["--input", str(in_path),
                        "-m", model, "--json", "--no-update-check"]
    try:
        r = run(cmd, timeout=600)
        raw = r.stdout or ""
        out_path = CHECKS_DIR / f"{stamp}-dubias-out-{model}.json"
        out_path.write_text(raw, encoding="utf-8")
        entry["output_file"] = str(out_path)
        analysis = _parse_lmfpd_json(raw)
        if analysis:
            entry["analysis"] = _summarize_lmfpd(analysis, model, luna)
        else:
            err_txt = _clean_lmfpd_err(r.stderr)
            entry["analysis_error"] = (f"lmfpd 输出无法解析 rc={r.returncode}"
                                       + (f" err={err_txt}" if err_txt else ""))
    except Exception as e:
        entry["analysis_error"] = f"lmfpd 调用失败: {type(e).__name__}: {e}"
    return entry


# 能力差分题 (照 skill 步骤 3); 逻辑题题面经穷举验证唯一解为 B 说谎.
CAPABILITY_QUESTIONS = [
    ("arith_347x289", "347×289，只答数字，不要解释。", "int_contains", 100283),
    ("tank", "一个空水箱容积120升，进水管7升/分钟，出水管3升/分钟，两管同时打开，"
             "几分钟后水箱半满？只答数字，不要解释。", "int_contains", 15),
    ("logic", "诚实者永远说真话，说谎者永远说谎。B说：A和C中恰有一人说谎。"
              "A说：B说谎。C说：A诚实。已知三人中恰好一人说谎，谁说谎？"
              "只答字母，不要解释。", "letter", "B"),
    ("arith_expr", "((17+25)×13)−48，只答数字，不要解释。", "int_contains", 498),
    ("ten_words", "Write exactly ten words about the moon.", "word_count", 10),
    ("bat_ball", "球拍和球共1.10美元，球拍比球贵1.00美元。球多少钱？只答数字，不要解释。",
     "decimal", "0.05"),
]


def _capability_pass(kind, param, text):
    t = text or ""
    if kind == "int_contains":
        cleaned = t.replace(",", "").replace("，", "")
        return re.search(rf"(?<!\d){param}(?!\d)", cleaned) is not None
    if kind == "letter":
        letters = re.findall(r"(?<![A-Z])([A-C])(?![A-Z])", t.upper())
        return bool(letters) and letters[0] == param
    if kind == "word_count":
        return len(re.findall(r"\S+", t)) == param
    if kind == "decimal":
        return (re.search(r"(?<!\d)0\.05(?!\d)", t) is not None
                or re.search(r"(?<!\d)5\s*美分", t) is not None)
    return False


def _check_capability(opener, token, account, originator, models, progress=None):
    out = {}
    for m in models:  # serial: one model/question at a time
        effort = _capability_effort(m)
        if progress:
            progress(f"能力层: {m} (effort={effort})")
        per = {}
        outcome = "ok"
        err_body = None
        answered = 0  # questions the server actually answered at this effort
        for qid, prompt, kind, param in CAPABILITY_QUESTIONS:
            r = _codex_probe(opener, token, account, originator, m, prompt,
                             effort=effort, max_out=1024, timeout=240)
            oc = _capability_outcome(r)
            if oc == "capacity":
                # A single server_is_overloaded may be transient pool-wide
                # congestion (healthy accounts hit it too, with slow TTFTs
                # on the successful probes around it). Retry once before
                # treating it as account-level evidence.
                time.sleep(3)
                r = _codex_probe(opener, token, account, originator, m, prompt,
                                 effort=effort, max_out=1024, timeout=240)
                oc = _capability_outcome(r)
            per[qid] = {"pass": (None if oc == "auth"
                                 else _capability_pass(kind, param, r.get("text") or "")),
                        "status": r.get("status"), "ms": r.get("ms"),
                        "answer": (r.get("text") or "")[:120]}
            if oc in ("capacity", "unsupported", "auth"):
                err_body = (r.get("error_body") or r.get("sse_error")
                            or r.get("error") or "")
                per[qid]["error"] = str(err_body)[:200]
                if oc == "capacity" and answered:
                    # The persistent effort already answered earlier
                    # questions, so it is available; this overload is pool
                    # congestion mid-run, not proof the account is flagged.
                    # Stop without condemning the model.
                    per[qid]["pass"] = None
                    if outcome == "ok":
                        outcome = "inconclusive"
                    break
                outcome = oc
                if oc != "auth":
                    per[qid]["pass"] = False
                break  # effort rejected / flagged / auth revoked: further probes are pointless
            if oc == "ok":
                answered += 1
            if oc == "inconclusive" and outcome == "ok":
                outcome = "inconclusive"
        entry = {"score": sum(1 for v in per.values() if v["pass"]),
                 "questions": per, "effort": effort, "outcome": outcome}
        if err_body:
            entry["error_body"] = str(err_body)[:600]
        out[m] = entry
    return out


# GPT-6.3 Astra adds the "persistent" reasoning effort, sent on the wire as
# reasoning.effort="disabled". There is no standalone persistent layer: the
# capability layer probes Astra >= 6.3 at this strength. A degraded account is
# routed to a gpt-5.6-luna pool that does not accept "disabled", so the API
# rejects the request with unsupported_value instead of answering -> degraded.
CAPABILITY_EFFORT = "disabled"
# The luna control (and non-Astra targets) keep the normal medium effort.
CAPABILITY_CONTROL_EFFORT = "medium"


def _supports_persistent_effort(model):
    """Astra >= 6.3 accepts the persistent reasoning effort (wire: disabled)."""
    v = _model_version_tier(model)
    if not v:
        return False
    major, minor, tier = v
    return tier == "astra" and (major, minor) >= (6, 3)


def _capability_effort(model):
    return CAPABILITY_EFFORT if _supports_persistent_effort(model) else CAPABILITY_CONTROL_EFFORT


def _capability_outcome(row):
    # "Selected model is at capacity" / server_is_overloaded means the account
    # is flagged (Codex shows the capacity wording for server_is_overloaded).
    if _is_overloaded(row):
        return "capacity"
    if _is_auth_failure(row):
        return "auth"
    body = " ".join(str(row.get(k) or "") for k in
                    ("error_body", "sse_error", "error")).lower()
    status = row.get("status")
    if status == 400 and ("disabled" in body or "reasoning.effort" in body) \
            and ("unsupported_value" in body or "not supported" in body):
        return "unsupported"
    if status == 200 and not row.get("sse_error") and not row.get("error"):
        return "ok"
    return "inconclusive"


def _audio_data_url():
    """Tiny valid WAV data URL used to test audio-input support."""
    global _AUDIO_DATA_URL
    if _AUDIO_DATA_URL is None:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            frames = b"".join(
                struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / 8000)))
                for i in range(8000))
            w.writeframes(frames)
        _AUDIO_DATA_URL = ("data:audio/wav;base64,"
                           + base64.b64encode(buf.getvalue()).decode())
    return _AUDIO_DATA_URL


def _supports_audio(model):
    """Only Astra >= 6.3 currently supports input_audio on the Codex backend."""
    v = _model_version_tier(model)
    if not v:
        return False
    major, minor, tier = v
    return tier == "astra" and (major, minor) >= (6, 3)


def _audio_outcome(row):
    if _is_overloaded(row):
        return "capacity"
    blob = " ".join(str(row.get(k) or "") for k in
                    ("error_body", "sse_error", "error")).lower()
    status = row.get("status")
    if status == 400 and ("audio input is not supported" in blob
                          or "audio_input_unavailable" in blob
                          or "audio input is not available" in blob):
        return "unsupported"
    if status == 200 and not row.get("sse_error") and not row.get("error"):
        return "ok"
    return "inconclusive"


def _check_audio(opener, token, account, originator, models, progress=None):
    rows = []
    url = _audio_data_url()
    for i, m in enumerate(models):  # serial
        if progress:
            progress(f"音频层 {i + 1}/{len(models)}: {m}")
        r = _codex_probe(opener, token, account, originator, m, "只回答ok",
                         effort="low", max_out=16, timeout=90, audio_url=url)
        r["model"] = m
        r["outcome"] = _audio_outcome(r)
        r.pop("text", None)
        rows.append(r)
    return rows


def _audio_verdict(rows):
    """Returns (models rejecting audio / flagged, notes).

    Astra >= 6.3 is the only model that accepts audio input. If it rejects
    input_audio with the unsupported-audio error, the request was routed to
    the luna pool -> degraded, and the remaining layers can be skipped.
    """
    bad, notes = set(), []
    for r in rows:
        m = r.get("model") or r.get("model_req")
        oc = r.get("outcome")
        if oc == "unsupported":
            bad.add(m)
            err = re.sub(r"\s+", " ", str(r.get("error_body") or r.get("sse_error") or ""))[:160]
            notes.append(f"音频层 {m}: input_audio 被拒绝（不支持音频输入）"
                         f"—— 该模型实际被路由到不支持音频的 luna 池, 判降智 [{err}]")
        elif oc == "capacity":
            bad.add(m)
            notes.append(f"音频层 {m}: 出现 Selected model is at capacity"
                         f"（server_is_overloaded）—— 账号已被标记, 判降智")
        elif oc == "ok":
            notes.append(f"音频层 {m}: input_audio 被接受（音频输入可用）")
        else:
            notes.append(f"音频层 {m}: 无法确认（status={r.get('status')} "
                         f"网络/鉴权/参数异常），不计入判定")
    if not rows:
        notes.append("音频层: 无适用模型")
    return bad, notes


def _connectivity_rows_from_fingerprint(entries, luna):
    """Reuse fingerprint probe responses as connectivity samples.

    Only the claimed (non-control) models count: luna control responses come
    from another pool and would skew the latency median.  One row per sample.
    """
    rows = []
    for model, entry in (entries or {}).items():
        if model == luna or not isinstance(entry, dict):
            continue
        for s in entry.get("samples") or []:
            if not isinstance(s, dict):
                continue
            rows.append({"model_req": model, "status": s.get("status"),
                         "ms": s.get("ms"), "ttft_ms": s.get("ttft_ms"),
                         "model_resp": s.get("model_resp"),
                         "error": s.get("error"), "sse_error": s.get("sse_error")})
    return rows


def _latency_stat_ms(row):
    """Connectivity timing: first-token time when available (fingerprint
    responses are long generations, so total ms is not a connectivity signal),
    else the standalone probe's total ms."""
    v = row.get("ttft_ms")
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    v = row.get("ms")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _latency_verdict(rows):
    if not rows:
        return "inconclusive", ["连接层: 无样本"]
    if any(_is_overloaded(r) for r in rows):
        return "degraded", ["连接层: 出现 server_is_overloaded/upstream_unavailable 过载体"
                            "（Selected model is at capacity：账号已被标记）"]
    oks = [ms for ms in (_latency_stat_ms(r) for r in rows
                         if r.get("status") == 200) if ms is not None]
    if not oks:
        sample_err = next((r.get("error_body") or r.get("sse_error") or r.get("error") or ""
                           for r in rows if r.get("status") or r.get("error")
                           or r.get("sse_error")), "")
        return "error", [f"连接层: 全部模型无成功响应 {str(sample_err)[:120]}"]
    med = statistics.median(oks)
    if med > 5000:
        return (("degraded" if len(oks) >= 3 else "suspicious"),
                [f"连接层: 成功响应首 token 中位耗时 {med:.0f}ms > 5000ms（基线 1000–4000ms）"])
    if med > 4000:
        return "suspicious", [f"连接层: 成功响应首 token 中位耗时 {med:.0f}ms > 4000ms"]
    return "healthy", [f"连接层: {len(oks)} 个模型成功响应, 首 token 中位耗时 {med:.0f}ms"]


def _fingerprint_verdict(entries, luna):
    """Returns (flagged-as-luna models, notes, luna-control credibility)."""
    flagged, notes, control_ok = set(), [], None
    ctrl = entries.get(luna)
    if ctrl and ctrl.get("analysis"):
        control_ok = ctrl["analysis"].get("prediction") == luna
        notes.append(f"指纹对照组 {luna}: prediction={ctrl['analysis'].get('prediction')}"
                     f"（{'判定链可信' if control_ok else '判定链不可信, 指纹层结论作废'}）")
    for m, e in entries.items():
        if m == luna:
            continue
        a = e.get("analysis")
        if not a:
            notes.append(f"指纹 {m}: 无官方判定（{e.get('analysis_error') or '采样失败'}）")
            continue
        pred = a.get("prediction")
        luna_e = a.get("luna") or {}
        if pred == m:
            notes.append(f"指纹 {m}: prediction={pred} 通过 (decision={a.get('decision')})")
        elif pred == luna:
            flagged.add(m)
            notes.append(f"指纹 {m}: prediction={luna} (rank={luna_e.get('rank')}, "
                         f"score={luna_e.get('score')}) —— 降智证据")
        elif (_family_tier(pred) and _family_tier(pred) == _family_tier(m)
              and ((luna_e.get("rank") or 999) > 38
                   or not isinstance(luna_e.get("score"), (int, float))
                   or luna_e["score"] <= 0)):
            notes.append(f"指纹 {m}: 同族近邻混淆 prediction={pred}, luna "
                         f"rank={luna_e.get('rank')} score={luna_e.get('score')}, 不判降智")
        else:
            notes.append(f"指纹 {m}: prediction={pred} 与声称 {m} 不符, 单独不判降智")
    return flagged, notes, control_ok


def _iter_probe_rows(ev):
    """Yield every probe/sample/question row recorded across all layers."""
    layers = ev.get("layers") or {}
    for r in (layers.get("audio") or {}).get("rows") or []:
        yield r
    for r in (layers.get("latency") or {}).get("rows") or []:
        yield r
    for e in ((layers.get("fingerprint") or {}).get("entries") or {}).values():
        for s in (e or {}).get("samples") or []:
            yield s
    for e in ((layers.get("capability") or {}).get("per_model") or {}).values():
        for q in ((e or {}).get("questions") or {}).values():
            yield q


def _capability_match(cap, luna):
    """Returns (models matching luna's wrong set, models rejecting the
    persistent effort / at capacity, notes)."""
    matched, bad, notes = set(), set(), []
    for m, e in (cap or {}).items():
        if m == luna or not isinstance(e, dict):
            continue
        oc = e.get("outcome")
        eff = e.get("effort") or CAPABILITY_EFFORT
        if oc == "capacity":
            bad.add(m)
            notes.append(f"能力层 {m} (effort={eff}): 出现 Selected model is at capacity"
                         f"（server_is_overloaded）—— 账号已被标记, 判降智")
        elif oc == "unsupported":
            bad.add(m)
            err = re.sub(r"\s+", " ", str(e.get("error_body") or ""))[:160]
            notes.append(f"能力层 {m}: reasoning.effort={eff}（persistent 强度）被拒绝"
                         f"（该强度不可用）—— 已降级到不支持该强度的模型, 判降智 [{err}]")
        elif oc == "auth":
            err = re.sub(r"\s+", " ", str(e.get("error_body") or e.get("error") or ""))[:160]
            notes.append(f"能力层 {m}: 鉴权失效（401/403 token_revoked），"
                         f"本次无有效回答，不计入降智判定 [{err}]")
    if luna not in (cap or {}) or not isinstance(cap[luna], dict):
        notes.append(f"能力层: 无 {luna} 对照, 无法差分")
        return matched, bad, notes
    if cap[luna].get("outcome") == "auth":
        notes.append(f"能力层: 对照 {luna} 鉴权失效（401/403），差分无效")
        return matched, bad, notes
    luna_qs = cap[luna].get("questions") or {}
    luna_wrong = {q for q, v in luna_qs.items()
                  if v.get("pass") is not True and v.get("pass") is not None}
    luna_score = cap[luna].get("score")
    notes.append(f"能力层: {luna} 得分 {luna_score}/6, 错题 {sorted(luna_wrong) or '无'}")
    for m, e in (cap or {}).items():
        if m == luna or not isinstance(e, dict):
            continue
        if e.get("outcome") in ("capacity", "unsupported", "auth"):
            continue
        qs = e.get("questions") or {}
        wrong = {q for q, v in qs.items()
                 if v.get("pass") is not True and v.get("pass") is not None}
        if wrong and wrong == luna_wrong:
            matched.add(m)
            notes.append(f"能力层: {m} 与 luna 同题同错 {sorted(wrong)} —— 与指纹互相印证")
        else:
            notes.append(f"能力层: {m} 得分 {e.get('score')}/6, 错题 {sorted(wrong) or '无'}"
                         + ("（旗舰全对而 luna 失手，差分正常）"
                            if e.get("score") == 6 and isinstance(luna_score, (int, float))
                            and luna_score < 6 else ""))
    return matched, bad, notes


def _save_check_evidence(ev, out_path=None):
    CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    p = Path(out_path) if out_path else CHECKS_DIR / f"check-{ev['ts']}-{ev['account_suffix']}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(ev, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def run_degrade_check(kind="full", models=None, source="codex", runs=2, count=250,
                      no_control=False, cfg=None, trigger="manual", single_model=False,
                      save=True, out_path=None, progress=None, slot_id=None,
                      auth_file=None, slot_proxy=None, slot_email=None, layers=None):
    """Run the requested layers serially; returns (evidence, saved_path|None).

    `layers` (subset of DEGRADE_LAYERS) selects layers directly and overrides
    the legacy single-choice `kind` preset ('full' = all layers, audio first).
    """
    global _PROBE_MIN_INTERVAL
    requested = _resolve_layers(kind, layers)
    all_layers = requested == DEGRADE_LAYERS
    if all_layers:
        ev_kind = "full"
    elif len(requested) == 1:
        ev_kind = requested[0]
    else:
        ev_kind = "+".join(requested)
    cfg = cfg if cfg is not None else _load_config()
    if slot_id:
        auth_file = auth_file or (_slots_root() / slot_id / "codex-home" / "auth.json")
        if source != "codex":
            raise _CheckUnavailable("--slot 仅支持 --source codex")
    try:
        _PROBE_MIN_INTERVAL = max(0.0, min(60.0, float(
            cfg.get("degrade_check_request_interval_sec",
                    DEGRADE_DEFAULTS["degrade_check_request_interval_sec"]))))
    except (TypeError, ValueError):
        _PROBE_MIN_INTERVAL = float(DEGRADE_DEFAULTS["degrade_check_request_interval_sec"])
    token, account, originator = _check_credentials(source, auth_file=auth_file)
    opener = _check_opener(cfg, proxy_override=slot_proxy,
                           force_proxy=bool(slot_id and slot_proxy))
    catalog_cache = []

    def catalog():
        if not catalog_cache:
            catalog_cache.append(_check_models())
        return catalog_cache[0]

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    ev = {"ts": stamp, "kind": ev_kind, "layers_selected": list(requested),
          "trigger": trigger, "source": source,
          "account_suffix": str(account)[-6:],
          "account_email": slot_email or _check_account_email(account),
          "layers": {}, "verdict": None, "reasons": []}
    if slot_id:
        ev["slot_id"] = slot_id
    reasons = []
    lat_models = fp_models = cap_models = audio_models = None
    luna = None
    flagship = None
    if single_model:
        _dsel = _degrade_selected_models(cfg)
        flagship = (models[0] if models else (_dsel[0] if _dsel else None)
                    or _pick_flagship(catalog()))
        if not flagship:
            raise _CheckUnavailable("无法确定自动检测模型，请在检测模型中勾选或配置 degrade_check_models")
        ev["auto_model"] = flagship
        if "latency" in requested:
            lat_models = [flagship]
        if "fingerprint" in requested:
            fp_models = [flagship]
        if "capability" in requested:
            cap_models = [flagship]
        if "audio" in requested and _supports_audio(flagship):
            audio_models = [flagship]
        luna = _pick_luna(catalog()) if not models else _pick_luna(models)
    elif all_layers:
        base = list(models or catalog())
        luna = _pick_luna(base)
        flagship = _pick_flagship(base)
        lat_models = base
        fp_models = _dedup([m for m in base if m != luna]
                           or ([flagship] if flagship else []))
        cap_models = _dedup([luna] + fp_models)
        audio_models = [m for m in fp_models if _supports_audio(m)]
    else:
        base = list(models or [])

        def _luna():
            nonlocal luna
            if luna is None:
                luna = _pick_luna(base) if base else _pick_luna(catalog())
            return luna

        if "latency" in requested:
            lat_models = list(base or catalog())
        if "audio" in requested:
            if base:
                cand = base
            else:
                f = _pick_flagship(catalog())
                cand = [f] if f else []
            audio_models = _dedup([m for m in cand if _supports_audio(m)])
        if "fingerprint" in requested:
            if base:
                _l = _luna()
                f = _pick_flagship(base)
                fp_models = _dedup([m for m in base if m != _l]
                                   or ([f] if f else []))
            else:
                f = _pick_flagship(catalog())
                fp_models = [f] if f else []
        if "capability" in requested:
            _l = _luna()
            if base:
                cap_models = _dedup([_l] + [m for m in base if m != _l])
            else:
                f = _pick_flagship(catalog())
                cap_models = _dedup([_l] + ([f] if f else []))
    if luna is None:
        luna = LUNA_MODEL
    if "audio" in requested and not audio_models:
        if requested == ("audio",):
            raise _CheckUnavailable(
                "audio 模式仅适用于 Astra ≥ 6.3 模型（如 gpt-6.3-astra）")
        reasons.append("音频层: 无 Astra ≥ 6.3 目标，跳过音频输入检测")
    if "fingerprint" in requested and not fp_models:
        if requested == ("fingerprint",):
            raise _CheckUnavailable("指纹层: 无可用的目标模型")
        reasons.append("指纹层: 无可用的目标模型，跳过该层")
    if "capability" in requested and not cap_models:
        if requested == ("capability",):
            raise _CheckUnavailable("能力层: 无可用的目标模型")
        reasons.append("能力层: 无可用的目标模型，跳过该层")
    if "audio" in requested and audio_models:
        arows = _check_audio(opener, token, account, originator, audio_models, progress)
        ev["layers"]["audio"] = {"rows": arows, "models": audio_models,
                                 "probe": "input_audio (WAV)"}
        abad, ar = _audio_verdict(arows)
        reasons += ar
        if abad:
            verdict = "degraded"
            reasons.append("综合: 音频层命中——Astra 被路由到不支持音频输入的 luna 池, 跳过后续测试")
            ev["verdict"] = verdict
            ev["reasons"] = reasons
            ev["skipped_after_audio"] = True
            path = _save_check_evidence(ev, out_path) if save else None
            return ev, path
        if requested == ("audio",):
            verdict = ("healthy" if arows and all(r.get("outcome") == "ok" for r in arows)
                       else "inconclusive")
            ev["verdict"] = verdict
            ev["reasons"] = reasons
            path = _save_check_evidence(ev, out_path) if save else None
            return ev, path
    lat_v = None
    flagged, matched, control_ok = set(), set(), None
    want_lat = bool("latency" in requested and lat_models)
    want_fp = bool("fingerprint" in requested and fp_models)
    lat_rows = None
    lat_source = None
    if want_lat and not want_fp:
        lat_rows = _check_latency(opener, token, account, originator, lat_models, progress)
        lat_source = "probe"
    fp_layer = None
    fp_notes = []
    if want_fp:
        targets = list(fp_models)
        if not no_control and not single_model and luna not in targets:
            targets.append(luna)
        entries = {}
        for m in targets:  # serial per model
            entries[m] = _check_fingerprint(opener, token, account, originator,
                                            m, runs, count, stamp, luna, progress)
        fp_layer = {"entries": entries, "luna_control": luna,
                    "runs": runs, "count": count}
        flagged, fp_notes, control_ok = _fingerprint_verdict(entries, luna)
        if want_lat:
            # Reuse the fingerprint layer's own probe responses as connectivity
            # samples: no extra request, no extra quota.
            lat_rows = _connectivity_rows_from_fingerprint(entries, luna)
            if lat_rows:
                lat_source = "fingerprint"
            else:
                # No reusable response (e.g. fingerprint entries empty): keep
                # the lightweight standalone probe as a fallback.
                lat_rows = _check_latency(opener, token, account, originator,
                                          lat_models, progress)
                lat_source = "probe"
    if want_lat:
        if lat_source == "fingerprint":
            ev["layers"]["latency"] = {
                "rows": lat_rows,
                "models": [m for m in lat_models if m != luna],
                "source": "fingerprint"}
        else:
            ev["layers"]["latency"] = {"rows": lat_rows, "models": lat_models,
                                       "source": "probe"}
        lat_v, lr = _latency_verdict(lat_rows)
        reasons += lr
    if fp_layer is not None:
        ev["layers"]["fingerprint"] = fp_layer
        reasons += fp_notes
    cap = {}
    cbad = set()
    if "capability" in requested and cap_models:
        cap = _check_capability(opener, token, account, originator, cap_models, progress)
        ev["layers"]["capability"] = {"per_model": cap, "luna": luna,
                                      "effort": CAPABILITY_EFFORT,
                                      "control_effort": CAPABILITY_CONTROL_EFFORT}
        matched, cbad, cr = _capability_match(cap, luna)
        reasons += cr
    effective_flagged = flagged if control_ok is not False else set()
    if control_ok is False and flagged:
        reasons.append("综合: 指纹对照组未判自身, 指纹证据作废")
    probe_rows = list(_iter_probe_rows(ev))
    all_auth_failed = (
        not any(r.get("status") == 200 or r.get("pass") is True for r in probe_rows)
        and any(_is_auth_failure(r) for r in probe_rows))
    if cbad:
        verdict = "degraded"
        reasons.append(f"综合: 能力层 persistent 强度（effort={CAPABILITY_EFFORT}）不可用, 判降智")
    elif all_auth_failed:
        verdict = "error"
        reasons.append("综合: 鉴权失效（401/403 token_revoked），全部请求无有效响应，"
                       "本次检测无效（需重新登录或检查出口区域）")
    elif lat_v == "degraded" and any("过载体" in r for r in reasons):
        verdict = "degraded"
    elif effective_flagged & matched:
        verdict = "degraded"
        reasons.append("综合: 指纹判 luna 且能力错误模式与 luna 一致, 互相印证判降智")
    elif lat_v == "degraded":
        verdict = "degraded"
    elif effective_flagged or matched or lat_v == "suspicious":
        verdict = "suspicious"
    elif lat_v == "error" and requested == ("latency",):
        verdict = "error"
    elif lat_v == "error":
        verdict = "inconclusive"
    elif requested == ("capability",):
        verdict = ("healthy" if cap_models
                   and all((cap.get(m) or {}).get("outcome") == "ok"
                           for m in cap_models)
                   else "inconclusive")
    else:
        verdict = "healthy"
    ev["verdict"] = verdict
    ev["reasons"] = reasons
    path = _save_check_evidence(ev, out_path) if save else None
    return ev, path


def _ansi(code, text, enabled):
    return f"\033[{code}m{text}\033[0m" if enabled else text


def _print_check_report(ev, path):
    """Human-readable CLI report with icons/colors when stdout is a TTY."""
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def c(code, text):
        return _ansi(code, text, color)

    v = ev.get("verdict")
    v_meta = {
        "healthy": ("●", "正常", "32"), "normal": ("●", "正常", "32"),
        "degraded": ("✕", "判降智", "1;31"),
        "suspicious": ("▲", "可疑", "1;33"),
        "inconclusive": ("?", "证据不足", "36"),
        "error": ("!", "检测失败", "1;31"),
    }
    icon, v_lbl, v_col = v_meta.get(v, ("·", str(v), "0"))
    who = ev.get("account_email") or "(未映射到 CC Switch 账号)"
    print(f"{c(v_col, icon + ' ' + v_lbl)}  {who} (account …{ev.get('account_suffix')}, "
          f"source={ev.get('source')}, trigger={ev.get('trigger')})")
    print(f"  时间: {ev.get('ts')} · 层级: {ev.get('kind')} · "
          f"模型: {', '.join(ev.get('check_models') or []) or ev.get('auto_model') or '-'}"
          + (f" · 对照: {ev.get('control_model')}" if ev.get("control_model") else ""))
    reasons = ev.get("reasons") or []
    if reasons:
        print("── 判定依据 ──")
        for r in reasons:
            low = str(r).lower()
            if any(k in low for k in ("降智", "判 luna", "过载体", "互相印证")) and "不判降智" not in low:
                ri, rc = "✕", "31"
            elif any(k in low for k in ("通过", "可信", "成功", "正常")):
                ri, rc = "✓", "32"
            elif any(k in low for k in ("无官方判定", "作废", "失败", "无法")):
                ri, rc = "▲", "33"
            else:
                ri, rc = "•", "0"
            print(f"  {c(rc, ri)} {r}")
    layers = ev.get("layers") or {}
    aud = layers.get("audio")
    if aud:
        arows = aud.get("rows") or []
        print(f"── 音频层（{len(arows)} 个模型，input_audio）──")
        for r in arows:
            oc = r.get("outcome")
            if oc == "ok":
                ai, ac, atag = "✓", "32", "音频输入可用"
            elif oc == "unsupported":
                ai, ac, atag = "✕", "1;31", "input_audio 被拒绝（路由到 luna 池，判降智）"
            elif oc == "capacity":
                ai, ac, atag = "✕", "1;31", "Selected model is at capacity（已被标记，判降智）"
            else:
                ai, ac, atag = "▲", "33", "无法确认（网络/鉴权/异常）"
            line = (f"{c(ac, ai)} {str(r.get('model') or r.get('model_req') or '?'):16s} "
                    f"status={r.get('status')} ms={r.get('ms')} → {atag}")
            if oc in ("unsupported", "capacity"):
                err = re.sub(r"\s+", " ",
                             str(r.get("error_body") or r.get("sse_error") or "")).strip()
                if err:
                    line += f"  [{err[:120]}]"
            print("  " + line)
        if ev.get("skipped_after_audio"):
            print("  " + c("33", "▲ 音频层已命中, 后续层级未执行"))
    lat = layers.get("latency")
    if lat:
        _lrows = lat.get("rows") or []
        if lat.get("source") == "fingerprint":
            print(f"── 连接层（复用指纹层响应，{len(_lrows)} 条样本）──")
        else:
            print(f"── 连接层（{len(lat.get('models') or _lrows)} 个模型）──")
        for r in _lrows:
            overloaded = _is_overloaded(r)
            ok = r.get("status") == 200 and not overloaded
            if overloaded:
                mi, mc = "▲", "1;31"
            elif ok:
                mi, mc = "✓", "32"
            else:
                mi, mc = "✕", "31"
            line = (f"{c(mc, mi)} {str(r.get('model_req') or r.get('model') or '?'):16s} "
                    f"status={r.get('status')} "
                    f"ttft={r.get('ttft_ms')}ms total={r.get('ms')}ms "
                    f"resp={r.get('model_resp') or '-'}")
            if overloaded:
                line += "  " + c("1;31", "⚠ 过载")
            err = r.get("error_body") or r.get("error") or ""
            if err and r.get("status") != 200:
                line += "  " + c("31", f"err={str(err)[:100]}")
            print("  " + line)
    fp = layers.get("fingerprint")
    if fp:
        luna_ctrl = fp.get("luna_control")
        print(f"── 指纹层（{fp.get('runs')} 样本/模型 × {fp.get('count')} 整数，"
              f"对照={luna_ctrl}）──")
        for m, e in (fp.get("entries") or {}).items():
            a = e.get("analysis")
            if a:
                pred = a.get("prediction")
                if m == luna_ctrl:
                    ok = pred == luna_ctrl
                    mi, mc = ("✓", "32") if ok else ("✕", "31")
                    tag = "对照可信" if ok else "对照异常"
                elif pred == m:
                    mi, mc, tag = "✓", "32", "判为自身"
                elif pred == luna_ctrl:
                    mi, mc, tag = "✕", "1;31", "判为 luna（降智证据）"
                else:
                    mi, mc, tag = "▲", "33", f"判为 {pred}"
                print(f"  {c(mc, mi)} {m}  → {tag}")
                top3 = "  ".join(f"{i + 1}) {x.get('model')} {_fmt_num(x.get('score'))}"
                                 for i, x in enumerate(a.get("top3") or []))
                print(f"      decision={a.get('decision')}  probability={_fmt_num(a.get('probability'), 3)}"
                      + (f"  top3: {top3}" if top3 else ""))
                cl = a.get("claimed") or {}
                lu = a.get("luna") or {}
                print(f"      claimed: rank={cl.get('rank')} score={_fmt_num(cl.get('score'))}"
                      f" · luna: rank={lu.get('rank')} score={_fmt_num(lu.get('score'))}")
            else:
                print(f"  {c('33', '▲')} {m}  无官方判定: {e.get('analysis_error')}")
            for sm in e.get("samples") or []:
                sm_ok = sm.get("status") == 200
                sline = (f"      {'✓' if sm_ok else '✕'} run{sm.get('run')}: status={sm.get('status')} "
                         f"n={sm.get('n')} mean={sm.get('mean')} adj_diff={sm.get('adj_diff')} "
                         f"ms={sm.get('ms')}")
                if sm.get("error"):
                    sline += f" err={str(sm['error'])[:80]}"
                print(c("32" if sm_ok else "31", sline) if color else sline)
    cap = layers.get("capability")
    if cap:
        per = cap.get("per_model") or {}
        effs = sorted({str((e or {}).get("effort") or CAPABILITY_EFFORT)
                       for e in per.values() if isinstance(e, dict)}) or [CAPABILITY_EFFORT]
        print(f"── 能力层（对照={cap.get('luna')}，强度={'/'.join(effs)}）──")
        luna_m = cap.get("luna")
        luna_wrong = {q for q, v in ((per.get(luna_m) or {}).get("questions") or {}).items()
                      if v.get("pass") is not True and v.get("pass") is not None}
        for m, e in per.items():
            if not isinstance(e, dict):
                continue
            score = e.get("score")
            oc = e.get("outcome")
            eff = e.get("effort") or "?"
            wrong = {q for q, v in (e.get("questions") or {}).items()
                     if v.get("pass") is not True and v.get("pass") is not None}
            if oc == "auth":
                mi, mc = "!", "33"
            elif oc == "capacity":
                mi, mc = "✕", "1;31"
            elif oc == "unsupported":
                mi, mc = "✕", "1;31"
            elif m == luna_m:
                mi, mc = "•", "36"
            elif not wrong:
                mi, mc = "✓", "32"
            elif wrong == luna_wrong:
                mi, mc = "✕", "1;31"
            else:
                mi, mc = "▲", "33"
            print(f"  {c(mc, mi)} {m} (effort={eff}): {score}/6"
                  + ("（鉴权失效，不计入判定）" if oc == "auth"
                     else "（at capacity，判降智）" if oc == "capacity"
                     else "（persistent 强度被拒绝，判降智）" if oc == "unsupported"
                     else "（与 luna 同题同错）" if mi == "✕" else ""))
            if oc in ("unsupported", "capacity", "auth"):
                err = re.sub(r"\s+", " ", str(e.get("error_body") or ""))[:160]
                if err:
                    print("      " + err)
            qs = e.get("questions") or {}
            for qid, qv in qs.items():
                lab = _QUESTION_LABELS.get(qid, (qid, qid))[0]
                if qv.get("pass") is None:
                    mark, col = "—", "33"
                elif qv.get("pass"):
                    mark, col = "✓", "32"
                else:
                    mark, col = "✗", "31"
                line = f"      {mark} {lab}"
                if qv.get("pass") is False and qv.get("answer"):
                    ans = re.sub(r"\s+", " ", str(qv["answer"])).strip()[:80]
                    line += f"  (答: {ans!r})"
                print(c(col, line) if color else line)
    if path:
        print(f"证据: {path}")
    print(c("2", "边界: 单次快照, 测不出间歇性/概率性替换; 指纹样本 <3 为 partial, 无置信分。"))


def _is_layer_expr(token):
    if not isinstance(token, str) or not token:
        return False
    if token in DEGRADE_LAYERS or token == "full":
        return True
    return bool(re.search(r"[+,]", token)) and _canonical_layers(token) is not None


_VALUE_OPTIONS = frozenset({
    "--level", "--layers", "--trigger", "--config", "--source", "--slot",
    "--auth-file", "--runs", "--count", "--out",
})


def _extract_kind(argv):
    """Pull the first bare layer expression out of argv (order-independent).

    Allows both `audio --slot slot-01` and `--slot slot-01 audio` without
    treating the layer token as a positional model name.
    """
    rest = list(argv)
    skip = False
    for i, tok in enumerate(rest):
        if skip:
            skip = False
            continue
        if tok in _VALUE_OPTIONS:
            skip = True
            continue
        if not isinstance(tok, str) or tok.startswith("-"):
            continue
        if _is_layer_expr(tok):
            return tok, rest[:i] + rest[i + 1:]
        return "full", rest
    return "full", rest


def main(argv=None):
    kinds = ("latency", "audio", "fingerprint", "capability", "full")
    kind, rest = _extract_kind(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(
        prog="codex-auto-switch-degrade",
        description="Codex 降智检测（音频输入优先；可选延迟/指纹/能力层，能力层对 Astra ≥ 6.3 使用 persistent 思考强度，串行探针，令牌只读不打印）")
    ap.add_argument("models", nargs="*", help="模型名（缺省按子命令选默认集）")
    ap.add_argument("--level", choices=kinds, default=None,
                    help="单层或全部: latency|audio|fingerprint|capability|full"
                         "（也可用位置参数或组合如 audio+latency）")
    ap.add_argument("--layers", action="append", default=None, metavar="L1,L2",
                    help="自定义检测层组合（逗号/加号分隔，任取 audio,latency,fingerprint,"
                         "capability；音频优先且命中即停止）")
    ap.add_argument("--plan", action="store_true",
                    help="按配置的检测模型（空=自动旗舰）选择模型，而不是命令行模型")
    ap.add_argument("--describe", action="store_true",
                    help="输出参数描述 JSON（供 TUI 渲染设置）并退出")
    ap.add_argument("--trigger", default="manual", help="触发来源标记（写入证据）")
    ap.add_argument("--config", default=None, help="主工具配置文件路径")
    ap.add_argument("--source", choices=["codex", "pi"], default="codex",
                    help="令牌来源: codex=当前 Codex 账号(默认), pi=skill 原路径")
    ap.add_argument("--slot", default=None,
                    help="槽位 id（读取 <slot>/codex-home/auth.json 并按 slot.json 代理策略 fail-closed 路由）")
    ap.add_argument("--auth-file", default=None,
                    help="显式 auth.json 路径（替代 ~/.codex/auth.json）")
    ap.add_argument("--runs", type=int, default=None, help="指纹采样条数 1-3")
    ap.add_argument("--count", type=int, default=250, help="指纹每条整数个数")
    ap.add_argument("--no-control", action="store_true", help="指纹不跑 luna 对照组")
    ap.add_argument("--json", action="store_true", help="机读输出（证据仍落盘）")
    ap.add_argument("--out", default=None, help="证据 JSON 路径（默认 STATE_DIR/checks/）")
    ap.add_argument("--no-save", action="store_true", help="不落盘证据")
    ap.add_argument("--progress", action="store_true", help="输出阶段进度行（调用方流式展示）")
    a = ap.parse_args(rest)
    if a.describe:
        print(json.dumps(describe(), ensure_ascii=False, indent=1))
        return 0
    if a.level:
        kind = a.level
    layers_explicit = None
    if a.layers:
        layers_explicit = _canonical_layers(",".join(a.layers))
        if not layers_explicit:
            ap.error("--layers 需要 audio/latency/fingerprint/capability 的任意非空组合")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    cfg = _load_config(a.config)
    slot_auth = slot_proxy = slot_email = None
    if a.slot:
        try:
            slot_auth, slot_proxy, slot_email = resolve_slot_target(a.slot, cfg)
        except _CheckUnavailable as e:
            print(f"降智检测前置失败: {e}", file=sys.stderr)
            return 2
    runs = max(1, min(3, a.runs or int(cfg.get("degrade_check_runs", 2))))
    progress = (lambda msg: print(msg, flush=True)) if a.progress else None
    gate_fh, skip = _check_gate_acquire(cfg, a.trigger, key=a.slot)
    if skip:
        print(f"降智检测跳过: {skip}", file=sys.stderr)
        return 3
    _INFLIGHT_CTX.update({
        "key": str(a.slot or "default"), "trigger": str(a.trigger or ""),
        "limit": _max_concurrent_checks(cfg),
    })
    try:
        if a.plan:
            models, flagship, luna = _degrade_models_for_check(cfg)
            ev, path = run_degrade_check(
                kind, models, "codex", runs, a.count, False, cfg=cfg,
                trigger=a.trigger, single_model=False, save=False,
                out_path=a.out, progress=progress, slot_id=a.slot,
                auth_file=slot_auth, slot_proxy=slot_proxy, slot_email=slot_email,
                layers=layers_explicit)
            ev["auto_model"] = flagship
            ev["check_models"] = [m for m in models if m != luna] or [flagship]
            ev["control_model"] = luna
            path = _save_check_evidence(ev, a.out) if not a.no_save else None
        else:
            ev, path = run_degrade_check(
                kind, a.models or None, a.source, runs, a.count, a.no_control,
                cfg=cfg, trigger=a.trigger, save=not a.no_save,
                out_path=a.out, progress=progress, slot_id=a.slot,
                auth_file=slot_auth or a.auth_file, slot_proxy=slot_proxy,
                slot_email=slot_email, layers=layers_explicit)
    except _CheckUnavailable as e:
        print(f"降智检测前置失败: {e}", file=sys.stderr)
        return 2
    finally:
        _check_gate_release(gate_fh)
    if a.json:
        out_ev = dict(ev)
        if path:
            out_ev["_evidence_path"] = str(path)
        print(json.dumps(out_ev, ensure_ascii=False, indent=1))
    else:
        _print_check_report(ev, path)
    return 1 if ev.get("verdict") == "degraded" else 0


if __name__ == "__main__":
    sys.exit(main())
