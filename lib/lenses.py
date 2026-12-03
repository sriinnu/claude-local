#!/usr/bin/env python3
"""Manage Behavioral Lenses (control vectors & LoRA adapters) for llama.cpp.

Provides four capabilities behind subcommands used by `lcp` in claude_config.zsh:
  - list:    show built-in contrastive profiles and baked/installed lens GGUFs
  - bake:    render contrastive pairs into the model's chat format and invoke
             llama-cvector-generator to produce <model-stem>--<profile>.cvec.gguf
  - resolve: map `--lens` specs (name, name:scale, or file path) to scaled
             --control-vector-scaled / --lora-scaled arguments and layer ranges
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
from typing import Any

_GGUF_SCALAR_FMTS: dict[int, tuple[str, int]] = {
    0: ("<B", 1),   # uint8
    1: ("<b", 1),   # int8
    2: ("<H", 2),   # uint16
    3: ("<h", 2),   # int16
    4: ("<I", 4),   # uint32
    5: ("<i", 4),   # int32
    6: ("<f", 4),   # float32
    7: ("<?", 1),   # bool
    10: ("<Q", 8),  # uint64
    11: ("<q", 8),  # int64
    12: ("<d", 8),  # float64
}


def _read_exact(f, n: int) -> bytes:
    buf = f.read(n)
    if len(buf) != n:
        raise ValueError(f"Unexpected EOF reading {n} bytes from GGUF")
    return buf


def _read_gguf_str(f) -> str:
    (slen,) = struct.unpack("<Q", _read_exact(f, 8))
    return _read_exact(f, slen).decode("utf-8", errors="replace")


def _skip_gguf_value(f, vtype: int) -> None:
    if vtype in _GGUF_SCALAR_FMTS:
        _, size = _GGUF_SCALAR_FMTS[vtype]
        f.seek(size, os.SEEK_CUR)
    elif vtype == 8:
        (slen,) = struct.unpack("<Q", _read_exact(f, 8))
        f.seek(slen, os.SEEK_CUR)
    elif vtype == 9:
        elem_type, count = struct.unpack("<IQ", _read_exact(f, 12))
        if elem_type in _GGUF_SCALAR_FMTS:
            _, size = _GGUF_SCALAR_FMTS[elem_type]
            f.seek(size * count, os.SEEK_CUR)
        else:
            for _ in range(count):
                _skip_gguf_value(f, elem_type)
    else:
        raise ValueError(f"Unsupported GGUF value type: {vtype}")


def _read_gguf_value(f, vtype: int) -> Any:
    if vtype in _GGUF_SCALAR_FMTS:
        fmt, size = _GGUF_SCALAR_FMTS[vtype]
        return struct.unpack(fmt, _read_exact(f, size))[0]
    if vtype == 8:
        return _read_gguf_str(f)
    if vtype == 9:
        _skip_gguf_value(f, vtype)
        return None
    raise ValueError(f"Unsupported GGUF value type: {vtype}")


def read_gguf_kv(path: str | pathlib.Path) -> dict[str, Any]:
    """Read scalar and string KV metadata from a GGUF v2/v3 file without loading tensors."""
    meta: dict[str, Any] = {}
    with open(path, "rb") as f:
        magic = _read_exact(f, 4)
        if magic != b"GGUF":
            raise ValueError(f"Not a GGUF file: {path}")
        (version,) = struct.unpack("<I", _read_exact(f, 4))
        if version not in (2, 3):
            raise ValueError(f"Unsupported GGUF version {version} in {path}")
        _n_tensors, n_kv = struct.unpack("<QQ", _read_exact(f, 16))
        for _ in range(n_kv):
            key = _read_gguf_str(f)
            (vtype,) = struct.unpack("<I", _read_exact(f, 4))
            if vtype == 9:
                _skip_gguf_value(f, vtype)
            else:
                meta[key] = _read_gguf_value(f, vtype)
    return meta


def detect_chat_format(meta: dict[str, Any]) -> str:
    """Detect prompt chat format ('gemma', 'chatml', 'llama3', 'inkling2', or 'plain') from GGUF KV."""
    arch = str(meta.get("general.architecture", "") or "").lower()
    tmpl = str(meta.get("tokenizer.chat_template", "") or "").lower()

    if arch.startswith("inkling") or "<|message_user|>" in tmpl:
        return "inkling2"
    if arch.startswith("gemma") or "<start_of_turn>" in tmpl:
        return "gemma"
    if "<|im_start|>" in tmpl or arch.startswith("qwen") or arch.startswith("deepseek"):
        return "chatml"
    if "<|start_header_id|>" in tmpl:
        return "llama3"
    return "plain"


def render_turn(system: str, user: str, prefix: str, chat_format: str) -> str:
    """Render one contrastive turn and escape newlines for cvector-generator."""
    if chat_format == "inkling2":
        raw = (
            f"<|message_system|><|content_text|>{system}<|end_message|>"
            f"<|message_system|><|content_text|>Thinking effort level: 0<|end_message|>"
            f"<|message_user|><|content_text|>{user}<|end_message|>"
            f"<|message_model|><|content_text|>{prefix}"
        )
    elif chat_format == "gemma":
        raw = f"<start_of_turn>user\n{system}\n\n{user}<end_of_turn>\n<start_of_turn>model\n{prefix}"
    elif chat_format == "chatml":
        raw = f"<|im_start|>system\n{system}<|im_end|>\n<|im_start|>user\n{user}<|im_end|>\n<|im_start|>assistant\n{prefix}"
    elif chat_format == "llama3":
        raw = (
            f"<|start_header_id|>system<|end_header_id|>\n\n{system}<|eot_id|>"
            f"<|start_header_id|>user<|end_header_id|>\n\n{user}<|eot_id|>"
            f"<|start_header_id|>assistant<|end_header_id|>\n\n{prefix}"
        )
    else:
        raw = f"System: {system}\nUser: {user}\nAssistant: {prefix}"
    return raw.replace("\r\n", "\n").replace("\n", "\\n")


def _load_profile(profile_arg: str, profiles_dir: pathlib.Path) -> dict[str, Any]:
    candidate = pathlib.Path(profile_arg)
    if not candidate.is_file():
        candidate = profiles_dir / (profile_arg if profile_arg.endswith(".json") else f"{profile_arg}.json")
    if not candidate.is_file():
        available = sorted(p.stem for p in profiles_dir.glob("*.json")) if profiles_dir.is_dir() else []
        avail_str = ", ".join(available) if available else "(none)"
        raise FileNotFoundError(f"Lens profile '{profile_arg}' not found. Available profiles: {avail_str}")
    with open(candidate, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not data.get("pairs"):
        raise ValueError(f"Profile {candidate} contains no contrastive pairs")
    data.setdefault("name", candidate.stem)
    data.setdefault("default_scale", 0.55)
    data.setdefault("layer_fraction", [0.30, 0.80])
    return data


def _try_load_profile_by_name(name: str, profiles_dir: pathlib.Path) -> dict[str, Any] | None:
    p = profiles_dir / f"{name}.json"
    if not p.is_file():
        for cand in profiles_dir.glob("*.json") if profiles_dir.is_dir() else []:
            if cand.stem.lower() == name.lower():
                p = cand
                break
        else:
            return None
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def _human_size(n_bytes: int) -> str:
    val = float(n_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024 or unit == "GB":
            return f"{val:.1f}{unit}" if unit != "B" else f"{int(val)}B"
        val /= 1024.0
    return f"{n_bytes}B"


def _layer_count_from_meta(meta: dict[str, Any]) -> int | None:
    if "controlvector.layer_count" in meta:
        return int(meta["controlvector.layer_count"])
    arch = str(meta.get("general.architecture", "") or "")
    if arch and f"{arch}.block_count" in meta:
        return int(meta[f"{arch}.block_count"])
    return None


def cmd_list(args: argparse.Namespace) -> int:
    profiles_dir = pathlib.Path(args.profiles_dir)
    lenses_dir = pathlib.Path(args.lenses_dir)

    print("Available lens profiles (bake with: lcp --bake-lens <profile> [model]):")
    print("")
    profiles = sorted(profiles_dir.glob("*.json")) if profiles_dir.is_dir() else []
    if not profiles:
        print("  (none)")
    else:
        for p in profiles:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                name = data.get("name", p.stem)
                scale = data.get("default_scale", 0.55)
                desc = data.get("description", "")
                n_pairs = len(data.get("pairs", []))
                print(f"  {name:<12s} scale={scale:<4} ({n_pairs} pairs)  {desc}")
            except Exception as exc:
                print(f"  {p.stem:<12s} (invalid JSON: {exc})")

    print("")
    print(f"Baked / installed lenses in {lenses_dir}:")
    print("")
    files = sorted(lenses_dir.glob("*.gguf")) if lenses_dir.is_dir() else []
    if not files:
        print("  (none yet — run 'lcp --bake-lens noslop <model>' to bake one)")
    else:
        for f in files:
            size = _human_size(f.stat().st_size)
            kind = "cvec" if f.name.endswith(".cvec.gguf") else ("lora" if f.name.endswith(".lora.gguf") else "gguf")
            extra = ""
            try:
                meta = read_gguf_kv(f)
                arch = str(meta.get("general.architecture", "") or "")
                gtype = str(meta.get("general.type", "") or "")
                if arch == "controlvector":
                    kind = "cvec"
                    lc = meta.get("controlvector.layer_count")
                    hint = meta.get("controlvector.model_hint", "")
                    extra = f" | layers={lc} ({hint})" if lc else ""
                elif gtype == "adapter":
                    kind = "lora"
            except Exception:
                pass
            print(f"  {f.name:<55s} {kind:<5s} {size:>8s}{extra}")
    return 0


def cmd_bake(args: argparse.Namespace) -> int:
    model_path = pathlib.Path(args.model)
    if not model_path.is_file():
        print(f"✗ Model not found: {model_path}", file=sys.stderr)
        return 1
    gen_path = pathlib.Path(args.generator)
    if not gen_path.is_file() or not os.access(gen_path, os.X_OK):
        print(f"✗ llama-cvector-generator not executable at {gen_path}", file=sys.stderr)
        return 1

    profiles_dir = pathlib.Path(args.profiles_dir)
    try:
        profile = _load_profile(args.profile, profiles_dir)
    except Exception as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1

    meta = read_gguf_kv(model_path)
    chat_format = detect_chat_format(meta)
    arch = meta.get("general.architecture", "unknown")
    n_layers = _layer_count_from_meta(meta)

    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_name = profile["name"]
    out_file = out_dir / f"{model_path.stem}--{profile_name}.cvec.gguf"

    print(f"Baking lens '{profile_name}' for {model_path.name}")
    print(f"  Arch:   {arch} | Chat format: {chat_format}" + (f" | Layers: {n_layers}" if n_layers else ""))
    print(f"  Method: {args.method} | Pairs: {len(profile['pairs'])}")
    print(f"  Output: {out_file}")
    print("")

    with tempfile.TemporaryDirectory(prefix="lcp-lens-") as tmpdir:
        tmp = pathlib.Path(tmpdir)
        pos_file = tmp / "positive.txt"
        neg_file = tmp / "negative.txt"
        pos_lines = []
        neg_lines = []
        for pair in profile["pairs"]:
            pos_lines.append(
                render_turn(pair["system_pos"], pair["user"], pair["prefix_pos"], chat_format)
            )
            neg_lines.append(
                render_turn(pair["system_neg"], pair["user"], pair["prefix_neg"], chat_format)
            )
        pos_file.write_text("\n".join(pos_lines) + "\n", encoding="utf-8")
        neg_file.write_text("\n".join(neg_lines) + "\n", encoding="utf-8")

        cmd = [
            str(gen_path),
            "-m", str(model_path),
            "-ngl", str(args.gpu_layers),
            "-t", str(args.threads),
            "--poll", "0",
            "--method", args.method,
            "--positive-file", str(pos_file),
            "--negative-file", str(neg_file),
            "-o", str(out_file),
        ]
        if args.method == "pca":
            cmd.extend(["--pca-iter", "1000", "--pca-batch", "100"])
        res = subprocess.run(cmd)
        if res.returncode != 0:
            print(f"✗ Baking failed with exit code {res.returncode}", file=sys.stderr)
            return res.returncode

    if not out_file.is_file():
        print(f"✗ Expected output not created: {out_file}", file=sys.stderr)
        return 1

    cvec_meta = read_gguf_kv(out_file)
    lc = cvec_meta.get("controlvector.layer_count", "?")
    size = _human_size(out_file.stat().st_size)
    print("")
    print(f"✔ Baked {out_file.name} ({size}, {lc} layers)")
    print(f"  Use it: lcp --lens {profile_name} {model_path.stem}")
    return 0


def _split_item_scale(item: str) -> tuple[str, float | None]:
    if ":" in item:
        left, right = item.rsplit(":", 1)
        try:
            scale = float(right)
            if left:
                return left, scale
        except ValueError:
            pass
    return item, None


def _detect_lens_kind(path: pathlib.Path) -> str:
    if path.name.endswith(".cvec.gguf"):
        return "cvec"
    if path.name.endswith(".lora.gguf"):
        return "lora"
    try:
        meta = read_gguf_kv(path)
        if meta.get("general.architecture") == "controlvector":
            return "cvec"
        if meta.get("general.type") == "adapter":
            return "lora"
    except Exception:
        pass
    return "lora"


def _resolve_lens_file(target: str, model_stem: str, lenses_dir: pathlib.Path) -> tuple[pathlib.Path, str] | None:
    direct = pathlib.Path(target)
    if direct.is_file():
        lens_name = direct.name
        if "--" in lens_name:
            lens_name = lens_name.split("--", 1)[1].split(".", 1)[0]
        return direct, lens_name

    for ext in (".cvec.gguf", ".lora.gguf"):
        exact = lenses_dir / f"{model_stem}--{target}{ext}"
        if exact.is_file():
            return exact, target

    if lenses_dir.is_dir():
        prefix = f"{model_stem}--".lower()
        target_low = target.lower()
        for ext in (".cvec.gguf", ".lora.gguf"):
            for cand in sorted(lenses_dir.glob(f"*{ext}")):
                low = cand.name.lower()
                if low == f"{prefix}{target_low}{ext}":
                    return cand, target
    return None


def cmd_resolve(args: argparse.Namespace) -> int:
    model_path = pathlib.Path(args.model)
    lenses_dir = pathlib.Path(args.lenses_dir)
    profiles_dir = pathlib.Path(args.profiles_dir)
    model_stem = model_path.stem

    explicit_layers: tuple[int, int] | None = None
    if args.layers:
        parts = args.layers.split(":", 1)
        if len(parts) != 2:
            print(f"✗ Invalid --lens-layers '{args.layers}' (expected START:END)", file=sys.stderr)
            return 1
        try:
            ls, le = int(parts[0]), int(parts[1])
        except ValueError:
            print(f"✗ Invalid --lens-layers '{args.layers}' (expected integers)", file=sys.stderr)
            return 1
        if ls < 1 or le < ls:
            print(f"✗ Invalid --lens-layers '{args.layers}' (must satisfy 1 <= START <= END)", file=sys.stderr)
            return 1
        explicit_layers = (ls, le)

    cvec_entries: list[str] = []
    lora_entries: list[str] = []
    summaries: list[str] = []
    first_cvec_path: pathlib.Path | None = None
    first_cvec_fraction: tuple[float, float] = (0.30, 0.80)

    raw_items: list[str] = []
    for spec in args.spec:
        for part in spec.split(","):
            part = part.strip()
            if part:
                raw_items.append(part)

    if not raw_items:
        print("✗ No lenses specified", file=sys.stderr)
        return 1

    for item in raw_items:
        target, scale = _split_item_scale(item)
        resolved = _resolve_lens_file(target, model_stem, lenses_dir)
        if resolved is None:
            prof = _try_load_profile_by_name(target, profiles_dir)
            if prof is not None:
                print(
                    f"✗ Lens '{target}' is not baked for {model_stem}. "
                    f"Bake it first: lcp --bake-lens {target} {model_stem}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"✗ Lens '{target}' not found as a file or baked lens in {lenses_dir}",
                    file=sys.stderr,
                )
            return 1

        lens_path, lens_name = resolved
        kind = _detect_lens_kind(lens_path)
        prof = _try_load_profile_by_name(lens_name, profiles_dir)

        if scale is None:
            if kind == "cvec":
                scale = float(prof.get("default_scale", 0.55)) if prof else 0.55
            else:
                scale = 1.0

        scale_str = f"{scale:g}"
        if kind == "cvec":
            cvec_entries.append(f"{lens_path}:{scale_str}")
            if first_cvec_path is None:
                first_cvec_path = lens_path
                if prof and isinstance(prof.get("layer_fraction"), list) and len(prof["layer_fraction"]) == 2:
                    first_cvec_fraction = (float(prof["layer_fraction"][0]), float(prof["layer_fraction"][1]))
            summaries.append(f"{lens_name} (cvec:{scale_str})")
        else:
            lora_entries.append(f"{lens_path}:{scale_str}")
            summaries.append(f"{lens_name} (lora:{scale_str})")

    layer_start: int | None = None
    layer_end: int | None = None
    if cvec_entries:
        if explicit_layers is not None:
            layer_start, layer_end = explicit_layers
        else:
            n_layers: int | None = None
            try:
                assert first_cvec_path is not None
                n_layers = _layer_count_from_meta(read_gguf_kv(first_cvec_path))
            except Exception:
                n_layers = None
            if n_layers is None and model_path.is_file():
                try:
                    n_layers = _layer_count_from_meta(read_gguf_kv(model_path))
                except Exception:
                    n_layers = None
            if n_layers is not None and n_layers > 0:
                lo, hi = first_cvec_fraction
                layer_start = max(1, round(lo * n_layers))
                layer_end = min(n_layers, max(layer_start, round(hi * n_layers)))

    if layer_start is not None and layer_end is not None:
        summaries = [
            f"{s[:-1]}, layers {layer_start}..{layer_end})" if "(cvec:" in s else s
            for s in summaries
        ]

    payload = {
        "cvec_csv": ",".join(cvec_entries),
        "lora_csv": ",".join(lora_entries),
        "layer_start": layer_start,
        "layer_end": layer_end,
        "summary": summaries,
    }

    if args.format == "lines":
        print(f"CVEC={payload['cvec_csv']}")
        print(f"LORA={payload['lora_csv']}")
        print(f"LAYER_START={'' if layer_start is None else layer_start}")
        print(f"LAYER_END={'' if layer_end is None else layer_end}")
        print(f"SUMMARY={', '.join(summaries)}")
    else:
        print(json.dumps(payload))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Behavioral Lenses helper for llama.cpp-setup")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List available profiles and baked/installed lenses")
    p_list.add_argument("--lenses-dir", required=True)
    p_list.add_argument("--profiles-dir", required=True)
    p_list.set_defaults(fn=cmd_list)

    p_bake = sub.add_parser("bake", help="Bake a contrastive control vector from a GGUF model")
    p_bake.add_argument("--model", required=True)
    p_bake.add_argument("--profile", required=True)
    p_bake.add_argument("--profiles-dir", required=True)
    p_bake.add_argument("--out-dir", required=True)
    p_bake.add_argument("--generator", required=True)
    p_bake.add_argument("--method", choices=("mean", "pca"), default="mean")
    p_bake.add_argument("--threads", type=int, default=6)
    p_bake.add_argument("--gpu-layers", type=int, default=99)
    p_bake.set_defaults(fn=cmd_bake)

    p_res = sub.add_parser("resolve", help="Resolve --lens specs into llama-server args")
    p_res.add_argument("--model", required=True)
    p_res.add_argument("--lenses-dir", required=True)
    p_res.add_argument("--profiles-dir", required=True)
    p_res.add_argument("--spec", action="append", required=True)
    p_res.add_argument("--layers", default="")
    p_res.add_argument("--format", choices=("json", "lines"), default="json")
    p_res.set_defaults(fn=cmd_resolve)

    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
