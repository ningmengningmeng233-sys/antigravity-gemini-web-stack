"""Register plugins in the Lab's config.json, keeping everything else in the file untouched.

usage: register-plugins.py <plugin>[,<plugin>...]   (plugins are marked enabled)
Existing entries for other plugins are kept. A backup is written first.
"""
import json
import os
import shutil
import sys
from pathlib import Path

config = Path(os.environ["APPDATA"]) / "AGY Lab" / "gemini" / "config" / "config.json"
names = [name for name in sys.argv[1].split(",") if name]

data = json.loads(config.read_text(encoding="utf-8"))
plugins = data.setdefault("plugins", {})
for name in names:
    plugins[name] = {"enabled": True}

backup = config.with_name(config.name + ".bak-register-plugins")
shutil.copy2(config, backup)
tmp = config.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, config)

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
print("backup:", backup)
print("plugins now:", json.dumps(plugins, ensure_ascii=False))
