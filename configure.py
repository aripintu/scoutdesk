#!/usr/bin/env python3
"""One-time OpenMinion configuration for ScoutDesk.

Runs the official guided setup for a provider, then patches the connection
in agents.json to use the *native* tool-calling strategy.

Why the patch: the stock Ollama provider preset in openminion 0.1.24
hardcodes tool_call_strategy="fallback", where the model writes tool calls
as loose text that the runtime re-parses. With a small local model that
produced malformed calls (missing arguments, a `reasoning` key instead of
`reason`) and prose instead of the typed output schema. Qwen2.5 supports
Ollama's native tool calling, and switching the strategy fixed both
problems (see BUILDING_BLOCKS_TESTED.md, finding F4).

Usage:
    python configure.py                 # local Ollama + qwen2.5:3b (default)
    python configure.py --model qwen2.5:1.5b
    OPENROUTER_API_KEY=... python configure.py --provider openrouter \
        --model nvidia/nemotron-3-ultra-550b-a55b:free
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("OPENMINION_HOME", str(Path.cwd()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", default="ollama")
    parser.add_argument("--model", default="qwen2.5:3b")
    args = parser.parse_args()

    venv_bin = Path(sys.executable).parent
    cli = venv_bin / "openminion"
    cmd = [
        str(cli),
        "setup",
        "--provider",
        args.provider,
        "--model",
        args.model,
        "--no-chat",
    ]
    print("+", " ".join(cmd))
    subprocess.run(cmd, check=True)

    config_path = Path(os.environ["OPENMINION_HOME"]) / ".openminion" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    patched = False
    for agent in config.get("agents", {}).values():
        for connection in agent.get("model_connections", {}).values():
            overrides = connection.setdefault("provider_config_overrides", {})
            if overrides.get("tool_call_strategy") != "native":
                overrides["tool_call_strategy"] = "native"
                patched = True
            # `openminion setup` accumulates models across runs and the
            # effective default follows list order, not the last --model
            # flag (observed: agents.json kept ["qwen2.5:3b",
            # "qwen2.5:1.5b"] after configuring 1.5b, and agent runs
            # silently used the first entry). Pin the list to the model
            # this project intends to use.
            if connection.get("provider") == args.provider and \
                    connection.get("models") != [args.model]:
                connection["models"] = [args.model]
                patched = True
    if patched:
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        print(f"patched {config_path}: tool_call_strategy=native, "
              f"models=[{args.model}]")
    else:
        print("config already patched; nothing to do")
    return 0


if __name__ == "__main__":
    sys.exit(main())
