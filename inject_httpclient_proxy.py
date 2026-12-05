#!/usr/bin/env python3
"""
apktool で展開した smali を走査し、Apache HttpClient を生成している箇所の直後に

    ProxyHelper.apply(client);
      → client.getParams().setParameter("http.route.default-proxy",
                                         new HttpHost(HOST, PORT));

を差し込む。SSL まわり(既存の証明書回避パッチ)には一切触らない。

対象:
  - invoke-direct ... Lorg/apache/http/impl/client/DefaultHttpClient;-><init>
    (サブクラスのコンストラクタ内の super 呼び出しも含む)
  - invoke-static ... Landroid/net/http/AndroidHttpClient;->newInstance の move-result-object

使い方:
    python3 inject_httpclient_proxy.py <decoded_dir> [--host 127.0.0.1] [--port 7998]
"""
import argparse
import glob
import os
import re
import sys

HELPER_CLASS = "Lproxyinject/ProxyHelper;"
HELPER_CALL = "Lproxyinject/ProxyHelper;->apply(Lorg/apache/http/client/HttpClient;)V"
MARKER = "# proxyinject"

# DefaultHttpClient の <init>。1つ目のレジスタが生成されたオブジェクト
RE_DHC_INIT = re.compile(
    r"^(\s*)invoke-direct(?:/range)?\s*\{\s*([vp]\d+)[^}]*\}\s*,\s*"
    r"Lorg/apache/http/impl/client/DefaultHttpClient;-><init>\(.*$"
)
RE_ANDROID_HC = re.compile(
    r"^\s*invoke-static(?:/range)?\s*\{[^}]*\}\s*,\s*"
    r"Landroid/net/http/AndroidHttpClient;->newInstance\(.*$"
)
RE_MOVE_RESULT = re.compile(r"^(\s*)move-result-object\s+([vp]\d+)\s*$")

# 再パッチしない / 触らないディレクトリ(同梱された httpclient 本体など)
SKIP_PREFIXES = ("org/apache/http/", "proxyinject/")


def helper_smali(host, port):
    return """.class public Lproxyinject/ProxyHelper;
.super Ljava/lang/Object;
.source "ProxyHelper.java"


.method public static apply(Lorg/apache/http/client/HttpClient;)V
    .locals 4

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
""" % (host, int(port))


def call_line(indent, reg):
    # /range を使えば v16 以上のレジスタでも安全
    return "%sinvoke-static/range {%s .. %s}, %s  %s\n" % (
        indent, reg, reg, HELPER_CALL, MARKER)


def patch_file(path):
    lines = open(path, encoding="utf-8").readlines()
    out = []
    count = 0
    pending_android = False
    for line in lines:
        out.append(line)
        if MARKER in line:
            continue
        m = RE_DHC_INIT.match(line)
        if m:
            out.append(call_line(m.group(1), m.group(2)))
            count += 1
            continue
        if RE_ANDROID_HC.match(line):
            pending_android = True
            continue
        if pending_android:
            mr = RE_MOVE_RESULT.match(line)
            if mr:
                out.append(call_line(mr.group(1), mr.group(2)))
                count += 1
                pending_android = False
            elif line.strip() and not line.strip().startswith((".line", "#")):
                pending_android = False
    if count:
        open(path, "w", encoding="utf-8").writelines(out)
    return count


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("decoded_dir")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", default="7998")
    a = ap.parse_args()

    smali_dirs = sorted(glob.glob(os.path.join(a.decoded_dir, "smali*")))
    if not smali_dirs:
        sys.exit("ERROR: smali ディレクトリがありません")

    total = 0
    for d in smali_dirs:
        for path in glob.glob(os.path.join(d, "**", "*.smali"), recursive=True):
            rel = os.path.relpath(path, d).replace(os.sep, "/")
            if rel.startswith(SKIP_PREFIXES):
                continue
            n = patch_file(path)
            if n:
                print("patched %2d site(s): %s" % (n, rel))
                total += n

    if total == 0:
        sys.exit("ERROR: DefaultHttpClient / AndroidHttpClient の生成箇所が見つかりませんでした")

    helper_dir = os.path.join(smali_dirs[0], "proxyinject")
    os.makedirs(helper_dir, exist_ok=True)
    with open(os.path.join(helper_dir, "ProxyHelper.smali"), "w", encoding="utf-8") as f:
        f.write(helper_smali(a.host, a.port))

    print("合計 %d 箇所に %s:%s のプロキシを設定しました" % (total, a.host, a.port))


if __name__ == "__main__":
    main()
