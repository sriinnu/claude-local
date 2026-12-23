# Muse Glimmer 1.5 vs Qwen4-35B-A3B vs Qwen3.8-27B — 2026-12-20

Cloud A/B before replacing the local Qwen3.8-27B slot. Glimmer via OpenRouter with `provider.zdr=true`
(Vercel has no ZDR provider for it), the Qwens via Vercel AI Gateway (ZDR providers).

Harness: `muse-ab-harness.py`, kept beside this file but not committed: its Rust test vectors are fake
postgres URLs with passwords, which the commit scanner (rightly) flags. Run: `python3 -I muse-ab-harness.py <out-dir>`
(keys from the login keychain, never printed).

| Task | Glimmer 1.5 | Qwen4-35B-A3B | Qwen3.8-27B |
|---|---|---|---|
| Rust `redact_userinfo`, 11 hidden rustc tests | 11/11 (4 of 4 runs) | 3/11 (2 of 2 runs, same 8 fail) | 11/11, 141 s |
| zsh `! cmd; echo $?` trap | correct | correct | correct |
| 27 nakshatras + Vimshottari lords (JSON) | 27/27 | 27/27 | 27/27 |
| Tool call after a tool result (x3) | 3/3 | 3/3 | 3/3 |
| Telugu Rahu kalam | fluent, Tuesday slot wrong | most fluent, ignored length | garbled word |

Limits: n=1 per task except Rust and tools; cloud quantizations (Glimmer fp4 on DeepInfra) differ from local;
speeds are cloud speeds, not M3 Pro speeds. Extra Rust reruns were ad hoc and are summarized in the table only.
