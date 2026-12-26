"""MDCx 无码番号判定规则（第三方片段，独立隔离）。

来源项目：MDCx
- 仓库：https://github.com/sqzw-x/mdcx
- 上游文件：mdcx/number.py::is_uncensored
- 上游许可证：GNU General Public License v3.0（见项目根 LICENSE 与 THIRD_PARTY_NOTICES.md）

本地修改说明：
- 仅抽取无码番号前缀表与正则判定逻辑，封装为独立模块；
- 函数名、数据结构与调用方式为适配本工具做了重命名与整理；
- 判定规则本身与上游保持等价。
"""
from __future__ import annotations

import re

# 命中正则或以下前缀之一即视为无码番号；不修改番号本体。
_UNCENSORED_NUMBER_PREFIXES = (
    "BT-", "CT-", "EMP-", "CCDV-", "CWP-", "CWPBD-", "DSAM-", "DRC-", "DRG-",
    "GACHI-", "heydouga", "JAV-", "LAF-", "LAFBD-", "HEYZO-", "KTG-", "KP-", "KG-",
    "LLDV-", "MCDV-", "MKD-", "MKBD-", "MMDV-", "NIP-", "PB-", "PT-", "QE-", "RED-",
    "RHJ-", "S2M-", "SKY-", "SKYHD-", "SMD-", "SSDV-", "SSKP-", "TRG-", "TS-",
    "xxx-av-", "YKB-", "bird", "bouga",
)
_UNCENSORED_N_RE = re.compile(r"n\d{4}")
_UNCENSORED_DATE_RE = re.compile(r"[^.]+\.\d{2}\.\d{2}\.\d{2}")


def is_uncensored_number(number: str) -> bool:
    """判断番号是否命中无码番号表/正则（离线，不联网）。"""
    num = str(number or "")
    if _UNCENSORED_N_RE.match(num) or _UNCENSORED_DATE_RE.search(num):
        return True
    upper = num.upper()
    return any(upper.startswith(prefix.upper()) for prefix in _UNCENSORED_NUMBER_PREFIXES)