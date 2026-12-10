#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""托盘气泡推送（零第三方依赖）。

优先用 .NET 自带的 System.Windows.Forms.NotifyIcon.ShowBalloonTip（Windows 10/11 会显示
在通知中心），通过 powershell -NoProfile -WindowStyle Hidden -EncodedCommand 调用，
中文用 UTF-16LE + base64 传参，彻底绕开 cmd/PS 的引号与编码坑。

失败时逐级降级：msg.exe → 控制台打印。一次上新合并成一条（与 C 版一致）。
"""

import base64
import os
import subprocess
import sys
import time

TITLE = "Mercari 上新"


def _ps_quote(s):
    return "'" + s.replace("'", "''") + "'"


def toast(title, message, duration_ms=10000, keep_s=8):
    """弹一个气泡。返回 True/False。"""
    script = (
        "$ErrorActionPreference='Stop';"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Add-Type -AssemblyName System.Drawing;"
        "$n=New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon=[System.Drawing.SystemIcons]::Information;"
        "$n.BalloonTipTitle=" + _ps_quote(title) + ";"
        "$n.BalloonTipText=" + _ps_quote(message) + ";"
        "$n.BalloonTipIcon=[System.Windows.Forms.ToolTipIcon]::Info;"
        "$n.Visible=$true;"
        f"$n.ShowBalloonTip({int(duration_ms)});"
        f"Start-Sleep -Milliseconds {int(keep_s * 1000)};"
        "$n.Visible=$false;$n.Dispose();"
    )
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    for exe in ("powershell", "pwsh"):
        try:
            p = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                                "-EncodedCommand", enc],
                               capture_output=True, timeout=keep_s + 20)
            if p.returncode == 0:
                return True
        except Exception:
            continue
    return False


def msg_fallback(title, message):
    try:
        subprocess.run(["msg", "*", f"{title}: {message}"], capture_output=True, timeout=10)
        return True
    except Exception:
        return False


def notify_new(tag, new_items, total=None, enable=True, max_lines=3):
    """把「某个 tag 的新增商品」合并成一条气泡。返回是否真的弹出来了。"""
    if not new_items:
        return False
    n = len(new_items)
    head = new_items[:max_lines]
    lines = []
    for it in head:
        nm = (it.get("title") or it.get("id") or "")[:40]
        lines.append(f"¥{int(it.get('price') or 0)} {nm}")
    if n > len(head):
        lines.append(f"…另有 {n - len(head)} 件")
    title = f"{tag} · 新上架 {n} 件"
    body = "\n".join(lines)
    if total is not None:
        body += f"\n（档案共 {total} 件）"
    print(f"[推送] {title}\n        " + "\n        ".join(lines))
    if not enable:
        return False
    if toast(title, body):
        return True
    if msg_fallback(title, body):
        return True
    print("[推送] 气泡不可用（无桌面会话？），已降级为控制台输出")
    return False


if __name__ == "__main__":
    ok = toast(TITLE, "测试气泡：園田智代子 新上架 3 件\n¥1200 アクスタ\n¥800 缶バッジ")
    print("toast:", "OK" if ok else "FAILED")
    sys.exit(0 if ok else 1)
