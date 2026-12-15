# Qwen4-35B-A3B Benchmark & Tuning Results (2026-12-14)

Benchmarked with `llama.cpp b13298` (`4b6414fa9`) across both GPUs using `benchmarks/v2/qwen4-2026-12-14/bench-coding.py` (18-task coding + native tool-calling suite).

## Summary of Selected Production Configs

| Slot | Host / GPU | Model & Quant | Context / KV | Gen (median) | Prefill | MTP Accept | HumanEval | Tools | Peak VRAM / Spill | RAM |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Slot 2 (`clerk`)** | AIWA CT 210 (R9700 32 GB Vulkan) | `Qwen4-35B-A3B-UD-Q4_K_XL` + `engram-IQ4_NL` | `262144` / `q8_0` | **139.3 tok/s** (off) / **142.2 tok/s** (on) | **1,860.5 tok/s** | **83%** (off) / **69%** (on) | **9/10** (off) / **10/10** (on) | **3/3** | 30,425 / 32,624 MiB | 3.9 / 16 GB |
| **Slot 3 (`local-llm`)** | WorkBench (RTX 4060 Ti 16 GB CUDA 12.4) | `Qwen4-35B-A3B-UD-IQ2_S` + `engram-IQ4_NL` | `98304` / `q4_0` | **~149 tok/s** | **~1,700 tok/s** | **82%** | **10/10** | **3/3** | ~15.2 / 16.4 GiB (~1.1 GiB headroom, **0 MiB spill**) | Lazy CPU (`-lzm on`) |
| **Slot 1 (`consult`)** | AIWA CT 210 (R9700 32 GB Vulkan) | `Qwen3.8-27B-UD-Q6_K` + `mtp-Q4_0` + `mmproj-F16` | `262144` / `q8_0` | ~41–48 tok/s | ~940 tok/s | — | Dense 6-bit + Vision | — | ~28.5 GiB | — |

## Baselines & Alternative Sweeps Tested

### WorkBench RTX 4060 Ti (16 GB CUDA 12.4, `b13298`, `--reasoning off`)
- **Selected (`98k / q8_0 / draft-mtp`):** `148.6 tok/s` median gen, `1,863.2 tok/s` prefill, `82%` MTP, `10/10` HumanEval, `3/3` tools, `24.5 s` wall, `6.2 s` load, `15,883 MiB` peak, `0 MiB` shared spill.
- **`131k / q4_0 / draft-mtp`:** `149.6 tok/s` median gen, `1,684.8 tok/s` prefill, `82%` MTP, `10/10` HumanEval, `3/3` tools, `24.5 s` wall, `15,769 MiB` peak, `0 MiB` spill.
- **`65k / q8_0 / draft-mtp` (probe):** `138.6 tok/s` gen, `1,772.3 tok/s` prefill, `15,279 MiB` peak, `0 MiB` spill.
- **`131k / q8_0` (no MTP):** `74.1 tok/s` median gen, `1,999.2 tok/s` prefill, `10/10` HumanEval, `3/3` tools, `36.8 s` wall, `15,377 MiB` peak, `0 MiB` spill.
- **`Ternary-Bonsai-2.5-27B-PTQ1_0-mtp` (`prism-b12232`, `131k / q8_0 / draft-mtp`):** `101.1 tok/s` median gen, `84%` MTP, `10/10` HumanEval, `3/3` tools, `30.6 s` wall, `11,965 MiB` peak, `0 MiB` spill.
- **Prior incumbent (`Qwen3.6-35B-A3B-UD-IQ3_XXS`, `b10488`, `131k / f16`):** `81.0 tok/s` gen, `10/10` HumanEval, `3/3` tools, `31.0 s` wall, `15,642 MiB` peak.

### AIWA CT 210 R9700 (32 GB Vulkan, `b13298`)
- **Selected (`262k / q8_0 / -ub 1024 / draft-mtp / --reasoning off`):** `139.3 tok/s` median gen, `1,860.5 tok/s` prefill (up to `2,337.8 tok/s` w/o MTP), `83%` MTP, `9/10` HumanEval, `3/3` tools, `21.9 s` wall, `15.1 s` load, `30,425 MiB` peak GPU, `3,933 / 16,384 MB` CT 210 RAM.
- **Same config with `--reasoning on` (per-request thinking):** `142.2 tok/s` median gen, `69%` MTP, `10/10` HumanEval, `3/3` tools, `75.1 s` wall, `30,469 MiB` peak GPU, `4,055 / 16,384 MB` CT 210 RAM.
- **`131k / f16 / -ub 1024 / draft-mtp / --reasoning off`:** `142.0 tok/s` median gen, `1,978.3 tok/s` prefill, `79%` MTP, `9/10` HumanEval, `3/3` tools, `25.3 s` wall, `28,700 MiB` peak GPU.
- **Prior incumbent (`Ornith-1.5-35B-Q5_K_M`, `131k / f16 / --reasoning off`):** `119.7 tok/s` median gen, `8/10` HumanEval, `3/3` tools, `21.5 s` wall, `26,297 MiB` GPU.

## Key Tuning Findings
- **Embedded MTP (`--spec-type draft-mtp`)** nearly doubled generation speed on both CUDA (`74 -> 149 tok/s`) and R9700 Vulkan (`~85 -> 139–150 tok/s`) at `82–87%` acceptance.
- **Lazy Engram (`--ple ... -ot per_layer_token_embd=CPU -lzm on`)** kept CT 210 RAM usage at ~4 GB out of 16 GB with zero GPU spill.
- **`--fit off`** is required in `b13298` to prevent automatic context reduction or surprise layer offloading.
- **`--reasoning off`** in `b13298` cleanly suppresses default thinking (`0` reasoning chars emitted) while allowing per-request opt-in thinking without swapping models.
