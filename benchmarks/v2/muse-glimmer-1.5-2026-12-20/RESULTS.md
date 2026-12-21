# Muse Glimmer 1.5 (30B) vs Local Models — AIWA R9700 Benchmark (2026-12-20)

Benchmarked on **AIWA CT 210 (AMD R9700 32.6 GiB, Vulkan)** with stock power limits (**R9700 300W**, **i5-13600K RAPL PL1/PL2 181W/181W**). `llama-qwen4.service` was paused only during the `:8090` benchmark window and restored afterward.

- **Muse Glimmer 1.5 runtime:** `llama.cpp b13550` (`60623da`), built natively in CT 210 (`/opt/llama-b13550/src/build/bin/llama-server`, Vulkan) — includes merged PR `#35153` (`muse-glimmer-1.5` vision/video projector) and `draft-dflash2`.
- **Muse Glimmer 1.5 weights:** Official Meta lossless QAT INT4 GGUFs (`meta-models/Muse-Glimmer-1.5-30B-GGUF`, staged in `/mnt/model-library/aiwa/Muse-Glimmer-1.5-30B/` with `SHA256SUMS.txt`):
  - `Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` (14.61 GB)
  - `dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` (1.75 GB)
  - `mmproj-Muse-Glimmer-1.5-30B-INT4.gguf` (1.55 GB)
- **Qwen3.8-27B incumbent runtime:** Exact production binary and flags from `/opt/llama/swap-qwen-consult.sh` (only `--port 8090`).
- **Qwen4-35B-A3B (`clerk`):** Reference numbers from Dec 14 benchmark (`benchmarks/v2/qwen4-2026-12-14/RESULTS.md`, `b13298`).
- **Environment caveat:** During all runs on 2026-12-20, Docker container `mav-rag-ingest` was actively pinning ~10 CPU cores (`994%` CPU) on the AIWA host. With 300W GPU + 181W CPU stock limits, NUT reported `ups.load` peaking at `160%` (`OL OVER LB`) on the 375W CyberPower ST Series; per Carter's explicit instruction, overload alarms were logged and disregarded while `OB` (mains outage) and thermal (`edge < 90°C`, `junction < 105°C`) guards stayed active.

---

## 1. Side-by-Side Comparison

| Metric | Muse Glimmer 1.5 (`low`) | Muse Glimmer 1.5 (`high`) | Qwen3.8-27B (`consult`, live) | Qwen4-35B-A3B (`clerk`, Dec 14) |
| :--- | :--- | :--- | :--- | :--- |
| **Role fit** | Fast consult / backup | **Primary `consult` replacement** | Current `consult` incumbent | `clerk` incumbent (keep!) |
| **Context / KV** | 262K / `f16` (1M fits @ `q8_0`) | 262K / `f16` (1M fits @ `q8_0`) | 262K / `q8_0` | 262K / `q8_0` |
| **Speculative draft** | `draft-dflash2` (`n-max 15`) | `draft-dflash2` (`n-max 15`) | `draft-mtp` (`Q4_0`) | Embedded `draft-mtp` |
| **Load time** | `12.3 s` | `12.3 s` | `29.8 s` | `15.1 s` |
| **Coding Gen TPS (median)** | **`94.9 tok/s`** | **`69.9 tok/s`** | `48.4 tok/s` | `139.3` (off) / `142.2` (on) |
| **Short Prefill TPS (median)** | **`310.4 tok/s`** | **`251.6 tok/s`** | `156.3 tok/s` | `1,860.5 tok/s` |
| **Long Prefill (32–50K ctx)** | **`1,089.9 tok/s`** | **`1,042–1,070 tok/s`** | `583.3–660.6 tok/s` | — |
| **Long Gen (32–50K ctx)** | **`112.7 tok/s`** | **`80.2–97.1 tok/s`** | `30.1–31.1 tok/s` | — |
| **Draft accept rate (coding)** | `32%` (`3450/10755`) | `23%` (`19496/83265`) | `60%` (`21659/36069`) | `83%` off / `69%` on |
| **Peak GPU (VRAM + GTT)** | **`25,071 MiB` (`24.5 GiB`)** | **`25,562 MiB` (`25.0 GiB`)** | `35,595 MiB` (`32,616` + `2,979` GTT spill!) | `30,425–30,469 MiB` (`29.7 GiB`) |
| **Peak CT 210 RAM** | `3,607 MB` (`6,422` @ 32K) | `2,698 MB` (`5,675` @ 50K) | `9,323 MB` | `3,933–4,055 MB` |
| **Peak Temp (edge / junc)** | `62°C / 85°C` | `71°C / 97°C` | `69°C / 93°C` | — |
| **HumanEval-10** | **`10/10`** | **`10/10`** | `10/10` | `9/10` off / `10/10` on |
| **Native Tools (3)** | **`3/3`** | **`3/3`** | `3/3` | `3/3` |
| **Workflow prompts (5)** | **`5/5`** (`59.1 s` total) | **`5/5`** (`410.3 s` total) | `4/5` (`wf-01` hit 8K cap, empty!) | — |
| **Total Coding Suite Wall** | **`59.1 s`** | **`410.3 s`** | `755.1 s` | `21.9 s` off / `75.1 s` on |
| **Avg output tok / reasoning chars** | `232 tok` / `476 chars` | `1,392 tok` / `5,024 chars` | `1,871 tok` / `6,852 chars` | — |
| **Coding truncations (`length`)** | `0` | `0` | `1` (`wf-01`, 8,192 tok) | `0` |

---

## 2. Probes A / B / B2 / C (DFlash-2 & Context Scaling on `b13550`)

| Probe | Config | Load | Mem (`VRAM+GTT`) | Code TPS | Vision TPS | Tool TPS |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Probe A** | 262K `f16`, `--mmproj`, no draft | `22.5 s` | `22,434 MiB` (`21.9 GiB`) | `28.5` | `33.9` | `33.5` |
| **Probe B** | 262K `f16`, `--mmproj`, `draft-dflash` `n-max 15` | `20.9 s` | `24,629 MiB` (`24.1 GiB`) | `62.5` | `202.5` | `113.3` |
| **Probe B2** | 262K `f16`, `--mmproj`, `draft-dflash2` `n-max 15` | **`11.4 s`** | `24,628 MiB` (`24.1 GiB`) | **`69.9`** | `170.3` | `106.7` |
| **Probe C (512K)** | 512K `q8_0`, `--mmproj`, `draft-dflash2` `n-max 15` | `21.4 s` | `26,320 MiB` (`25.7 GiB`) | `58.4` | — | — |
| **Probe C (1M)** | **1,048,576** `q8_0`, `--mmproj`, `draft-dflash2` `n-max 15` | `15.2 s` | **`31,906 MiB` (`31.2 GiB`)** | **`57.8`** | — | — |

- `draft-dflash2` delivered **2.45×–3.3×** speedup on coding, **~5×** on vision OCR, and **~3.2×** on tool calls for only **+2.2 GiB** VRAM and clean compatibility with `--mmproj`.
- Because 39 of Glimmer's 52 layers use a 2,048-token sliding window, even **full 1M context (`1,048,576`)** fits inside the R9700 (`31.2 GiB / 32.6 GiB`) at `57.8 tok/s`.

---

## 3. Slot-1 `consult` 5-Task Head-to-Head (`bench-consult.py`)

| Task | Glimmer 1.5 (`high`) | Qwen3.8-27B (`consult`) | Winner |
| :--- | :--- | :--- | :--- |
| **`consult-vision-ocr`** (6 exact dashboard values + root cause) | **PASS** (6/6), `29.6 s`, `534 pp`, `83.1 tg`, `7,723 rc` — caught stale lock + drift + `403` | **PASS** (6/6), **`14.1 s`**, `353 pp`, `52.9 tg`, `1,517 rc` — caught drift + lock | **Qwen3.8** on wall time (`2×` faster, less overthinking); **Glimmer** caught `403` too |
| **`consult-longctx-64k`** (~43–47K tokens, 2 facts ~40K apart) | **PASS**, **`47.7 s`**, **`1,042 pp`**, **`80.2 tg`**, `1,561 rc` | **PASS**, `93.3 s`, `583 pp`, `30.1 tg`, `1,040 rc` | **Glimmer (`2.0×` faster wall, `1.8×` prefill, `2.7×` gen)** |
| **`consult-hard-bug`** (asyncio lock/cancellation pool, `8,192` cap) | **FAIL** (`finish=length`, `176.0 s`, `37,107 rc`, empty output) | **FAIL** (`finish=length`, `213.1 s`, `35,010 rc`, empty output) | **Tie** (both overthought past 8K tokens; Glimmer reached the same point 37s faster) |
| **`consult-arch-constraints`** (5 hard infra constraints, <350 words) | **PASS (human review)** — strict keyword regex missed `"single-slot"`/`"no co-residency"`; **201 words**, **`51.9 s`**, `10,820 rc` | **PASS**, 244 words, `157.4 s`, `24,438 rc` | **Glimmer (`3.0×` faster, crisper, equal/better accuracy)** |
| **`consult-depth-32k-tool`** (~27–29K tokens + `edit_file`, `max_tokens=3000`) | **PASS**, **`27.5 s`**, **`1,070 pp`**, **`97.1 tg`**, **`297 rc`** (`low`: **`26.4 s`**, **`112.7 tg`**, **`34 rc`**!) | **PASS**, `54.9 s`, `661 pp`, `31.1 tg`, `1,065 rc` | **Glimmer (`2.0–2.1×` faster wall, `3.1–3.6×` gen, `3.6–31×` less thinking)** |
| **Consult Total** | **4/5 practical** (3/5 regex), **`333.3 s` wall** | **4/5**, `533.4 s` wall | **Muse Glimmer 1.5** |

### Workflow Prompt Quality Notes
- **`wf-01-powershell-spaces`:** `Glimmer high` switched cleanly to native `Get-FileHash -Path $Path -Algorithm SHA256` (`90.8 s`, 4,409 tok); `Glimmer low` fixed quoting in `cmd.exe /c "certutil -hashfile `"$Path`" SHA256"` (**`1.8 s`, 153 tok**); `Qwen3.8-27B` **hit the 8,192-token cap and returned empty output** after `187.4 s`.
- **`wf-02-refactor`**, **`wf-03-pytest`**, **`wf-04-stack-trace`**, **`wf-05-concurrency`:** All three configs produced correct answers. `Glimmer low` answered all 5 in ~31s total; `Glimmer high` took ~235s; `Qwen3.8` took ~535s.

---

## 4. Verdict & Recommendation

- **Slot 1 (`consult`) → YES, promote `Muse-Glimmer-1.5-30B-INT4-Q4_K` + `DFlash-2` + `mmproj` to replace `Qwen3.8-27B`.**
  - **2× faster at deep context** (`80–113 tok/s` vs `30–31 tok/s`, `1,042–1,090` vs `583–661` prefill) and **1.8× faster on coding wall time** (`410s` vs `755s` at `high`, **`59s`** at `low`).
  - **Uses ~10 GiB less GPU memory** (`25.0 GiB` vs `35.6 GiB`, eliminating Qwen3.8's `2.9 GiB` GTT spillover!) and fits **up to 1M context** if ever needed (recommend **512K `q8_0`** at `25.7 GiB` or **262K `f16`** at `24.1–25.0 GiB` for comfortable margin).
  - **Matches or beats quality** on every task tested (`10/10` HE, `3/3` tools, `5/5` workflow vs `4/5`, `4/5` practical consult vs `4/5` — with zero deep-context reasoning explosion and bonus native video support).
  - **Operational tip:** Default `consult` to `reasoning_effort: "low"` (or `"medium"`) for quick tool/code edits and pass `"high"` only for hard architecture/audit one-shots (and raise `max_tokens` >= `12288` for truly hard reasoning bugs since both models hit `8192` on `consult-hard-bug`).
- **Slot 2 (`clerk`) → KEEP `Qwen4-35B-A3B-UD-Q4_K_XL`.**
  - Still faster (`139–142 tok/s` gen, `1,860 tok/s` prefill, `21.9s` coding wall) for always-on mechanical tool execution.

### Recommended Launch Command (if promoting to Slot 1)
```bash
LD_LIBRARY_PATH=/opt/llama-b13550/src/build/bin \
  /opt/llama-b13550/src/build/bin/llama-server \
  -m /mnt/model-library/Muse-Glimmer-1.5-30B/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf \
  --mmproj /mnt/model-library/Muse-Glimmer-1.5-30B/mmproj-Muse-Glimmer-1.5-30B-INT4.gguf \
  --image-max-tokens 4096 \
  --model-draft /mnt/model-library/Muse-Glimmer-1.5-30B/dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf \
  --spec-type draft-dflash2 --spec-draft-n-max 15 -ngld 999 \
  --host 0.0.0.0 --port 8080 \
  -ngl 999 --fit off -c 262144 -fa on \
  -ctk f16 -ctv f16 -b 2048 -ub 1024 -np 1 \
  --jinja --alias muse-glimmer-1.5
```
*(Swap `-c 262144 -ctk f16 -ctv f16` → `-c 524288 -ctk q8_0 -ctv q8_0` for 512K at `~25.7 GiB`, or `-c 1048576 -ctk q8_0 -ctv q8_0` for 1M at `~31.2 GiB`.)*
