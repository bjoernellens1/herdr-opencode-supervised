"""Drop one response at a controlled boundary on a private Herdr connection."""

import contextlib
import json
import os
import signal
import socket
import socketserver
import struct
import threading


@contextlib.contextmanager
def spawn_fault(endpoint, upstream_path, checkpoint, action_id, *, before_delivery=False):
    gate = threading.Lock()
    credentials = struct.Struct("3i")
    limit = 1024 * 1024

    class Relay(socketserver.StreamRequestHandler):
        def handle(self):
            peer_pid, peer_uid, _ = credentials.unpack(
                self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
            if peer_uid != os.getuid() or peer_pid in (0, os.getpid()):
                raise RuntimeError("unexpected client for the private spawn relay")
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.settimeout(10)
                upstream.connect(str(upstream_path))
                with upstream.makefile("rb") as replies:
                    while raw := self.rfile.readline(limit + 1):
                        if len(raw) > limit:
                            raise ValueError("oversized private Herdr request")
                        request = json.loads(raw)
                        params = request.get("params") or {}
                        labels = params.get("labels") or {}
                        if request.get("method") == "terminal.run" and labels.get("hos-action") == action_id:
                            with gate:
                                if not checkpoint.exists():
                                    pidfd = os.pidfd_open(peer_pid)
                                    try:
                                        receipt = None
                                        if not before_delivery:
                                            upstream.sendall(raw)
                                            reply = json.loads(replies.readline(limit + 1))
                                            receipt = reply.get("result")
                                            if not isinstance(receipt, dict) or reply.get("id") != request.get("id"):
                                                raise RuntimeError("native spawn did not produce the exact successful reply")
                                        with checkpoint.open("x") as stream:
                                            json.dump({"params": params, "forwarded": not before_delivery,
                                                       "receipt": receipt}, stream)
                                            stream.flush()
                                            os.fsync(stream.fileno())
                                        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                                    finally:
                                        os.close(pidfd)
                                    return
                        upstream.sendall(raw)
                        reply = replies.readline(limit + 1)
                        if len(reply) > limit:
                            raise ValueError("oversized private Herdr reply")
                        if not reply:
                            return
                        self.wfile.write(reply)

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    with Server(str(endpoint), Relay) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
