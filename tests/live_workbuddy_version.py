"""仅供手动检查已安装的 WorkBuddy，不在离线入口执行。"""
import sys
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cxlab.local_repair as local_repair_mod

if __name__ == "__main__":
    node17, cli17 = local_repair_mod._workbuddy_cli()
    if node17 and cli17:
        assert cli17.name == "codebuddy-lite-wb.mjs", cli17
        ver17 = subprocess.run([str(node17), str(cli17), "--version"],
                               capture_output=True, text=True, timeout=20)
        assert "2." in (ver17.stdout + ver17.stderr), ver17.stderr[-200:]
    else:
        raise SystemExit("未安装 WorkBuddy CLI")
