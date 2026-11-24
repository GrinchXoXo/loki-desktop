"""Create %LOCALAPPDATA%\\Loki\\client.json from the Android google-services.json.

The Firebase client key is public app config (it ships inside the APK), but we
still never print it or commit it. Usage:
    python tools\\import-client-config.py [path\\to\\google-services.json] [--api https://...]
"""
import json
import os
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
default = here.parent.parent / "wt-wacall3" / "android-client" / "app" / "google-services.json"
args = [a for a in sys.argv[1:] if not a.startswith("--")]
src = Path(args[0]) if args else default
api = "https://lokiapi.duckdns.org/"
if "--api" in sys.argv:
    api = sys.argv[sys.argv.index("--api") + 1]
if not src.is_file():
    sys.exit(f"Not found: {src}\nPass the path to google-services.json.")
d = json.loads(src.read_text(encoding="utf-8"))
key = d["client"][0]["api_key"][0]["current_key"]
out_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Loki"
out_dir.mkdir(parents=True, exist_ok=True)
out = out_dir / "client.json"
out.write_text(json.dumps({"firebase_api_key": key,
                           "firebase_project_id": d["project_info"]["project_id"],
                           "api_base_url": api}, indent=2), encoding="utf-8")
print(f"Wrote {out} (Firebase project {d['project_info']['project_id']}, API {api}). Key not shown.")
