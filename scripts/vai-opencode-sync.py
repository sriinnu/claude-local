#!/usr/bin/env python3
"""Sync opencode's Vercel AI Gateway model list with the live gateway catalog.

opencode ships Vercel models from models.dev, which lags the gateway. This script:
  * adds gateway models opencode doesn't know yet (language, tool-use, not batch, not image/video gen)
  * reports ids opencode lists that the gateway no longer serves (models.dev lag). It does NOT
    hide them: provider.<id>.blacklist/whitelist are in opencode's schema but 2.3.2 ignores both
    (checked 2026-12-20: `opencode models` count and `opencode run -m` unchanged). Picking one 404s.
It owns provider.vercel.models in ~/.config/opencode/opencode.jsonc
and leaves every other key alone. No API key needed: /v1/models is public.
Usage: vai-opencode-sync.py [--dry-run]
"""
import json, os, shutil, subprocess, sys, time, urllib.request

CFG = os.path.expanduser("~/.config/opencode/opencode.jsonc")
GEN_TAGS = {"image-generation", "video-generation"}

def gateway():
    with urllib.request.urlopen("https://ai-gateway.vercel.sh/v1/models", timeout=30) as r:
        return json.load(r)["data"]

def opencode_ids():
    env = dict(os.environ, FICHE_BYPASS="1")
    subprocess.run(["opencode", "models", "--refresh"], env=env, capture_output=True, timeout=120)
    out = subprocess.run(["opencode", "models"], env=env, capture_output=True, text=True, timeout=120).stdout
    ids = {l.strip()[len("vercel/"):] for l in out.splitlines() if l.strip().startswith("vercel/")}
    if not ids:
        sys.exit("opencode listed no vercel/ models; is AI_GATEWAY_API_KEY exported? refusing to write")
    return ids

def per_m(v):
    return round(float(v) * 1e6, 6) if v not in (None, "") else None

def entry(m):
    tags = set(m.get("tags") or [])
    p = m.get("pricing") or {}
    mods = ["text"] + (["image"] if "vision" in tags else []) + (["pdf"] if "file-input" in tags else []) \
        + (["video"] if "video-input" in tags else [])
    e = {"name": m.get("name") or m["id"], "tool_call": True, "reasoning": "reasoning" in tags,
         "attachment": len(mods) > 1, "modalities": {"input": mods, "output": ["text"]},
         "limit": {"context": m.get("context_window") or 128000, "output": m.get("max_tokens") or 8192}}
    if p.get("input") is not None and p.get("output") is not None:
        e["cost"] = {"input": per_m(p["input"]), "output": per_m(p["output"])}
        if p.get("input_cache_read"): e["cost"]["cache_read"] = per_m(p["input_cache_read"])
        if p.get("input_cache_write"): e["cost"]["cache_write"] = per_m(p["input_cache_write"])
    return e

def main():
    dry = "--dry-run" in sys.argv
    gw = gateway()
    gw_ids = {m["id"] for m in gw}
    with open(CFG) as f:
        cfg = json.load(f)  # fails loudly if comments were added; this file is kept plain JSON
    prov = cfg.setdefault("provider", {}).setdefault("vercel", {})
    ours = set((prov.get("models") or {}).keys())
    listed = opencode_ids()
    builtin = listed - ours
    add = {m["id"]: entry(m) for m in gw
           if m.get("type") == "language" and "tool-use" in (m.get("tags") or [])
           and not m["id"].endswith("-batch") and not (set(m.get("tags") or []) & GEN_TAGS)
           and m["id"] not in builtin}
    stale = sorted(builtin - gw_ids)
    print(f"gateway: {len(gw_ids)} ids | opencode built-in vercel: {len(builtin)}")
    print(f"add ({len(add)}): " + ", ".join(sorted(add)))
    print(f"stale, not served by the gateway ({len(stale)}): " + ", ".join(stale))
    if dry: return
    prov["models"] = dict(sorted(add.items()))
    prov.pop("blacklist", None)  # written by the first version; ignored by opencode 2.3.2
    if not prov["models"]: prov.pop("models")
    shutil.copy2(CFG, CFG + ".bak-vai-sync")
    tmp = CFG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2); f.write("\n")
    os.replace(tmp, CFG)
    print(f"wrote {CFG} (backup: {CFG}.bak-vai-sync)")

if __name__ == "__main__":
    main()
