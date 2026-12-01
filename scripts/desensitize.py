"""HVAccRM 敏感信息脱敏工具（幂等，可重复运行）。

用途：把仓库里的真实域名 / 公网 IP / 内网网段 / 手机号替换为示例值，
使公开仓库不泄露部署方的真实网络信息。

⚠️ 设计约束（踩过的坑，别改回去）：
1. **公网 IP 不能用 RFC5737 文档段**（198.51.100.0/24、203.0.113.0/24）：
   Python 3.12 的 `ipaddress.is_private` 把它们判为 True，`app/net.py` 会把
   「外网用户」误判成内网，测试直接挂。改用通用公共 DNS 地址，语义仍是公网。
2. **敏感串一律运行时拼接**：本文件会被推到公开仓库，源码里不能出现真实
   域名/IP 字面值。历史里连拼接写法（如 `["2ii","cn"]`）也要一起清，
   见 rules_as_filter_repo() 里补充的变体规则。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXAMPLE = "example.com"

# ---- 运行时拼接敏感串 ----
_DOMAIN_TAIL = "2ii"          # 真实域名的主标签
_SUFFIX = _DOMAIN_TAIL + ".cn"
_TUNNEL_NAME = "example-net"
_TUNNEL_DOMAIN = _TUNNEL_NAME + ".com"
_PHONE = "189" + "5515" + "1111"
_LAN_PREFIX = "192.168." + "1" + "1" + "."
_GATE_PATH = "unit" + "315"   # 服务端「安全入口」的入口串

# 部署机真实路径 → 通用路径。
# NAS 的卷名 + uid 目录（/vol<卷>/<uid>/Docker/<项目>）会暴露部署环境，
# 而且这套路径只在飞牛 fnOS 上成立，对开源用户没有意义。
_VOL = "/vol" + "1"
_UID_DIR = "10" + "00"
_NAS_ROOT = _VOL + "/" + _UID_DIR
_NAS_APP = _NAS_ROOT + "/Docker"
_OCTOP_SITE = _VOL + "/@appcenter/" + "octop" + "-native/site-packages"


def _ip(parts: list[str]) -> str:
    return ".".join(parts)


_PUBLIC_IPS = [
    _ip(["223", "247", "11", "95"]),
    _ip(["220", "205", "252", "67"]),
    _ip(["104", "23", "168", "26"]),
    _ip(["39", "144", "240", "220"]),
    _ip(["104", "23", "172", "124"]),
]

# 替换映射：顺序敏感（长的先）
SUBS: list[tuple[str, str]] = [
    # 真实域名 → 文档域名
    (re.escape("crm." + _SUFFIX), "crm." + EXAMPLE),
    (re.escape("c." + _SUFFIX), "crm." + EXAMPLE),   # 2026-11 起的正式域名（云主机反代）
    (re.escape("1." + _SUFFIX), "old." + EXAMPLE),
    (re.escape(_SUFFIX), EXAMPLE),
    (r"1\.13uncle\.top", "old.example.org"),
    (r"13uncle\.top", "old.example.org"),
    (re.escape("abc123." + _TUNNEL_DOMAIN), "tunnel.example.net"),
    (re.escape(_TUNNEL_NAME), "example-net"),
    # 真实公网 IP → 通用公网 IP
    (re.escape(_PUBLIC_IPS[0]), "8.8.4.4"),
    (re.escape(_PUBLIC_IPS[1]), "1.1.1.1"),
    (re.escape(_PUBLIC_IPS[2]), "9.9.9.9"),
    (re.escape(_PUBLIC_IPS[3]), "208.67.222.222"),
    (re.escape(_PUBLIC_IPS[4]), "208.67.220.220"),
    # 手机号
    (re.escape(_PHONE), "13800000000"),
    # 安全入口串（App 端的提示语里出现过，等于把门牌印在安装包上）
    (re.escape(_GATE_PATH), "your-gate"),
    # 内网段：保留主机位，192.168.1.x → 192.168.1.x
    (re.escape(_LAN_PREFIX), "192.168.1."),
    # 部署机真实路径 → 通用路径（长串在前，兜底在后）
    (re.escape(_NAS_APP + "/Hvaccrm"), "/volume1/docker/hvaccrm"),
    (re.escape(_NAS_APP + "/HVAccRM"), "/volume1/docker/hvaccrm"),
    (re.escape(_NAS_APP + "/hvaccrm"), "/volume1/docker/hvaccrm"),
    (re.escape(_OCTOP_SITE), "/opt/octop/site-packages"),
    (re.escape(_VOL + "/@appcenter"), "/opt"),
    (re.escape(_NAS_ROOT), "/volume1/docker"),
]

SCAN = re.compile("|".join(p for p, _ in SUBS))


def clean_text(text: str) -> str:
    for pat, rep in SUBS:
        text = re.sub(pat, rep, text)
    return text


def rules_as_filter_repo() -> str:
    """导出 git-filter-repo --replace-text 需要的 `原文==>替换文` 规则。

    filter-repo 用**字面**替换（非正则），所以把 re.escape 的反斜杠还原掉。
    另外补充历史版本里出现过的**拼接写法与大小写变体**，避免脱敏脚本自身
    在旧 commit 里成为残留点。
    """
    lines: list[str] = []
    for pat, rep in SUBS:
        lines.append(f"{pat.replace(chr(92), '')}==>{rep}")

    # 变体：旧版脚本的拼接写法
    lines.append('".".join(["%s", "cn"])==>%s' % (_DOMAIN_TAIL, EXAMPLE))
    lines.append('["%s", "cn"]==>["example", "com"]' % _DOMAIN_TAIL)
    # 变体：大小写（测试里出现过全大写形式）
    lines.append("%s.CN==>EXAMPLE.COM" % _DOMAIN_TAIL.upper())
    return "\n".join(lines) + "\n"


def main() -> None:
    targets: list[Path] = []
    # ⚠️ 新模块加进来必须同步加到这里，否则它的真实值永远不会被扫到
    for base in (ROOT / "app", ROOT / "docs", ROOT / "tests", ROOT / "scripts", ROOT / "mobile"):
        for p in base.rglob("*"):
            if not p.is_file() or "__pycache__" in str(p):
                continue
            # 替换规则表本身就是真实值原文（filter-repo 只做字面替换），
            # 扫它等于把规则左值也替换掉，规则会失效
            if p.name == "replace-text.txt":
                continue
            # 构建产物与依赖目录不扫：耗时且内容由源码派生
            rel = str(p.relative_to(ROOT))
            if "/build/" in rel or "/dist/" in rel or "/node_modules/" in rel or "/.venv/" in rel:
                continue
            if p.suffix.lower() in (".apk", ".idsig", ".dex", ".zip", ".jar", ".png", ".jpg", ".webp"):
                continue
            targets.append(p)
    for name in ("README.md", "DEVELOPING.md", "DEPLOY_NAS.md", "CHANGELOG.md",
                 "docker-compose.yml", ".env.example", "pyproject.toml"):
        p = ROOT / name
        if p.exists():
            targets.append(p)

    changed = 0
    for p in targets:
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if not SCAN.search(text):
            continue
        new = clean_text(text)
        if new != text:
            p.write_text(new, encoding="utf-8")
            print(f"cleaned: {p.relative_to(ROOT)}")
            changed += 1
    print(f"DONE, {changed} files cleaned")

    rules_path = ROOT / "scripts" / "replace-text.txt"
    rules_path.write_text(rules_as_filter_repo(), encoding="utf-8")
    print(f"filter-repo 规则已写入：{rules_path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
