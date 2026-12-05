#!/usr/bin/env python3
"""
apktool で展開した smali の onCreate 先頭に、次の処理を注入する。

    System.setProperty("https.proxyHost", HOST);
    System.setProperty("https.proxyPort", PORT);
    (--also-http 指定時は http.proxyHost / http.proxyPort も)

使い方:
    python3 inject_proxy.py <decoded_dir> <com.example.MainActivity> [--host 127.0.0.1] [--port 7998] [--also-http]
"""
import argparse
import glob
import os
import re
import sys

MARKER = "# injected-by-inject_proxy"


def find_smali(decoded_dir, class_name):
    rel = class_name.replace(".", "/") + ".smali"
    for d in sorted(glob.glob(os.path.join(decoded_dir, "smali*"))):
        p = os.path.join(d, rel)
        if os.path.isfile(p):
            return p
    return None


def build_payload(host, port, also_http):
    props = [("https.proxyHost", host), ("https.proxyPort", port)]
    if also_http:
        props += [("http.proxyHost", host), ("http.proxyPort", port)]
    lines = ["", "    " + MARKER]
    for k, v in props:
        lines += [
            '    const-string v0, "%s"' % k,
            '    const-string v1, "%s"' % v,
            "    invoke-static {v0, v1}, Ljava/lang/System;->setProperty(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;",
        ]
    lines.append("    " + MARKER + " end")
    lines.append("")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("decoded_dir")
    ap.add_argument("class_name")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", default="7998")
    ap.add_argument("--also-http", action="store_true")
    a = ap.parse_args()

    path = find_smali(a.decoded_dir, a.class_name)
    if not path:
        sys.exit("ERROR: %s の smali が見つかりません" % a.class_name)
    print("target:", path)

    src = open(path, encoding="utf-8").read()
    if MARKER in src:
        print("既に注入済みなのでスキップ")
        return

    payload = build_payload(a.host, a.port, a.also_http)

    # Activity なら onCreate(Bundle)V、Application なら onCreate()V
    m = re.search(
        r"^\.method[^\n]*\sonCreate\((Landroid/os/Bundle;)?\)V\n", src, re.M
    )

    if m:
        start = m.end()
        end = src.index(".end method", start)
        body = src[start:end]

        rm = re.search(r"^(\s*)\.(locals|registers)\s+(\d+)\s*$", body, re.M)
        if not rm:
            sys.exit("ERROR: onCreate に .locals/.registers がありません")

        kind, n = rm.group(2), int(rm.group(3))
        if kind == "locals":
            new_n = max(n, 2)
        else:
            # .registers は引数込みなので、v0,v1 を確保するため +2
            new_n = n + 2
        new_decl = "%s.%s %d" % (rm.group(1), kind, new_n)

        # 注入はメソッドの一番最初(.locals行の直後)。この時点で v0,v1 は未使用なので安全
        body = body[: rm.start()] + new_decl + "\n" + payload + body[rm.end() + 1:]
        src = src[:start] + body + src[end:]
        print("既存の onCreate に注入しました (.%s %d -> %d)" % (kind, n, new_n))
    else:
        # onCreate を持たないクラス → 親の onCreate を呼ぶメソッドを新規追加
        sm = re.search(r"^\.super\s+(L[^;]+;)", src, re.M)
        if not sm:
            sys.exit("ERROR: .super が見つかりません")
        sup = sm.group(1)
        is_app = "Application" in sup and "Activity" not in sup
        if is_app:
            method = (
                "\n.method public onCreate()V\n"
                "    .locals 2\n" + payload +
                "    invoke-super {p0}, %s->onCreate()V\n"
                "    return-void\n"
                ".end method\n" % sup
            )
        else:
            method = (
                "\n.method protected onCreate(Landroid/os/Bundle;)V\n"
                "    .locals 2\n" + payload +
                "    invoke-super {p0, p1}, %s->onCreate(Landroid/os/Bundle;)V\n"
                "    return-void\n"
                ".end method\n" % sup
            )
        src = src.rstrip("\n") + "\n" + method
        print("onCreate が無かったので新規追加しました (super=%s)" % sup)

    open(path, "w", encoding="utf-8").write(src)


if __name__ == "__main__":
    main()
