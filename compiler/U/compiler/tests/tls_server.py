import http.server, ssl, threading, time
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        b=b"secure hello from TLS"
        self.send_response(200); self.send_header("Content-Length",str(len(b)))
        self.end_headers(); self.wfile.write(b)
srv=http.server.HTTPServer(("127.0.0.1",8443),H)
ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/tmp/cert.pem","/tmp/key.pem")
srv.socket=ctx.wrap_socket(srv.socket,server_side=True)
threading.Thread(target=srv.serve_forever,daemon=True).start()
time.sleep(90)
