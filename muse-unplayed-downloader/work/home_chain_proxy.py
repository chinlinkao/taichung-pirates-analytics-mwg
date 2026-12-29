#!/usr/bin/env python3
"""本機鏈式代理：yt-dlp -> 本機 -> Muse tunnel proxy(3130) -> NAS proxy.py -> 家裡網路出口。

監聽 127.0.0.1:18899，只處理 CONNECT（YouTube 全程 HTTPS，足夠）。
每一條連線：先向 tunnel proxy 發 CONNECT NAS:8899（帶 runtime proxy 的認證），
隧道通了之後把用戶端的 CONNECT 原樣轉給 NAS 上的 proxy.py，再雙向轉送。
認證資訊只從環境變數 HTTPS_PROXY 讀取，不寫入任何檔案或日誌。
NAS 位址與埠號透過環境變數 MUSE_NAS_PROXY_HOST（預設 100.x.x.x）與 MUSE_NAS_PROXY_PORT（預設 8899）設定。
"""
import base64
import os
import re
import socket
import sys
import threading

LISTEN_HOST, LISTEN_PORT = "127.0.0.1", 18899
NAS_HOST = os.environ.get("MUSE_NAS_PROXY_HOST", "100.x.x.x")
NAS_PORT = int(os.environ.get("MUSE_NAS_PROXY_PORT", "8899"))


def tunnel_endpoint():
    env = os.environ.get("HTTPS_PROXY", "")
    m = re.match(r"http://(?:([^:@/]+):([^@/]+)@)?([^:/]+):(\d+)", env)
    if not m:
        raise RuntimeError("cannot parse HTTPS_PROXY")
    user, pw, host = m.group(1), m.group(2), m.group(3)
    auth = ""
    if user:
        token = base64.b64encode(f"{user}:{pw}".encode()).decode()
        auth = f"Proxy-Authorization: Basic {token}\r\n"
    return host, 3130, auth


def read_head(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client):
    try:
        head = read_head(client)
        if not head:
            client.close()
            return
        first = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if not first.upper().startswith("CONNECT "):
            client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            client.close()
            return
        host, port, auth = tunnel_endpoint()
        up = socket.create_connection((host, port), timeout=60)
        up.sendall(
            f"CONNECT {NAS_HOST}:{NAS_PORT} HTTP/1.1\r\n"
            f"Host: {NAS_HOST}:{NAS_PORT}\r\n{auth}\r\n".encode()
        )
        resp = read_head(up)
        if b" 200" not in resp.split(b"\r\n", 1)[0]:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            client.close()
            up.close()
            return
        # 把用戶端原始 CONNECT 請求轉給 NAS proxy，並轉回它的回應
        up.sendall(head)
        resp2 = read_head(up)
        client.sendall(resp2)
        if b" 200" not in resp2.split(b"\r\n", 1)[0]:
            client.close()
            up.close()
            return
        t = threading.Thread(target=pipe, args=(client, up), daemon=True)
        t.start()
        pipe(up, client)
        t.join(timeout=5)
    except Exception:
        try:
            client.close()
        except OSError:
            pass


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(64)
    print(f"chain proxy listening on {LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
