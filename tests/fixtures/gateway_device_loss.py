"""Private HTTP process that scripts a device-loss response and exit status."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import sys
import threading


ROUTE = "/v1/chat/completions"


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def stream(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != ROUTE or not 1 <= size <= 32:
            self.send_error(400)
            return
        marker = self.rfile.read(size).decode("ascii")
        print(marker, flush=True)
        if self.server.phase == "initial" and marker == "peer":
            # The other request will terminate this process while this stream is open.
            frame = b'data: {"choices":[{"delta":{"content":"peer-start"}}]}\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
            self.wfile.flush()
            threading.Event().wait(8)
            self.close_connection = True
        elif self.server.phase == "initial" and marker == "loss":
            self.stream(b'data: {"error":{"code":"device_lost","message":"private fixture"}}\n\n')
            os._exit(75)
        elif self.server.phase == "replacement" and marker == "fresh":
            self.stream(b'data: {"choices":[{"delta":{"content":"replacement"}}]}\n\ndata: [DONE]\n\n')
        else:
            self.send_error(400)


if __name__ == "__main__":
    phase, port = sys.argv[1:]
    with ThreadingHTTPServer(("127.0.0.1", int(port)), Fixture) as server:
        server.phase = phase
        print(server.server_port, flush=True)
        server.serve_forever()
