#!/usr/bin/env python3
"""
apktool で展開した smali にプロキシ設定を注入する(SSL まわりには触らない)。

1) Apache HttpClient
   - smali 全体から `new-instance ..., Lorg/apache/http/impl/client/DefaultHttpClient;`
     を全文検索し、対応する <init> の直後に ProxyHelper.apply(client) を差し込む
     → client.getParams().setParameter("http.route.default-proxy", new HttpHost(HOST, PORT))
   - DefaultHttpClient を継承したクラスも検出(super の <init> 直後に注入)
   - AndroidHttpClient.newInstance() の戻り値にも注入
   - 後から setParams() で HttpParams を差し替えている箇所にも再注入

2) HttpURLConnection (URL.openConnection)
   - Application.onCreate と 最初の Activity の onCreate の先頭で
     ProxyHelper.setSystemProps() を呼び、
     http.proxyHost / http.proxyPort / https.proxyHost / https.proxyPort を設定

使い方:
    python3 inject_httpclient_proxy.py <decoded_dir> --badging badging.txt --manifest manifest.txt
                                       [--host 127.0.0.1] [--port 7998] [--entry com.example.Foo ...]
"""
import argparse
import glob
import os
import re
import sys

DHC = "Lorg/apache/http/impl/client/DefaultHttpClient;"
AHC = "Lorg/apache/http/impl/client/AbstractHttpClient;"
APPLY = "Lproxyinject/ProxyHelper;->apply(Lorg/apache/http/client/HttpClient;)V"
SYSPROPS = "Lproxyinject/ProxyHelper;->setSystemProps()V"
MARKER = "# proxyinject"
ENTRY_MARKER = "# proxyinject-entry"

SKIP_PREFIXES = ("org/apache/http/", "proxyinject/")

RE_SUPER = re.compile(r"^\.super\s+(L[^;]+;)", re.M)
RE_CLASS = re.compile(r"^\.class[^\n]*\s(L[^;]+;)", re.M)
RE_NEW_INSTANCE = re.compile(r"^\s*new-instance\s+([vp]\d+)\s*,\s*(L[^;]+;)\s*$")
RE_INIT = re.compile(
    r"^(\s*)invoke-direct(?:/range)?\s*\{\s*([vp]\d+)[^}]*\}\s*,\s*(L[^;]+;)-><init>\(.*$")
RE_SETPARAMS = re.compile(
    r"^(\s*)invoke-virtual(?:/range)?\s*\{\s*([vp]\d+)[^}]*\}\s*,\s*(L[^;]+;)"
    r"->setParams\(Lorg/apache/http/params/HttpParams;\)V\s*$")
RE_ANDROID_HC = re.compile(
    r"^\s*invoke-static(?:/range)?\s*\{[^}]*\}\s*,\s*Landroid/net/http/AndroidHttpClient;->newInstance\(.*$")
RE_MOVE_RESULT = re.compile(r"^(\s*)move-result-object\s+([vp]\d+)\s*$")


# ---------------------------------------------------------------- helper class
def helper_smali(host, port):
    props = [("http.proxyHost", host), ("http.proxyPort", str(port)),
             ("https.proxyHost", host), ("https.proxyPort", str(port))]
    sp = ""
    for k, v in props:
        sp += ('    const-string v0, "%s"\n'
               '    const-string v1, "%s"\n'
               '    invoke-static {v0, v1}, Ljava/lang/System;->setProperty'
               '(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n') % (k, v)
    return """.class public Lproxyinject/ProxyHelper;
.super Ljava/lang/Object;
.source "ProxyHelper.java"


.method public static setSystemProps()V
    .locals 2

    :try_start
%s    :try_end
    .catch Ljava/lang/Throwable; {:try_start .. :try_end} :catch

    return-void

    :catch
    move-exception v0
    return-void
.end method


.method public static apply(Lorg/apache/http/client/HttpClient;)V
    .locals 4

    invoke-static {}, Lproxyinject/ProxyHelper;->setSystemProps()V

    if-eqz p0, :done

    :try_start
    invoke-interface {p0}, Lorg/apache/http/client/HttpClient;->getParams()Lorg/apache/http/params/HttpParams;
    move-result-object v0

    if-eqz v0, :done

    new-instance v1, Lorg/apache/http/HttpHost;
    const-string v2, "%s"
    const v3, 0x%x
    invoke-direct {v1, v2, v3}, Lorg/apache/http/HttpHost;-><init>(Ljava/lang/String;I)V

    # ConnRoutePNames.DEFAULT_PROXY
    const-string v2, "http.route.default-proxy"
    invoke-interface {v0, v2, v1}, Lorg/apache/http/params/HttpParams;->setParameter(Ljava/lang/String;Ljava/lang/Object;)Lorg/apache/http/params/HttpParams;
    :try_end
    .catch Ljava/lang/Throwable; {:try_start .. :try_end} :catch

    :done
    return-void

    :catch
    move-exception v0
    return-void
.end method
""" % (sp, host, int(port))


def apply_line(indent, reg):
    return "%sinvoke-static/range {%s .. %s}, %s  %s\n" % (indent, reg, reg, APPLY, MARKER)


# ---------------------------------------------------------------- scanning
def iter_smali(decoded_dir):
    for d in sorted(glob.glob(os.path.join(decoded_dir, "smali*"))):
        for path in glob.glob(os.path.join(d, "**", "*.smali"), recursive=True):
            rel = os.path.relpath(path, d).replace(os.sep, "/")
            yield d, path, rel


def find_client_classes(decoded_dir):
    """DefaultHttpClient / AbstractHttpClient と、それを(多段でも)継承したアプリ側クラス"""
    supers = {}
    for _, path, rel in iter_smali(decoded_dir):
        if rel.startswith(SKIP_PREFIXES):
            continue
        src = open(path, encoding="utf-8").read()
        c, s = RE_CLASS.search(src), RE_SUPER.search(src)
        if c and s:
            supers[c.group(1)] = s.group(1)
    targets = {DHC, AHC}
    changed = True
    while changed:
        changed = False
        for cls, sup in supers.items():
            if sup in targets and cls not in targets:
                targets.add(cls)
                changed = True
    return targets


def patch_file(path, client_classes):
    lines = open(path, encoding="utf-8").readlines()
    out = []
    stats = {"new": 0, "init": 0, "setParams": 0, "android": 0}
    pending_android = False
    for line in lines:
        out.append(line)
        if MARKER in line:
            continue
        m = RE_NEW_INSTANCE.match(line)
        if m and m.group(2) in client_classes:
            stats["new"] += 1
            continue
        m = RE_INIT.match(line)
        if m and m.group(3) == DHC:
            # new DefaultHttpClient(...) も、サブクラスでの super(...) 呼び出しもここに来る
            out.append(apply_line(m.group(1), m.group(2)))
            stats["init"] += 1
            continue
        m = RE_SETPARAMS.match(line)
        if m and m.group(3) in client_classes:
            out.append(apply_line(m.group(1), m.group(2)))
            stats["setParams"] += 1
            continue
        if RE_ANDROID_HC.match(line):
            pending_android = True
            continue
        if pending_android:
            mr = RE_MOVE_RESULT.match(line)
            if mr:
                out.append(apply_line(mr.group(1), mr.group(2)))
                stats["android"] += 1
                pending_android = False
            elif line.strip() and not line.strip().startswith((".line", "#")):
                pending_android = False
    if stats["init"] or stats["setParams"] or stats["android"]:
        open(path, "w", encoding="utf-8").writelines(out)
    return stats


# ---------------------------------------------------------------- entry points
def find_smali(decoded_dir, class_name):
    rel = class_name.replace(".", "/") + ".smali"
    for d in sorted(glob.glob(os.path.join(decoded_dir, "smali*"))):
        p = os.path.join(d, rel)
        if os.path.isfile(p):
            return p
    return None


def inject_entry(decoded_dir, cls):
    path = find_smali(decoded_dir, cls)
    if not path:
        print("  WARN: %s の smali が見つかりません(activity-alias の可能性)" % cls)
        return False
    src = open(path, encoding="utf-8").read()
    if ENTRY_MARKER in src:
        print("  %s: 注入済み" % cls)
        return True
    call = "    invoke-static {}, %s  %s\n\n" % (SYSPROPS, ENTRY_MARKER)

    m = re.search(r"^\.method[^\n]*\sonCreate\((Landroid/os/Bundle;)?\)V\n", src, re.M)
    if m:
        start = m.end()
        end = src.index("\n.end method", start)
        body = src[start:end].splitlines(True)
        in_anno = False
        idx = len(body)
        for i, l in enumerate(body):
            s = l.strip()
            if in_anno:
                if s.startswith(".end annotation"):
                    in_anno = False
                continue
            if s.startswith(".annotation"):
                in_anno = True
                continue
            if not s or s.startswith((".", "#")):
                continue
            idx = i  # 最初の命令(またはラベル)の直前
            break
        body.insert(idx, call)
        src = src[:start] + "".join(body) + src[end:]
        print("  %s: 既存の onCreate 先頭に注入" % cls)
    else:
        sup = RE_SUPER.search(src).group(1)
        if m is None and "Application" in sup and "Activity" not in sup:
            method = ("\n.method public onCreate()V\n    .locals 0\n" + call +
                      "    invoke-super {p0}, %s->onCreate()V\n    return-void\n.end method\n" % sup)
        else:
            method = ("\n.method protected onCreate(Landroid/os/Bundle;)V\n    .locals 0\n" + call +
                      "    invoke-super {p0, p1}, %s->onCreate(Landroid/os/Bundle;)V\n"
                      "    return-void\n.end method\n" % sup)
        src = src.rstrip("\n") + "\n" + method
        print("  %s: onCreate が無いので新規追加 (super=%s)" % (cls, sup))
    open(path, "w", encoding="utf-8").write(src)
    return True


def detect_entries(badging_path, manifest_path):
    entries = []
    pkg = None
    if badging_path and os.path.isfile(badging_path):
        b = open(badging_path, encoding="utf-8", errors="replace").read()
        m = re.search(r"^package: name='([^']+)'", b, re.M)
        pkg = m.group(1) if m else None
        m = re.search(r"^launchable-activity: name='([^']+)'", b, re.M)
        if m:
            entries.append(m.group(1))
    if manifest_path and os.path.isfile(manifest_path):
        lines = open(manifest_path, encoding="utf-8", errors="replace").read().splitlines()
        for i, l in enumerate(lines):
            if re.match(r"^\s*E: application\b", l):
                for l2 in lines[i + 1:]:
                    if re.match(r"^\s*E: ", l2):
                        break
                    m = re.search(r'A: android:name\(0x01010003\)="([^"]+)"', l2)
                    if m:
                        name = m.group(1)
                        if name.startswith(".") and pkg:
                            name = pkg + name
                        elif "." not in name and pkg:
                            name = pkg + "." + name
                        entries.insert(0, name)  # Application を先に
                        break
                break
    return entries


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("decoded_dir")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", default="7998")
    ap.add_argument("--badging")
    ap.add_argument("--manifest")
    ap.add_argument("--entry", action="append", default=[])
    a = ap.parse_args()

    smali_dirs = sorted(glob.glob(os.path.join(a.decoded_dir, "smali*")))
    if not smali_dirs:
        sys.exit("ERROR: smali ディレクトリがありません")

    # --- 1) HttpClient
    client_classes = find_client_classes(a.decoded_dir)
    print("== HttpClient クラス ==")
    for c in sorted(client_classes):
        print("  " + c)

    print("\n== HttpClient 注入 ==")
    tot = {"new": 0, "init": 0, "setParams": 0, "android": 0}
    mismatch = []
    for _, path, rel in iter_smali(a.decoded_dir):
        if rel.startswith(SKIP_PREFIXES):
            continue
        st = patch_file(path, client_classes)
        if any(st.values()):
            print("  %-60s new=%d init注入=%d setParams=%d AndroidHttpClient=%d"
                  % (rel, st["new"], st["init"], st["setParams"], st["android"]))
        for k in tot:
            tot[k] += st[k]
        # 直接 new DefaultHttpClient しているのに <init> 注入数が足りないファイルを検出
        dhc_new = sum(1 for l in open(path, encoding="utf-8")
                      if RE_NEW_INSTANCE.match(l) and DHC in l)
        if dhc_new > st["init"]:
            mismatch.append(rel)

    print("\n合計: new-instance=%d / <init>注入=%d / setParams注入=%d / AndroidHttpClient注入=%d"
          % (tot["new"], tot["init"], tot["setParams"], tot["android"]))
    if mismatch:
        print("WARN: new-instance に対して注入が足りないファイル:")
        for r in mismatch:
            print("  " + r)
    if tot["init"] + tot["android"] == 0:
        sys.exit("ERROR: HttpClient の生成箇所が見つかりませんでした")

    helper_dir = os.path.join(smali_dirs[0], "proxyinject")
    os.makedirs(helper_dir, exist_ok=True)
    with open(os.path.join(helper_dir, "ProxyHelper.smali"), "w", encoding="utf-8") as f:
        f.write(helper_smali(a.host, a.port))

    # --- 2) HttpURLConnection 用 System.setProperty
    print("\n== System.setProperty 注入(起動時) ==")
    entries = a.entry or detect_entries(a.badging, a.manifest)
    ok = False
    for e in dict.fromkeys(entries):
        ok = inject_entry(a.decoded_dir, e) or ok
    if not ok:
        print("WARN: 起動時の注入先が見つかりません。HttpClient 生成時には setSystemProps が呼ばれます")

    print("\n完了: %s:%s" % (a.host, a.port))


if __name__ == "__main__":
    main()
