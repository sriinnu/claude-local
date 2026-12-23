#!/usr/bin/env python3
"""Unit and shell-integration tests for Behavioral Lenses (lib/lenses.py + lcp)."""
import json
import pathlib
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "claude_config.zsh"
LIB_DIR = REPO_ROOT / "lib"
PROFILES_DIR = REPO_ROOT / "lenses" / "profiles"

sys.path.insert(0, str(LIB_DIR))
import lenses  # noqa: E402


def _pack_gguf_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<Q", len(b)) + b


def _write_minimal_gguf(path: pathlib.Path, kvs: dict[str, tuple[int, object]]) -> pathlib.Path:
    """Write a minimal valid GGUF v3 header with typed KV entries (0 tensors)."""
    chunks = [b"GGUF", struct.pack("<IQQ", 3, 0, len(kvs))]
    for key, (vtype, val) in kvs.items():
        chunks.append(_pack_gguf_str(key))
        chunks.append(struct.pack("<I", vtype))
        if vtype == 8:
            chunks.append(_pack_gguf_str(str(val)))
        elif vtype == 4:
            chunks.append(struct.pack("<I", int(val)))
        elif vtype == 5:
            chunks.append(struct.pack("<i", int(val)))
        elif vtype == 9:
            elem_type, items = val
            chunks.append(struct.pack("<IQ", elem_type, len(items)))
            for it in items:
                if elem_type == 8:
                    chunks.append(_pack_gguf_str(str(it)))
                elif elem_type == 4:
                    chunks.append(struct.pack("<I", int(it)))
        else:
            raise ValueError(f"Unsupported test vtype: {vtype}")
    path.write_bytes(b"".join(chunks))
    return path


def _make_exec(path: pathlib.Path, content: str) -> pathlib.Path:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestLensesUnit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.models_dir = self.tmp / "models"
        self.models_dir.mkdir()
        self.lenses_dir = self.models_dir / "lenses"
        self.lenses_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_read_gguf_kv_parses_scalars_strings_and_skips_arrays(self):
        gguf = _write_minimal_gguf(
            self.models_dir / "sample.gguf",
            {
                "general.architecture": (8, "gemma4"),
                "gemma4.block_count": (4, 30),
                "controlvector.layer_count": (5, 30),
                "tokenizer.ggml.tokens": (9, (8, ["<pad>", "hello", "world"])),
                "tokenizer.chat_template": (8, "<start_of_turn>user\n"),
            },
        )
        meta = lenses.read_gguf_kv(gguf)
        self.assertEqual(meta["general.architecture"], "gemma4")
        self.assertEqual(meta["gemma4.block_count"], 30)
        self.assertEqual(meta["controlvector.layer_count"], 30)
        self.assertEqual(meta["tokenizer.chat_template"], "<start_of_turn>user\n")

    def test_detect_chat_format_and_render_all_builtin_profiles(self):
        self.assertEqual(lenses.detect_chat_format({"general.architecture": "inkling2_loop"}), "inkling2")
        self.assertEqual(lenses.detect_chat_format({"general.architecture": "gemma4"}), "gemma")
        self.assertEqual(lenses.detect_chat_format({"general.architecture": "qwen35"}), "chatml")
        self.assertEqual(
            lenses.detect_chat_format({"tokenizer.chat_template": "<|start_header_id|>user"}),
            "llama3",
        )
        self.assertEqual(lenses.detect_chat_format({"general.architecture": "unknown"}), "plain")

        for name in ("noslop", "nosyco", "direct", "jyotisha", "assistant"):
            prof = lenses._load_profile(name, PROFILES_DIR)
            self.assertGreaterEqual(len(prof["pairs"]), 16)
            for fmt in ("inkling2", "gemma", "chatml", "llama3", "plain"):
                pos = [
                    lenses.render_turn(p["system_pos"], p["user"], p["prefix_pos"], fmt)
                    for p in prof["pairs"]
                ]
                neg = [
                    lenses.render_turn(p["system_neg"], p["user"], p["prefix_neg"], fmt)
                    for p in prof["pairs"]
                ]
                self.assertEqual(len(pos), len(neg))
                self.assertTrue(all("\n" not in line for line in pos + neg))

    def test_resolve_cvec_auto_layers_lora_and_missing_error(self):
        model = _write_minimal_gguf(
            self.models_dir / "gemma-4-26B.gguf",
            {"general.architecture": (8, "gemma4"), "gemma4.block_count": (4, 30)},
        )
        cvec = _write_minimal_gguf(
            self.lenses_dir / "gemma-4-26B--noslop.cvec.gguf",
            {"general.architecture": (8, "controlvector"), "controlvector.layer_count": (5, 30)},
        )
        lora = _write_minimal_gguf(
            self.lenses_dir / "gemma-4-26B--heretic.lora.gguf",
            {"general.type": (8, "adapter")},
        )

        # Auto layer range (30%..80% of 30 = 9..24), stacked cvec + lora
        ns = lenses.build_parser().parse_args([
            "resolve",
            "--model", str(model),
            "--lenses-dir", str(self.lenses_dir),
            "--profiles-dir", str(PROFILES_DIR),
            "--spec", "noslop:0.5,heretic:0.8",
            "--format", "json",
        ])
        import io
        from contextlib import redirect_stdout, redirect_stderr

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = lenses.cmd_resolve(ns)
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue())
        self.assertEqual(res["cvec_csv"], f"{cvec}:0.5")
        self.assertEqual(res["lora_csv"], f"{lora}:0.8")
        self.assertEqual(res["layer_start"], 9)
        self.assertEqual(res["layer_end"], 24)

        # Explicit --layers override
        ns_ov = lenses.build_parser().parse_args([
            "resolve",
            "--model", str(model),
            "--lenses-dir", str(self.lenses_dir),
            "--profiles-dir", str(PROFILES_DIR),
            "--spec", "noslop",
            "--layers", "10:22",
            "--format", "json",
        ])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = lenses.cmd_resolve(ns_ov)
        self.assertEqual(rc, 0)
        res_ov = json.loads(buf.getvalue())
        self.assertEqual(res_ov["cvec_csv"], f"{cvec}:0.55")
        self.assertEqual((res_ov["layer_start"], res_ov["layer_end"]), (10, 22))

        # Missing baked profile -> exits 1 with actionable message
        ns_miss = lenses.build_parser().parse_args([
            "resolve",
            "--model", str(model),
            "--lenses-dir", str(self.lenses_dir),
            "--profiles-dir", str(PROFILES_DIR),
            "--spec", "nosyco",
        ])
        err = io.StringIO()
        with redirect_stderr(err):
            rc = lenses.cmd_resolve(ns_miss)
        self.assertEqual(rc, 1)
        self.assertIn("--bake-lens nosyco", err.getvalue())


class TestLensesShellIntegration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.models_dir = self.tmp / "models"
        self.models_dir.mkdir()
        self.lenses_dir = self.models_dir / "lenses"
        self.lenses_dir.mkdir()
        self.cache_dir = self.tmp / "cache"
        self.cache_dir.mkdir()
        self.records_dir = self.tmp / "records"
        self.records_dir.mkdir()

        _make_exec(self.bin_dir / "security", "#!/bin/sh\nexit 1\n")
        _make_exec(
            self.bin_dir / "claude",
            f"""#!/usr/bin/env python3
import json, sys
with open({str(self.records_dir / "claude.json")!r}, "w") as f:
    json.dump({{"argv": sys.argv[1:]}}, f)
""",
        )
        _make_exec(
            self.bin_dir / "curl",
            '#!/usr/bin/env python3\nimport sys\nsys.stdout.write(\'{"status":"ok"}\')\nsys.exit(0)\n',
        )
        _make_exec(
            self.bin_dir / "llama-server",
            f"""#!/usr/bin/env python3
import json, signal, sys, time
with open({str(self.records_dir / "srv.json")!r}, "w") as f:
    json.dump({{"argv": sys.argv[1:]}}, f)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(0.2)
""",
        )
        _make_exec(
            self.bin_dir / "llama-cvector-generator",
            f"""#!/usr/bin/env python3
import json, pathlib, struct, sys
argv = sys.argv[1:]
with open({str(self.records_dir / "gen.json")!r}, "w") as f:
    json.dump({{"argv": argv}}, f)
out = pathlib.Path(argv[argv.index("-o") + 1])
pos = pathlib.Path(argv[argv.index("--positive-file") + 1]).read_text().splitlines()
neg = pathlib.Path(argv[argv.index("--negative-file") + 1]).read_text().splitlines()
assert len(pos) == len(neg) and len(pos) >= 16
# Write a minimal valid controlvector GGUF so post-bake metadata check succeeds.
key = b"controlvector.layer_count"
arch_k = b"general.architecture"
arch_v = b"controlvector"
data = (
    b"GGUF"
    + struct.pack("<IQQ", 3, 0, 2)
    + struct.pack("<Q", len(arch_k)) + arch_k + struct.pack("<IQ", 8, len(arch_v)) + arch_v
    + struct.pack("<Q", len(key)) + key + struct.pack("<Ii", 5, 30)
)
out.write_bytes(data)
""",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run_zsh(self, script: str):
        env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
            "HOME": str(self.tmp),
            "USER": "testuser",
            "XDG_CACHE_HOME": str(self.cache_dir),
            "LCP_MODELS_DIR": str(self.models_dir),
            "LCP_LENSES_DIR": str(self.lenses_dir),
            "LCP_LANE_SYNC": "off",
        }
        full = f"""
source {str(CONFIG_PATH)!r}
_LCP_SERVER={str(self.bin_dir / "llama-server")!r}
_LCP_CVEC_GEN={str(self.bin_dir / "llama-cvector-generator")!r}
{script}
"""
        return subprocess.run(
            ["zsh", "-c", full],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_lcp_bake_lenses_and_launch_cvec_plus_lora(self):
        _write_minimal_gguf(
            self.models_dir / "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf",
            {"general.architecture": (8, "gemma4"), "gemma4.block_count": (4, 30)},
        )

        # 1. Bake noslop via lcp --bake-lens
        res_bake = self._run_zsh("lcp --bake-lens noslop gemma")
        self.assertEqual(res_bake.returncode, 0, res_bake.stdout + res_bake.stderr)
        gen = json.loads((self.records_dir / "gen.json").read_text())["argv"]
        self.assertEqual(gen[gen.index("--method") + 1], "mean")
        self.assertEqual(gen[gen.index("--poll") + 1], "0")
        self.assertEqual(gen[gen.index("-t") + 1], "4")
        baked = self.lenses_dir / "gemma-4-26B-A4B-it-UD-Q4_K_M--noslop.cvec.gguf"
        self.assertTrue(baked.is_file())

        # 2. lcp --lenses lists profiles and the baked cvec
        res_list = self._run_zsh("lcp --lenses")
        self.assertEqual(res_list.returncode, 0, res_list.stderr)
        self.assertIn("noslop", res_list.stdout)
        self.assertIn(baked.name, res_list.stdout)

        # 3. Launch with --lens noslop:0.5
        res_cvec = self._run_zsh("lcp --lens noslop:0.5 gemma")
        self.assertEqual(res_cvec.returncode, 0, res_cvec.stdout + res_cvec.stderr)
        srv_argv = json.loads((self.records_dir / "srv.json").read_text())["argv"]
        self.assertIn("--control-vector-scaled", srv_argv)
        self.assertEqual(srv_argv[srv_argv.index("--control-vector-scaled") + 1], f"{baked}:0.5")
        self.assertIn("--control-vector-layer-range", srv_argv)
        idx = srv_argv.index("--control-vector-layer-range")
        self.assertEqual(srv_argv[idx + 1 : idx + 3], ["9", "24"])

        # 4. Launch with direct .lora.gguf path
        lora_path = self.tmp / "custom.lora.gguf"
        _write_minimal_gguf(lora_path, {"general.type": (8, "adapter")})
        res_lora = self._run_zsh(f"lcp --lens {str(lora_path)!r}:0.8 gemma")
        self.assertEqual(res_lora.returncode, 0, res_lora.stdout + res_lora.stderr)
        srv_lora = json.loads((self.records_dir / "srv.json").read_text())["argv"]
        self.assertIn("--lora-scaled", srv_lora)
        self.assertEqual(srv_lora[srv_lora.index("--lora-scaled") + 1], f"{lora_path}:0.8")

    def test_mode_shortcuts_lcp_code_jyotish_pa(self):
        gemma = _write_minimal_gguf(
            self.models_dir / "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf",
            {"general.architecture": (8, "gemma4"), "gemma4.block_count": (4, 30)},
        )
        qwen = _write_minimal_gguf(  # lcp-code fallback (Muse Glimmer 1.5 since 2026-12-20)
            self.models_dir / "Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf",
            {"general.architecture": (8, "muse-glimmer"), "muse-glimmer.block_count": (4, 64)},
        )
        for prof in ("noslop", "nosyco", "direct", "jyotisha", "assistant"):
            _write_minimal_gguf(
                self.lenses_dir / f"{gemma.stem}--{prof}.cvec.gguf",
                {"general.architecture": (8, "controlvector"), "controlvector.layer_count": (5, 29)},
            )
        for prof in ("noslop", "nosyco"):
            _write_minimal_gguf(
                self.lenses_dir / f"{qwen.stem}--{prof}.cvec.gguf",
                {"general.architecture": (8, "controlvector"), "controlvector.layer_count": (5, 63)},
            )

        cases = [
            (
                'lcp-code --ctx 16384 -p "refactor"',
                qwen.name,
                f"{self.lenses_dir / f'{qwen.stem}--noslop.cvec.gguf'}:0.45,{self.lenses_dir / f'{qwen.stem}--nosyco.cvec.gguf'}:0.4",
                ["19", "50"],
                "16384",
                ["-p", "refactor"],
            ),
            (
                'lcp-jyotish -p "lagna"',
                gemma.name,
                f"{self.lenses_dir / f'{gemma.stem}--direct.cvec.gguf'}:0.45,{self.lenses_dir / f'{gemma.stem}--jyotisha.cvec.gguf'}:0.55",
                ["9", "23"],
                "65536",
                ["--strict-mcp-config", "-p", "lagna"],
            ),
            (
                'lcp-pa -p "plan"',
                gemma.name,
                f"{self.lenses_dir / f'{gemma.stem}--noslop.cvec.gguf'}:0.35,{self.lenses_dir / f'{gemma.stem}--nosyco.cvec.gguf'}:0.35,{self.lenses_dir / f'{gemma.stem}--assistant.cvec.gguf'}:0.45",
                ["9", "23"],
                "65536",
                ["--strict-mcp-config", "-p", "plan"],
            ),
        ]

        for cmd, exp_model, exp_cvec, exp_layers, exp_ctx, exp_claude_argv in cases:
            with self.subTest(cmd=cmd):
                res = self._run_zsh(cmd)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                srv = json.loads((self.records_dir / "srv.json").read_text())["argv"]
                self.assertEqual(pathlib.Path(srv[srv.index("--model") + 1]).name, exp_model)
                self.assertEqual(srv[srv.index("--ctx-size") + 1], exp_ctx)
                self.assertEqual(srv[srv.index("--control-vector-scaled") + 1], exp_cvec)
                idx = srv.index("--control-vector-layer-range")
                self.assertEqual(srv[idx + 1 : idx + 3], exp_layers)
                cld = json.loads((self.records_dir / "claude.json").read_text())["argv"]
                self.assertEqual(cld, exp_claude_argv)

        # When Inkling 2 Mini is present: lcp-code prefers Inkling (without lenses if unbaked, with lenses if baked)
        inkling = _write_minimal_gguf(
            self.models_dir / "Inkling-2-Mini-UD-Q4_K_XL.gguf",
            {"general.architecture": (8, "inkling2"), "inkling2.block_count": (4, 24)},
        )
        res_unbaked = self._run_zsh('lcp-code -p "code"')
        self.assertEqual(res_unbaked.returncode, 0, res_unbaked.stdout + res_unbaked.stderr)
        srv_u = json.loads((self.records_dir / "srv.json").read_text())["argv"]
        self.assertEqual(pathlib.Path(srv_u[srv_u.index("--model") + 1]).name, inkling.name)
        self.assertNotIn("--control-vector-scaled", srv_u)

        for prof in ("noslop", "nosyco"):
            _write_minimal_gguf(
                self.lenses_dir / f"{inkling.stem}--{prof}.cvec.gguf",
                {"general.architecture": (8, "controlvector"), "controlvector.layer_count": (5, 23)},
            )
        res_baked = self._run_zsh('lcp-code -p "code"')
        self.assertEqual(res_baked.returncode, 0, res_baked.stdout + res_baked.stderr)
        srv_b = json.loads((self.records_dir / "srv.json").read_text())["argv"]
        self.assertEqual(pathlib.Path(srv_b[srv_b.index("--model") + 1]).name, inkling.name)
        self.assertIn("--control-vector-scaled", srv_b)


if __name__ == "__main__":
    unittest.main()
