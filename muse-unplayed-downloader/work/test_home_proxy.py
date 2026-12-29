import socket, ssl, os, re, sys

env = os.environ.get("HTTPS_PROXY", "")
m = re.match(r"http://([^:/]+):(\d+)", env)
if not m:
    sys.exit(f"cannot parse HTTPS_PROXY: {env!r}")
ph = m.group(1)
NAS = os.environ.get("MUSE_NAS_PROXY_HOST", "100.x.x.x")
NAS_PORT = int(os.environ.get("MUSE_NAS_PROXY_PORT", "8899"))
s = socket.create_connection((ph, 3130), timeout=30)
def read_head(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf.decode(errors="replace")

s.sendall(f"CONNECT {NAS}:{NAS_PORT} HTTP/1.1\r\nHost: {NAS}:{NAS_PORT}\r\n\r\n".encode())
h1 = read_head(s)
print("tunnel->NAS proxy:", h1.splitlines()[0] if h1 else "(no response)")
if " 200" not in h1:
    sys.exit("tunnel CONNECT failed")
s.sendall(b"CONNECT api.ipify.org:443 HTTP/1.1\r\nHost: api.ipify.org:443\r\n\r\n")
h2 = read_head(s)
print("home proxy->ipify:", h2.splitlines()[0] if h2 else "(no response)")
if " 200" not in h2:
    sys.exit("home proxy CONNECT failed")
ctx = ssl.create_default_context()
ss = ctx.wrap_socket(s, server_hostname="api.ipify.org")
ss.sendall(b"GET / HTTP/1.1\r\nHost: api.ipify.org\r\nConnection: close\r\n\r\n")
data = b""
while True:
    chunk = ss.recv(4096)
    if not chunk:
        break
    data += chunk
body = data.decode(errors="replace").split("\r\n\r\n", 1)[-1].strip()
print("EGRESS IP via home proxy:", body)
