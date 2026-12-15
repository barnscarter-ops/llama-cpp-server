// ecosystem.config.cjs — PM2 process definitions for llama-cpp-server
//
// Register with:  pm2 start ecosystem.config.cjs          (starts paused or running)
// Start:          pm2 start local-llm                    (start if stopped)
// Stop:           pm2 stop local-llm                     (stop without removing)
// Remove:         pm2 delete local-llm                   (remove from PM2 entirely)
//
// TUNED SETTINGS:
//   - Model: NVIDIA Nemotron 3.5 Lightning 30B-A3B Q4_K_M (100% GPU offload)
//   - Context: 64k (15.26 GB peak VRAM at filled ctx — tuned sweep 2026-08-04)
//   - KV Cache: F16 (faster AND higher quality than q4_0 on this model; KV is
//     tiny thanks to GQA, so f16 fits even at 64k)
//   - Flash attention: auto (on) — REQUIRED: off costs ~20% tg and +1.3 GB VRAM
//   - ubatch 1024: +24% prefill vs 512 (2.3k t/s at 32k ctx)
//   - Speculative/MTP: none — model has no MTP tensors; ngram spec tested at
//     8% acceptance (net slower). Do not enable.
//   - Continuous batching: on
//   - Native tool calling: yes (3/3 on bench; prior DeepSeek model had none)
//   - Quality bench: benchmarks/bench-qwen36-iq3.json + bench-qwen36-iq3-tuned.json
//     (humaneval is seed-noisy ±2 on this model; fail mode is reasoning loops
//     that never terminate — the guardian auto-retries non-streaming
//     finish_reason=length responses with a nudged seed, see llama-guardian.py)
//
// NOTE: This config registers local-llm as STOPPED by default.
//       llama-guardian starts it on demand via port 8080 proxy.
//       Parallel kept at 1 — single slot, matches bench config.

module.exports = {
  apps: [
    // The former CUDA/4060 Ti entry was removed 2026-08-11: its IQ3_XXS model
    // was deleted along with every other quant — Q4_K_M below is deliberately
    // the only model on disk. The CUDA b9550 build itself is still in this
    // directory if a rollback ever needs it (it would need a model re-download).

    // ─────────────────────────────────────────────────────────────────────
    //  local-llm — Vulkan backend on the R9700 (32GB).
    //
    //  MODEL CUTOVER 2026-08-12: Qwen3.6-35B → Nemotron 3.5 Lightning 30B-A3B.
    //  Nemotron wins on every metric (R9700 Vulkan, b10362 build, tuned sweep):
    //    - tg128: 152 t/s vs 133 t/s (+14%)
    //    - code_gen: 138 t/s vs 90 t/s (+53% with --reasoning off)
    //    - reasoning: 136 t/s vs 121 t/s (+12%)
    //    - Same tool-call JSON correctness, more concise output
    //  MTP tested and REJECTED on Vulkan: 90 t/s with spec vs 152 t/s without
    //  (draft forward-pass overhead dominates; 66% acceptance can't overcome it).
    //  KV q8_0, ubatch 1024 also tested — no gain or slight regression.
    //  See: benchmarks/nemotron-tuning-sweep-*.json + bench-nemotron-vs-qwen-*.json
    //
    //  ROLLBACK: change --model back to Qwen3.6-35B-A3B-UD-Q4_K_M.gguf, remove
    //  --reasoning off, and point cwd/exe back to llama-cpp-server-vulkan (b10275).
    //  The Qwen GGUF is NOT deleted — it stays on disk for instant rollback.
    //
    //  Build: b10362 (4801e3c56) required for nemotron_h_moe architecture.
    //  Previous b10275 build in ..\llama-cpp-server-vulkan\ is the rollback.
    // ─────────────────────────────────────────────────────────────────────
    {
      name: "local-llm",
      // Wrapper, not the exe — Windows kill-reliability fix for llama-server
      // above (this entry is the one that hit the 687-restart loop 2026-08-07).
      script: "C:\\Workspace\\Infrastructure\\llama-cpp-server\\launch-llama.cjs",
      cwd: "C:\\Workspace\\Infrastructure\\llama-cpp-server-cuda-b13298",

      // ── X870E PROFILE (2026-08-18): CUDA on the 4060 Ti 16GB ─────────
      // The R9700 (and its Vulkan build + Nemotron pairing) moved to the
      // AIWA candidate with the transplant. Carter's directive 2026-08-18:
      // NEVER run Nemotron on this machine — its Q4_K_M is 23.7 GB and can
      // only partial-offload here. This box runs Qwen3.8-27B UD-IQ3_XXS
      // (11.9 GB, released 2026-08-14, dense, vision-capable) fully
      // offloaded on the CUDA b10488 build. The Vulkan b10362 dir and the
      // Nemotron GGUF stay on disk untouched — they are the future AIWA's.
      env: {},

      args: [
        // GLM-4.7-Flash UD-IQ3_XXS (MoE 31B-A3B, 12.9 GB): CUTOVER 2026-08-19
        // after 3-worker debate + full bench (benchmarks/4060ti-finalist-report-2026-08-19.md):
        //   - tg128 90.1 t/s (Qwen3.6 IQ3 control: 82.9) | pp2048 2787 t/s
        //   - HumanEval 10/10, tools 3/3, workflow wall 17.0s vs Qwen 19.4s
        //   - KV f16 REQUIRED: q8_0 KV fails context creation on deepseek2
        //     arch (b10488 bug); f16 also beats q8_0 on tg for ALL bench models.
        //     NEVER mix K/V quant types (catastrophic slow path).
        //   - ctx 202752: full native context, verified to load at 15,856/16,380
        //     MiB post-restart (627 MiB desktop overhead, display on iGPU).
        //     MLA/slabbed KV: VRAM flat 65k→202k.
        //   - Sampler: repeat-penalty 1.0 + min-p 0.01 MANDATORY (loops without).
        // ROLLBACK: point --model back to Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf,
        // restore q8_0 KV + ctx 131072, drop the sampler flags (kept on disk).
        // ══ QWEN3.6-35B SEAT (2026-08-26, TRIAL PASSED): replaces GLM as the
        // Workbench seat. GLM is capped at 49152 on 16 GB (131k spills 3.7 GB
        // shared, tg 35.7). Qwen3.6 verified live 2026-08-26 @ 131k: 15,360 MB
        // dedicated + 352 MB shared (no spill), tg 82 t/s, tool calls clean,
        // enable_thinking:false fully suppresses reasoning (empty <think>
        // prefill gate confirmed in template AND live). Known quirk: golf-
        // style prompts ("write a one-liner") trigger perfectionism loops.
        // ROLLBACK: GLM path + ctx 49152 (commit 47437bf).
        // CUTOVER 2026-12-14: Qwen4-35B-A3B-UD-IQ2_S + Engram IQ4_NL on CUDA 12.4 b13298.
        // Tuned 98304 ctx / q4_0 KV / draft-mtp: ~149 tok/s gen, 10/10 HumanEval, 3/3 tools,
        // ~15.2-15.3 GiB peak VRAM (~1.1 GiB desktop headroom vs 15.88 GiB at q8_0),
        // 0 MiB shared spill. --fit off prevents auto layer offload; -lzm on pages
        // Engram lazily on CPU. --reasoning off replaces deprecated chat_template_kwargs.
        // ROLLBACK: revert cwd/exe to llama-cpp-server-cuda-b10488 and Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf.
        "C:\\Workspace\\Infrastructure\\llama-cpp-server-cuda-b13298\\llama-server.exe",
        "--model",      "C:\\Workspace\\Infrastructure\\llama-cpp-server\\models\\Qwen4-35B-A3B\\Qwen4-35B-A3B-UD-IQ2_S-00001-of-00002.gguf",
        "--ple",        "C:\\Workspace\\Infrastructure\\llama-cpp-server\\models\\Qwen4-35B-A3B\\Qwen4-35B-A3B-engram-IQ4_NL.gguf_file",
        "--host",       "127.0.0.1",
        "--port",       "8081",
        "--alias",      "local-llm",
        "--gpu-layers", "99",
        "--fit",        "off",
        "-ot",          "per_layer_token_embd=CPU",
        "--ctx-size",   "98304",
        "--cache-type-k", "q4_0",
        "--cache-type-v", "q4_0",

        "--parallel",   "1",
        "--jinja",
        "--batch-size",  "2048",
        "--ubatch-size", "1024",
        "--cont-batching",
        "--flash-attn",  "on",
        "-lzm",          "on",
        "--spec-type",   "draft-mtp",
        "--reasoning",   "off",
        "--repeat-penalty", "1.0",
        "--min-p",      "0.01",
      ],

      exec_mode: "fork",
      autorestart: true,
      watch: false,
      max_memory_restart: "45G",

      min_uptime: "30s",
      max_restarts: 5,
      restart_delay: 3000,
      kill_timeout: 20000,
      shutdown_with_message: true,       // wrapper listens for PM2's IPC 'shutdown' and tree-kills the exe

      log_date_format: "YYYY-MM-DD HH:mm:ss",
      error_file: "C:\\Workspace\\Infrastructure\\llama-cpp-server\\logs\\local-llm-error.log",
      out_file:   "C:\\Workspace\\Infrastructure\\llama-cpp-server\\logs\\local-llm-out.log",
    },

    // ─────────────────────────────────────────────────────────────────────
    //  llama-guardian — on-demand lifecycle proxy for llama-server.
    //
    //  Owns port 8080 (where MCC connects). Proxies to llama on
    //  internal port 8081. Pre-warms llama when MCC boots, and
    //  stops llama after 30 min idle. See llama-guardian.py for full docs.
    //
    //  This app ALWAYS auto-starts (~40MB RAM). It controls local-llm's
    //  lifecycle — local-llm itself stays stopped until the guardian or a
    //  user starts it.
    // ─────────────────────────────────────────────────────────────────────
    {
      name: "llama-guardian",

      // Run the guardian with the system Python (has aiohttp installed).
      script: "C:\\Workspace\\Infrastructure\\llama-cpp-server\\qwen-queue\\llama-guardian.py",
      interpreter: "python",
      cwd: "C:\\Workspace\\Infrastructure\\llama-cpp-server",
      env: {
        HERMES_DECIDER_ENABLED: "false",
        FLEET_DEFAULT_SEAT: "clerk",
        // Origin defaults are true so a delete+start keeps router+swap
        // ownership. Consult auto-restores to clerk after 15 min idle.
        FLEET_ROUTER: "true",
        FLEET_SWAP_OWNER: "true",
        // consult idle restore TTL: 900s (15 min) auto-return to fast clerk.
        CONSULT_IDLE_RESTORE_S: "900",
      },

      exec_mode: "fork",
      autorestart: true,                 // Guardian must always be up — it's the gateway
      watch: false,
      max_memory_restart: "500M",

      // Crash-loop protection
      min_uptime: "10s",
      max_restarts: 5,
      restart_delay: 5000,

      log_date_format: "YYYY-MM-DD HH:mm:ss",
      error_file: "C:\\Workspace\\Infrastructure\\llama-cpp-server\\logs\\llama-guardian-error.log",
      out_file:    "C:\\Workspace\\Infrastructure\\llama-cpp-server\\logs\\llama-guardian-out.log",
    },
  ],
};
