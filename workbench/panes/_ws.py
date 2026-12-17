"""Shared RFC 6455 WebSocket upgrade, same-origin guard, and framing helpers."""
import base64, hashlib, socket, struct

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
ws_is_upgrade = lambda h: (h.headers.get("Sec-WebSocket-Key") or "").strip() if (h.headers.get("Upgrade") or "").lower() == "websocket" else ""
ws_accept = lambda key: base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")

def ws_refused(h):
    site, origin = h.headers.get("Sec-Fetch-Site"), h.headers.get("Origin")
    if site and site != "same-origin": return f"cross-site stream refused (Sec-Fetch-Site: {site})"
    if origin and origin not in h.origins and not h.remote.origin_allowed(origin, h.headers.get("Host")): return f"origin not allowed: {origin}"
    return None

def ws_upgrade(h, key):
    h.send_response(101)
    for k, v in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", ws_accept(key))): h.send_header(k, v)
    h.end_headers()
    h.connection.settimeout(30)      # a held socket whose phone went to sleep: a write fails in 30 s instead of wedging this server thread forever

def _frame(op, data):
    b = data if isinstance(data, (bytes, bytearray)) else bytes(data)
    n = len(b)
    head = bytes([n]) if n < 126 else b"\x7e" + n.to_bytes(2, "big") if n < 65536 else b"\x7f" + n.to_bytes(8, "big")
    return bytes([0x80 | (op & 0x0F)]) + head + b

ws_text = lambda text: _frame(0x1, text.encode("utf-8"))
ws_ping = lambda payload=b"": _frame(0x9, payload[:125])
ws_pong = lambda payload=b"": _frame(0xA, payload[:125])
ws_close = lambda code=1000, reason="": _frame(0x8, struct.pack("!H", int(code)) + reason.encode("utf-8")[:120])

def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c: return None
        buf.extend(c)
    return bytes(buf)

def ws_read_frame(sock, max_len=65536, timeout=1.0):
    prev = None
    try:
        prev = sock.gettimeout(); sock.settimeout(timeout)
        hdr = _recv_exact(sock, 2)
        if not hdr: return None
        op, masked, n = hdr[0] & 0x0F, bool(hdr[1] & 0x80), hdr[1] & 0x7F
        if n in (126, 127):
            ext = _recv_exact(sock, 2 if n == 126 else 8)
            if not ext: return None
            n = int.from_bytes(ext, "big")
        if n > max_len: return None
        mask = _recv_exact(sock, 4) if masked else b""
        if masked and not mask: return None
        data = _recv_exact(sock, n) if n else b""
        if data is None: return None
        return op, (bytes(b ^ mask[i & 3] for i, b in enumerate(data)) if masked and data else data)
    except (OSError, socket.timeout, ValueError): return None
    finally:
        try: sock.settimeout(prev)
        except OSError: pass
