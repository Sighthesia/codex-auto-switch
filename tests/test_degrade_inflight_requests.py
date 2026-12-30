"""In-flight concurrency reflects real HTTP probe requests, not just check permits."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-inflight-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
os.environ.pop("CODEX_AUTO_SWITCH_DEGRADE_LOCKED", None)


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_inflight", ROOT / "codex-auto-switch")
deg = _load("deg_inflight", ROOT / "tools" / "degrade-check.py")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
deg._PROBE_MIN_INTERVAL = 0.0
cfg = {"degrade_check_min_interval_sec": 0,
       "degrade_check_max_concurrent": 2,
       "degrade_check_request_interval_sec": 0,
       "language": "zh"}
Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"]).write_text(
    json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

DELAY = 0.45


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        time.sleep(DELAY)
        body = (b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                b'data: [DONE]\n\n')
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def log_message(self, *args):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
deg.DEGRADE_URL = f"http://127.0.0.1:{port}/responses"
deg._INFLIGHT_CTX.update({"key": "slot-11", "trigger": "manual", "limit": 2})

barrier = threading.Barrier(2)
results = []
errors = []


def probe(key):
    try:
        opener = urllib.request.build_opener()
        barrier.wait(timeout=5)
        results.append(deg._codex_probe(
            opener, "tok", "acct", "codex", "gpt-6.3-astra", "只回答ok",
            inflight_key=key))
    except Exception as e:
        errors.append(e)


threads = [threading.Thread(target=probe, args=(k,), daemon=True)
           for k in ("slot-11", "slot-12")]
for t in threads:
    t.start()

seen_two = False
deadline = time.time() + 5
while time.time() < deadline:
    st = cas._degrade_concurrency_status(cfg)
    if st["current"] == 2 and st["peak"] == 2:
        seen_two = True
        assert st["checks"] == 0, st
        assert {r["key"] for r in st["active"]} == {"slot-11", "slot-12"}, st
        assert all(r["model"] == "gpt-6.3-astra" for r in st["active"]), st
        assert set(cas._degrade_concurrency_signature(st)[2][i][1]
                   for i in range(2)) == {"slot-11", "slot-12"}
        break
    time.sleep(0.02)
assert seen_two, "two concurrent HTTP probes were not observed as 2 in-flight requests"
for t in threads:
    t.join(timeout=10)
assert not errors, errors
assert len(results) == 2 and all(r["text"] == "ok" for r in results), results

st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 0 and st["active"] == [] and st["checks"] == 0, st
assert st["peak"] == 2 and set(st["peak_keys"]) == {"slot-11", "slot-12"}, st
assert list(cas.STATE_DIR.glob("degrade-check-inflight-*.json")) == []
srv.shutdown()
srv.server_close()
print("ALL DEGRADE IN-FLIGHT REQUEST TESTS PASSED")
