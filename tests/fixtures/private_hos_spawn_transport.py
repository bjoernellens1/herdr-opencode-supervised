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
def native_effect_fault(endpoint, upstream_path, checkpoint, method, matches, *, before_delivery=False,
                        record_replays=False):
    gate = threading.Lock()
    credentials = struct.Struct("3i")
    limit = 1024 * 1024

    class Relay(socketserver.StreamRequestHandler):
        def handle(self):
            peer_pid, peer_uid, _ = credentials.unpack(
                self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
            if peer_uid != os.getuid() or peer_pid in (0, os.getpid()):
                raise RuntimeError("unexpected client for the private Herdr relay")
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.settimeout(10)
                upstream.connect(str(upstream_path))
                with upstream.makefile("rb") as replies:
                    while raw := self.rfile.readline(limit + 1):
                        if len(raw) > limit:
                            raise ValueError("oversized private Herdr request")
                        request = json.loads(raw)
                        params = request.get("params") or {}
                        if request.get("method") == method and matches(params):
                            with gate:
                                first = not checkpoint.exists()
                                if first or record_replays:
                                    pidfd = os.pidfd_open(peer_pid) if first else None
                                    try:
                                        receipt = None
                                        forwarded = not first or not before_delivery
                                        if forwarded:
                                            upstream.sendall(raw)
                                            reply_raw = replies.readline(limit + 1)
                                            reply = json.loads(reply_raw)
                                            receipt = reply.get("result")
                                            if not isinstance(receipt, dict) or reply.get("id") != request.get("id"):
                                                raise RuntimeError("native action did not produce the exact successful reply")
                                        with checkpoint.open("a") as stream:
                                            print(json.dumps({"params": params, "forwarded": forwarded,
                                                              "receipt": receipt}), file=stream)
                                            stream.flush()
                                            os.fsync(stream.fileno())
                                        if pidfd is not None:
                                            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                                            return
                                        self.wfile.write(reply_raw)
                                    finally:
                                        if pidfd is not None:
                                            os.close(pidfd)
                                    continue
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
            endpoint.unlink()


def spawn_fault(endpoint, upstream_path, checkpoint, action_id, *, before_delivery=False):
    def matches(params):
        return (params.get("labels") or {}).get("hos-action") == action_id

    return native_effect_fault(endpoint, upstream_path, checkpoint, "terminal.run", matches,
                               before_delivery=before_delivery)
