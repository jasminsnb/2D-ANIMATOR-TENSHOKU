"""每小時檢查：公司名單跟上次處理時比有沒有變。有變印 changed=true（給 GitHub Actions 的 step output）。"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main  # noqa: E402

state = json.loads((main.DATA / "state.json").read_text(encoding="utf-8")) if (main.DATA / "state.json").exists() else {}
changed = main.sheet_fp(main.load_sheet()) != state.get("_sheet_fp")
print(f"公司名單{'有' if changed else '沒有'}變動")
out = os.environ.get("GITHUB_OUTPUT")
if out:
    with open(out, "a", encoding="utf-8") as f:
        f.write(f"changed={'true' if changed else 'false'}\n")
