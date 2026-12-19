"""Loopback-only protocol fixtures. No external mail or scanning service is used."""
import socketserver
import struct
import threading
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser


@contextmanager
def local_service(handler):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = True
        server.messages, server.reject = [], False
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)


class Scanner(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        if self.rfile.read(10) != b"zINSTREAM\0":
            return
        data = bytearray()
        while True:
            length, = struct.unpack(">I", self.rfile.read(4))
            if not length:
                break
            data.extend(self.rfile.read(length))
        self.server.messages.append(bytes(data))
        if data.endswith(b"truncated"):
            self.wfile.write(b"stream: OK")
        elif data.endswith(b"blocked"):
            self.wfile.write(b"stream: Synthetic.Test FOUND\0")
        elif self.server.reject:
            self.wfile.write(b"stream: unavailable ERROR\0")
        else:
            self.wfile.write(b"stream: OK\0")
            self.rfile.read(1)


class Mailbox(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        self.wfile.write(b"220 test.invalid\r\n")
        while line := self.rfile.readline():
            verb = line.split()[0].upper()
            if verb == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            if verb == b"DATA":
                self.wfile.write(b"354 send\r\n")
                body = bytearray()
                while part := self.rfile.readline():
                    if part == b".\r\n":
                        break
                    body.extend(part[1:] if part.startswith(b"..") else part)
                if self.server.reject:
                    self.wfile.write(b"451 temporarily unavailable\r\n")
                    continue
                self.server.messages.append(BytesParser(policy=policy.default).parsebytes(body))
            self.wfile.write(b"250 OK\r\n")


def enable_mailbox(db, server):
    from app.services.email.settings import ensure_email_settings
    row = ensure_email_settings(db)
    row.host, row.port = server.server_address
    row.enabled, row.security, row.from_address = True, "NONE", "hr@example.invalid"
    row.username = row.password = None
    db.commit()
