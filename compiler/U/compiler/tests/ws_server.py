import socket, threading, base64, hashlib, struct, time
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
def handle(c):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = c.recv(4096)
        if not chunk: c.close(); return
        data += chunk
    key = b""
    for line in data.split(b"\r\n"):
        if line.lower().startswith(b"sec-websocket-key:"):
            key = line.split(b":",1)[1].strip()
    accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
    c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
              b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
    # echo loop
    while True:
        h = c.recv(2)
        if len(h) < 2: break
        op = h[0] & 0x0F
        masked = h[1] & 0x80
        n = h[1] & 0x7F
        if n == 126: n = struct.unpack(">H", c.recv(2))[0]
        elif n == 127: n = struct.unpack(">Q", c.recv(8))[0]
        mask = c.recv(4) if masked else b"\0\0\0\0"
        pay = b""
        while len(pay) < n: pay += c.recv(n - len(pay))
        pay = bytes(b ^ mask[i % 4] for i, b in enumerate(pay))
        if op == 0x8: break
        if op == 0x1:
            out = b"echo:" + pay
            hdr = bytes([0x81])
            if len(out) < 126: hdr += bytes([len(out)])
            else: hdr += bytes([126]) + struct.pack(">H", len(out))
            c.sendall(hdr + out)
    c.close()
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 8099)); srv.listen(5)
def loop():
    while True:
        try: c,_ = srv.accept(); threading.Thread(target=handle,args=(c,),daemon=True).start()
        except Exception: break
threading.Thread(target=loop, daemon=True).start()
time.sleep(60)
