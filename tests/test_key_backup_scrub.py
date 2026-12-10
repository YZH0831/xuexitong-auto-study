# -*- coding: utf-8 -*-
"""密钥落盘安全回归：主文件只留密文，备份文件里绝不能出现明文 Key。

背景（2026-12-10 踩坑）：明文 Key 做加密迁移时，save_config 先把旧文件备份到
config.yaml.bak 再写新内容——于是明文被完整地留在了备份里。主文件已是密文、
密钥扫描器又刻意跳过 .bak，结果谁都没发现。

用法：.venv\\Scripts\\python.exe tests/test_key_backup_scrub.py
"""
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PASS = FAIL = 0
# 假 Key 一律用扫描器认可的占位符形态（sk-test… / sk-new… / sk-abc…），
# 否则 tools/check_secrets.py 会把这个测试文件本身当成泄露拦下来。
PLAIN = "sk-test0000000000000000000000plain"
CFG = (
    "course:\n  name_contains: x\nquiz:\n  llm:\n    enabled: true\n"
    '    base_url: "https://api.deepseek.com/v1"\n'
    f'    api_key: "{PLAIN}"   # 旧注释要保留\n'
    '    model: "deepseek-flash"\n'
)


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


def fresh():
    d = Path(tempfile.mkdtemp())
    cfg = d / "config.yaml"
    cfg.write_text(CFG, encoding="utf-8")
    return cfg, cfg.with_name("config.yaml.bak")


def main():
    # DPAPI 只有 Windows 有；其它平台（含 CI 的 Linux）上加密会退回明文，测不了，直接跳过
    if sys.platform != "win32":
        print("[SKIP] 非 Windows 平台没有 DPAPI，跳过（CI 上不中断）")
        return 0
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "tools"))
    import set_key_gui as sku  # noqa: E402  (导入放这里：先判断平台再加载)
    from cxlab import secret  # noqa: E402

    # 1) 明文 Key 存在时再次保存 → 备份里不得留明文
    cfg, bak = fresh()
    sku.save_config({"api_key": "sk-new00000000000000000000000", "model": "m"}, config_path=cfg)
    bak_text = bak.read_text(encoding="utf-8")
    check("备份里没有旧的明文 Key", PLAIN not in bak_text)
    check("备份里没有任何 sk- 明文", not re.search(r"sk-[0-9A-Za-z]{12,}", bak_text))
    check("备份仍是合法配置且注释保留", "旧注释要保留" in bak_text and "quiz:" in bak_text)
    new_val = sku.parse_llm(cfg.read_text(encoding="utf-8")).get("api_key") or ""
    check("主文件新 Key 已是密文", secret.is_encrypted(new_val), f"({new_val[:10]}…)")
    check("密文可解回原文", secret.decrypt(new_val) == "sk-new00000000000000000000000")
    check("主文件没有新 Key 的明文", "sk-new00000000000000000000000" not in cfg.read_text(encoding="utf-8"))

    # 2) 已是密文时再保存 → 备份保留密文（不需要也不应该被清空）
    cfg2, bak2 = fresh()
    sku.save_config({"api_key": "sk-abc0000000000000000000000"}, config_path=cfg2)   # 变成密文
    sku.save_config({"model": "m2"}, config_path=cfg2)                              # 再保存一次
    bak2_val = sku.parse_llm(bak2.read_text(encoding="utf-8")).get("api_key") or ""
    check("密文原样留在备份里", secret.is_encrypted(bak2_val), f"({bak2_val[:10]}…)")
    check("备份密文可解回", secret.decrypt(bak2_val) == "sk-abc0000000000000000000000")

    # 3) 清空 Key → 备份里也不该残留之前的明文
    cfg3, bak3 = fresh()
    sku.save_config({"api_key": "", "enabled": False}, config_path=cfg3)
    check("清除 Key 时备份同样无明文", PLAIN not in bak3.read_text(encoding="utf-8"))

    print(f"\n通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
