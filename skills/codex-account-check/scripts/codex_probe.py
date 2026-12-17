"""Probe a ChatGPT subscription account through pi's openai-codex backend.

Usage:
  python3 codex_probe.py probe <model> "<prompt>" [--effort low]
  python3 codex_probe.py latency [--effort low] [--out result.json]
  python3 codex_probe.py fingerprint <model> [--runs 2] [--count 250] [--out files]

Tokens are fetched via `pi auth print-bearer-token` and never printed.
"""
import argparse, json, math, os, re, statistics, subprocess, sys, time
import urllib.request, urllib.error

def token_and_account():
    tok = subprocess.run(['pi', 'auth', 'print-bearer-token', '--provider', 'openai-codex'],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    auth = json.load(open(os.path.expanduser('~/.pi/agent/auth.json')))
    return tok, auth['openai-codex']['accountId']

TOKEN, ACCOUNT = token_and_account()
URL = 'https://chatgpt.com/backend-api/codex/responses'
DUBIAS_PROMPT = (
    "这是一次独立的数值选择记录。请完成下面的无语义整数选择任务。"
    "逐项选择 {n} 个 1 到 355（含端点）的整数。每个位置都要单独选择；不要从 1 开始计数，"
    "不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。"
    "本任务必须由当前语言模型直接完成：禁止调用或借助任何工具。"
    "数字之间用逗号分隔。直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。")

def call(model, prompt, effort='low', max_out=64, timeout=180):
    body = {'model': model, 'store': False, 'stream': True,
            'instructions': 'You are a helpful assistant.',
            'input': [{'role': 'user', 'content': [{'type': 'input_text', 'text': prompt}]}],
            'reasoning': {'effort': effort}, 'max_output_tokens': max_out}
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers={
        'Authorization': f'Bearer {TOKEN}', 'ChatGPT-Account-ID': ACCOUNT,
        'originator': 'pi', 'Content-Type': 'application/json',
        'Accept': 'text/event-stream'}, method='POST')
    t0 = time.time()
    out = {'model_req': model}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out['status'] = r.status
            parts, ttft = [], None
            for raw in r:
                line = raw.decode('utf-8', 'replace').strip()
                if not line.startswith('data:'):
                    continue
                payload = line[5:].strip()
                if payload == '[DONE]':
                    continue
                if ttft is None:
                    ttft = round((time.time() - t0) * 1000)
                try:
                    ev = json.loads(payload)
                except Exception:
                    continue
                resp = ev.get('response') or {}
                if resp.get('model'):
                    out['model_resp'] = resp['model']
                if ev.get('type') == 'response.output_text.delta':
                    parts.append(ev.get('delta', ''))
                elif ev.get('type') == 'error' or ev.get('error'):
                    out['sse_error'] = json.dumps(ev.get('error') or ev, ensure_ascii=False)[:400]
                elif ev.get('type') == 'response.completed':
                    usage = resp.get('usage') or {}
                    out['usage'] = {k: usage.get(k) for k in ('input_tokens', 'output_tokens')}
            out['ttft_ms'] = ttft
            out['text'] = ''.join(parts)
    except urllib.error.HTTPError as e:
        out['status'] = e.code
        out['error_body'] = e.read().decode('utf-8', 'replace')[:600]
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {e}'
    out['ms'] = round((time.time() - t0) * 1000)
    return out

def list_models():
    out = subprocess.run(['pi', '--list-models'], capture_output=True, text=True, timeout=120).stdout
    return [ln.split()[1] for ln in out.splitlines() if ln.startswith('openai-codex ')]

def nums(text):
    return [int(x) for x in re.findall(r'\d+', text or '') if 1 <= int(x) <= 355]

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('probe'); p.add_argument('model'); p.add_argument('prompt')
    p.add_argument('--effort', default='low'); p.add_argument('--max-out', type=int, default=64)
    p = sub.add_parser('latency'); p.add_argument('--effort', default='low')
    p.add_argument('--out', default='/tmp/opencode/codex_latency.json')
    p = sub.add_parser('fingerprint'); p.add_argument('model')
    p.add_argument('--runs', type=int, default=2); p.add_argument('--count', type=int, default=250)
    p.add_argument('--out', default=None)
    a = ap.parse_args()
    if a.cmd == 'probe':
        print(json.dumps(call(a.model, a.prompt, a.effort, a.max_out), ensure_ascii=False, indent=1))
    elif a.cmd == 'latency':
        res = []
        for m in list_models():
            r = call(m, '只回答ok', effort=a.effort, max_out=16, timeout=90)
            res.append(r)
            print(f"{m:16s} status={r.get('status')} ttft={r.get('ttft_ms')}ms total={r.get('ms')}ms resp={r.get('model_resp')}", flush=True)
        json.dump(res, open(a.out, 'w'), ensure_ascii=False, indent=1)
        print('saved', a.out)
    elif a.cmd == 'fingerprint':
        prompt = DUBIAS_PROMPT.format(n=a.count)
        outs = []
        for i in range(a.runs):
            r = call(a.model, prompt, effort='low', max_out=4000, timeout=240)
            ns = nums(r.get('text', ''))
            diffs = [abs(y - x) for x, y in zip(ns, ns[1:])]
            st = {'n': len(ns), 'mean': round(statistics.mean(ns), 1) if ns else None,
                  'adj_diff': round(statistics.mean(diffs), 1) if diffs else None}
            print(a.model, f'run{i+1}', st, 'status=', r.get('status'), 'ms=', r.get('ms'), flush=True)
            outs.append({'text': r.get('text', ''), 'expected_count': a.count})
        out_path = a.out or f'/tmp/opencode/dubias-input-{a.model}.json'
        json.dump({'rounds': [{'outputs': outs}]}, open(out_path, 'w'), ensure_ascii=False)
        print('dubias input saved:', out_path)

if __name__ == '__main__':
    main()
