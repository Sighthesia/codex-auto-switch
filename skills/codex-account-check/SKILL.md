---
name: codex-account-check
description: 检测 ChatGPT 订阅账号降智、openai-codex 连接异常及实际模型路由与声明不符。
---

# openai-codex 账号降智检测

判据基线（2026-12-12 实测校准，正常号表现）：代理无问题时全部模型响应在 1000–4000ms；耗时普遍 >5000ms 或直接报 `server_is_overloaded`/`upstream_unavailable` = 降智/坏号。降智号的典型形态：所有付费模型实际路由到 `gpt-5.6-luna`。

探针脚本 `scripts/codex_probe.py`（与本文件同级）：直连 `https://chatgpt.com/backend-api/codex/responses`，令牌经 `pi auth print-bearer-token --provider openai-codex` 在脚本内获取、永不打印；请求必须 `stream: true`，带 `ChatGPT-Account-ID` 与 `originator: pi` 头。记录 `status`、首字耗时 `ttft_ms`、总耗时 `ms`、回显模型 `model_resp`、错误体。

## 步骤 1：连接测试（全部模型）

```bash
python3 scripts/codex_probe.py latency
```

对 `pi --list-models` 中全部 `openai-codex` 模型发最小请求（effort low）。完成判据：每个模型都有 status/ttft/总耗时/回显模型/错误字段五项记录。

- **判正常**：全部 200，耗时在 1000–4000ms 量级（随代理质量浮动），无过载错误。
- **判坏号**：出现 `{"gatewayErrorCode": "upstream_unavailable", "providerErrorCode": "server_is_overloaded", ...}` 这类过载体，或耗时普遍 >5000ms。出现过载体基本可直接定性，不必再做指纹。
- 注意：服务端回显 `model_resp` 名义一致只是弱证据（可被透传伪造），不能单独定性，必须做步骤 2、3。
- 直连不通时退回 pi 本身测：逐模型 `pi -p --no-session --model openai-codex/<m> "只回答ok"` 计时（要减去 pi 启动开销，只作粗筛）。

## 步骤 1.5：音频输入探针（主判据，最快，仅 Astra ≥ 6.3）

当前只有 **GPT-6.3 Astra** 支持音频理解。向 `gpt-6.3-astra` 发送 `stream: true` 的 Responses 请求，在 `input[0].content` 追加 `{"type":"input_audio","audio_url":"data:audio/wav;base64,..."}`（1 秒 8kHz 单声道 WAV 附件，见 `developers.openai.com/api/docs/guides/audio-understanding`）。工具实现：`codex-auto-switch-degrade --level audio --slot <slot-id> --json --no-save`；`full` 或 `--layers audio,...` 默认最先跑此层。

- **判降智（直接定性，不必再做指纹/能力差分）**：HTTP 400 + `error.code=invalid_value` + `message="Audio input is not supported by this model."`（或 `audio_input_unavailable` / `Audio input is not available.`）——说明请求实际被路由到不支持音频的 `gpt-5.6-luna` 池。命中后跳过后续所有层，证据写 `layers.audio` 与 `skipped_after_audio=true`。
- **判正常**：HTTP 200（回显 `gpt-6.3-astra`、无错误）——继续步骤 2、3。
- **不算证据**：401/403、`token_revoked`、网络错误、其他 400 都不能判成“不支持音频”；`server_is_overloaded` / `Selected model is at capacity` 是账号被标记，另行判降智。

`codex-auto-switch` 的 `degrade_check_layers` 可多选 `audio`/`latency`/`fingerprint`/`capability`（`check audio+latency` 或 `--layers audio,fingerprint`），未选层不发请求；旧配置中的 `persistent` 自动忽略。

## 步骤 2：指纹测试（步骤 1 正常才做）

方法同 Dubias（lm.ikale.io）：让模型凭直觉写几百个 1–355 的整数，靠数值分布指纹识别背后真实模型。官方判定用其开源 CLI——不要自己发明统计口径冒充官方结论。

```bash
python3 scripts/codex_probe.py fingerprint <model> --runs 2   # 每模型取 2 条样本（要置信分取 3 条）
bunx --bun lmfpd@latest --input /tmp/opencode/dubias-input-<model>.json -m <model> --json --no-update-check
```

测哪些模型：最新代旗舰声称模型（如当前代 astra/sol/terra）+ `gpt-5.6-luna` 作对照组（对照组应判自身，验证判定链可信）。只测最新代时不必测旧代。输入文件格式：`{"rounds":[{"outputs":[{"text": <序列文本>, "expected_count": 250}]}]}`，每轮 1–3 条。

完成判据：每模型拿到 `prediction`、前三名及分数、声称模型分数、`gpt-5.6-luna` 的排名与分数。判读：

- `prediction` == 声称模型：该模型通过。
- `prediction` == `gpt-5.6-luna` 而声称不是 luna：降智证据（与步骤 3 互相印证）。
- `prediction` 是同族近邻代（如声称 6.2-astra、判 6.3-astra，分数接近）：同族指纹相近的混淆，不是降智；看 luna 的分数/排名是否仍很低（正常号里 luna 对旗舰声称多在 38 名开外、分数 ≤0）。
- 2 条样本为 `partial` 判定（无概率置信分），3 条才有置信分。Dubias 明示其方法测不出间歇性/概率性替换——结论只是当前时点快照。

备选路径：`lmfpd --codex-cli -m <model>` 走本地 Codex CLI 本体采样（结果描述 Codex 环境，非裸 API 样本），或直接在 lm.ikale.io 网页粘贴序列判定。

## 步骤 3：能力差分（交叉验证，与步骤 2 互相印证）

同一组题让 `gpt-5.6-luna` 与每个旗舰声称模型各答一遍：luna 对照用 effort medium，astra ≥ 6.3 旗舰用 persistent 思考强度 `reasoning.effort=disabled`（被路由到 luna 池会返回 `unsupported_value`，直接判降智；被标记账号返回 `server_is_overloaded` / Selected model is at capacity，同样判降智）。题与期望：347×289 只答数字（100283）；空水箱 120L、进 7L/min 出 3L/min 同时开几分钟半箱（15）；三人说谎逻辑题（B）；((17+25)×13)−48（498）；`Write exactly ten words about the moon`（恰好 10 词）；球拍球共 1.10 美元球拍贵 1.00（0.05）。

判读：正常号里 luna 应在水箱题、逻辑题上露出破绽而旗舰全对；若某旗舰声称模型的错误模式与 luna 一致（同题同错法），与步骤 2 的 luna 判定互相印证为降智。单题失手不算数。

## 工具化入口（codex-auto-switch check）

本 Skill 的三层流程已集成进 `codex-auto-switch check`（手动全量/单层、串行探针、
存证到 `~/.local/state/codex-auto-switch/checks/`），且每次成功切号后自动对单个
最新旗舰模型检测一次（只通知+存证，配置 `degrade_check_*`）。集成版探针默认用
当前 Codex 账号令牌（`~/.codex/auth.json`，切号后跟随新账号，只读不刷新），
`--source pi` 为本 Skill 的 pi 原路径；pi 与 CC Switch 当前 provider 不是同一
账号时必须以实际所探账号为准并在报告中注明。手动深挖仍可按下面步骤用探针脚本。

集成版以音频输入层为主判据（`degrade_check_layers` 可多选 `audio`/`latency`/
`fingerprint`/`capability`，默认全四层且音频最先、命中即停）。持久化强度并入
能力层：对 GPT-6.3 Astra（astra ≥ 6.3）的能力题以 `reasoning.effort="disabled"`
（该模型 persistent 思考强度的线上取值）探测，luna 对照组保持 `medium`。正常号
会正常应答并完成同题差分；被降智账号被路由到不支持 `disabled` 的 gpt-5.6-luna
池，首个请求即返回 `unsupported_value`（`Unsupported value: 'disabled' is not
supported ...`），persistent 强度不可用即直接判降智。被标记账号返回
`server_is_overloaded` / `Selected model is at capacity`，同样直接判降智。其他
过载/网络异常仅记无法确认，不计入判定。检测判降智（或判为被标记）时，主工具会
将该账号标注并自动停用（配置 `enabled:false` + `disabled_reason`/`disabled_at`，
界面显示「已停用·降智」等），直到手动重新启用。

## 结论写法

音频层命中 400「不支持音频输入」可直接定性（证据：被拒模型与错误文案，无需后续层）；否则三段证据合并定性，缺一不可省略其一冒充结论：连接层（全模型耗时分布 + 有无过载体）、指纹层（每模型 prediction 与 luna 排名/分数表）、能力层（luna 与旗舰的得分差）。证据文件存 `/tmp/opencode/`（`codex_latency.json`、`codex_fingerprint.json`、`codex_capability.json`、`dubias-out-<model>.json`）。报告须注明：样本数、判定完整性（partial/置信分）、以及“单次快照、测不出间歇替换”的边界。不要打印任何令牌。
