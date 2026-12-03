#!/usr/bin/env python3
"""Regression tests for claude_config.zsh and lib/or_free_update.py."""
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "claude_config.zsh"
LIB_DIR = REPO_ROOT / "lib"

sys.path.insert(0, str(LIB_DIR))
import or_free_update  # noqa: E402


def _make_exec(path: pathlib.Path, content: str) -> pathlib.Path:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestClaudeConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.models_dir = self.tmp / "models"
        self.models_dir.mkdir()
        self.cache_dir = self.tmp / "cache"
        self.cache_dir.mkdir()
        self.records_dir = self.tmp / "records"
        self.records_dir.mkdir()

        # Stub security so source-time keychain loading never touches the real login keychain.
        _make_exec(self.bin_dir / "security", "#!/bin/sh\nexit 1\n")

        # Stub claude to record argv and relevant env vars to JSON.
        _make_exec(
            self.bin_dir / "claude",
            f"""#!/usr/bin/env python3
import json, os, sys
out = {str(self.records_dir / "claude_call.json")!r}
with open(out, "w") as f:
    json.dump({{
        "argv": sys.argv[1:],
        "ANTHROPIC_BASE_URL": os.environ.get("ANTHROPIC_BASE_URL"),
        "ANTHROPIC_MODEL": os.environ.get("ANTHROPIC_MODEL"),
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": os.environ.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS"),
        "CLAUDE_CODE_EXTRA_BODY": os.environ.get("CLAUDE_CODE_EXTRA_BODY"),
    }}, f)
""",
        )

        # Stub curl to succeed on health checks (unless CURL_HEALTH_FAIL=1) and SiliconFlow /v1/models probes.
        _make_exec(
            self.bin_dir / "curl",
            """#!/usr/bin/env python3
import os, sys
args = " ".join(sys.argv[1:])
if "/v1/models" in args and "-w" in sys.argv:
    sys.stdout.write('{"data":[]}\\n200')
elif "/health" in args:
    if os.environ.get("CURL_HEALTH_FAIL") == "1":
        sys.exit(7)
    sys.stdout.write('{"status":"ok"}')
sys.exit(0)
""",
        )

        # Stub llama-server to record argv and stay alive until killed.
        _make_exec(
            self.bin_dir / "llama-server",
            f"""#!/usr/bin/env python3
import json, signal, sys, time
out = {str(self.records_dir / "llama_server_call.json")!r}
with open(out, "w") as f:
    json.dump({{"argv": sys.argv[1:]}}, f)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(0.2)
""",
        )

        # Stub litellm to stay alive until killed.
        _make_exec(
            self.bin_dir / "litellm",
            """#!/usr/bin/env python3
import signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(0.2)
""",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run_zsh(self, script: str, extra_env: dict | None = None, timeout: int = 15):
        env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
            "HOME": str(self.tmp),
            "USER": "testuser",
            "XDG_CACHE_HOME": str(self.cache_dir),
            "LCP_MODELS_DIR": str(self.models_dir),
            "LCP_LANE_SYNC": "off",
        }
        if extra_env:
            env.update(extra_env)
        full_script = f"""
source {str(CONFIG_PATH)!r}
_LCP_SERVER={str(self.bin_dir / "llama-server")!r}
{script}
"""
        return subprocess.run(
            ["zsh", "-c", full_script],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def test_zsh_syntax(self):
        res = subprocess.run(["zsh", "-n", str(CONFIG_PATH)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_lcp_list_empty_dir(self):
        res = self._run_zsh("lcp --list")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Total: 0 models", res.stdout)

    def test_lcp_list_excludes_mmproj_and_tags_paired(self):
        (self.models_dir / "gemma-4-26B-A4B-it-mmproj-F16.gguf").write_text("x")
        (self.models_dir / "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf").write_text("x")
        (self.models_dir / "Qwen3.8-27B-mmproj-F16.gguf").write_text("x")
        (self.models_dir / "Qwen3.8-27B-UD-Q4_K_M.gguf").write_text("x")

        res = self._run_zsh("lcp --list")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Total: 2 models", res.stdout)
        self.assertNotIn("mmproj-F16.gguf", res.stdout)
        self.assertIn("gemma-4-26B-A4B-it-UD-Q4_K_M.gguf", res.stdout)
        self.assertIn("Qwen3.8-27B-UD-Q4_K_M.gguf", res.stdout)
        self.assertEqual(res.stdout.count("[+mmproj]"), 2)

    def test_lcp_selects_real_model_pairs_mmproj_and_uses_load_mode(self):
        (self.models_dir / "gemma-4-26B-A4B-it-mmproj-F16.gguf").write_text("x")
        (self.models_dir / "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf").write_text("x")
        (self.models_dir / "Qwen3.8-27B-mmproj-F16.gguf").write_text("x")
        (self.models_dir / "Qwen3.8-27B-UD-Q4_K_M.gguf").write_text("x")

        for hint, expected_model, expected_mmproj in [
            ("gemma", "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf", "gemma-4-26B-A4B-it-mmproj-F16.gguf"),
            ("qwen", "Qwen3.8-27B-UD-Q4_K_M.gguf", "Qwen3.8-27B-mmproj-F16.gguf"),
        ]:
            with self.subTest(hint=hint):
                res = self._run_zsh(f"lcp {hint}")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

                srv = json.loads((self.records_dir / "llama_server_call.json").read_text())["argv"]
                self.assertIn("--load-mode", srv)
                self.assertEqual(srv[srv.index("--load-mode") + 1], "auto")
                self.assertNotIn("--mlock", srv)
                self.assertIn("--host", srv)
                self.assertEqual(srv[srv.index("--host") + 1], "127.0.0.1")
                self.assertIn("--parallel", srv)
                self.assertEqual(srv[srv.index("--parallel") + 1], "1")
                self.assertIn("--cache-reuse", srv)
                self.assertEqual(srv[srv.index("--cache-reuse") + 1], "256")
                self.assertIn("--poll", srv)
                self.assertEqual(srv[srv.index("--poll") + 1], "0")
                self.assertEqual(pathlib.Path(srv[srv.index("--model") + 1]).name, expected_model)
                self.assertIn("--mmproj", srv)
                self.assertEqual(pathlib.Path(srv[srv.index("--mmproj") + 1]).name, expected_mmproj)

                cld = json.loads((self.records_dir / "claude_call.json").read_text())
                self.assertEqual(cld["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "65536")

    def test_lcp_fails_fast_when_server_exits(self):
        (self.models_dir / "only-model.gguf").write_text("x")
        failing_srv = _make_exec(
            self.bin_dir / "llama-server-fail",
            "#!/bin/sh\necho 'error: invalid argument: simulated' >&2\nexit 1\n",
        )
        t0 = time.monotonic()
        res = self._run_zsh(
            f"_LCP_SERVER={str(failing_srv)!r}\nlcp only-model",
            extra_env={"CURL_HEALTH_FAIL": "1"},
        )
        elapsed = time.monotonic() - t0
        self.assertNotEqual(res.returncode, 0)
        self.assertLess(elapsed, 5.0)
        self.assertIn("EXITED", res.stderr)
        self.assertIn("simulated", res.stderr)

    def test_lcp_and_geminifree_do_not_leak_traps(self):
        (self.models_dir / "only-model.gguf").write_text("x")
        res_lcp = self._run_zsh("lcp only-model\necho TRAPS:$(trap -p INT TERM)")
        self.assertEqual(res_lcp.returncode, 0, res_lcp.stderr)
        self.assertEqual(res_lcp.stdout.strip().splitlines()[-1], "TRAPS:")

        res_gf = self._run_zsh(
            "geminifree\necho TRAPS:$(trap -p INT TERM)",
            extra_env={"GEMINI_API_KEY": "placeholder"},
        )
        self.assertEqual(res_gf.returncode, 0, res_gf.stderr)
        self.assertEqual(res_gf.stdout.strip().splitlines()[-1], "TRAPS:")

    def test_lcp_passes_claude_flags_without_stealing_value_arg(self):
        (self.models_dir / "only-model.gguf").write_text("x")
        res = self._run_zsh('lcp -p "hi"')
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        cld = json.loads((self.records_dir / "claude_call.json").read_text())
        self.assertEqual(cld["argv"], ["-p", "hi"])

        res_lite = self._run_zsh('lcp --lite -p "hi"')
        self.assertEqual(res_lite.returncode, 0, res_lite.stdout + res_lite.stderr)
        cld_lite = json.loads((self.records_dir / "claude_call.json").read_text())
        self.assertEqual(cld_lite["argv"], ["--strict-mcp-config", "-p", "hi"])

    def test_siliconflow_think_before_slug(self):
        res = self._run_zsh(
            "siliconflow --think deepseek-ai/DeepSeek-V4-Flash",
            extra_env={"SILICONFLOW_API_KEY": "placeholder"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        cld = json.loads((self.records_dir / "claude_call.json").read_text())
        self.assertEqual(cld["ANTHROPIC_MODEL"], "deepseek-ai/DeepSeek-V4-Flash")
        self.assertIn("enabled", cld["CLAUDE_CODE_EXTRA_BODY"] or "")

    def test_or_free_update_filters_non_text_modalities(self):
        payload = {
            "data": [
                {
                    "id": "google/lyria-3-clip-preview",
                    "name": "Google: Lyria 3 Clip Preview",
                    "context_length": 1_000_000,
                    "pricing": {"prompt": "0", "completion": "0"},
                    "architecture": {"output_modalities": ["audio"]},
                },
                {
                    "id": "google/gemma-4-31b-it:free",
                    "name": "Google: Gemma 4 31B (free)",
                    "context_length": 262_000,
                    "pricing": {"prompt": "0", "completion": "0"},
                    "architecture": {"output_modalities": ["text"]},
                },
                {
                    "id": "openrouter/free",
                    "name": "Free Models Router",
                    "context_length": 200_000,
                    "pricing": {"prompt": "0", "completion": "0"},
                },
            ]
        }
        ids = [mid for mid, _, _ in or_free_update._extract_free(payload)]
        self.assertNotIn("google/lyria-3-clip-preview", ids)
        self.assertIn("google/gemma-4-31b-it:free", ids)
        self.assertIn("openrouter/free", ids)


if __name__ == "__main__":
    unittest.main()
