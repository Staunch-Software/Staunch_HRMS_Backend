"""Exercise a built same-origin React frontend over loopback TLS with disposable data."""
import datetime
import ipaddress
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from .recruitment_recovery import test_url
from .recruitment_sinks import Mailbox, Scanner, enable_mailbox, local_service


@contextmanager
def serve(app, settings):
    index = Path(settings.RECRUITMENT_WEB_INDEX).resolve()
    if not index.is_file():
        raise SystemExit("Build the React app with REACT_APP_API_BASE_URL=/api/v1 first.")
    app.mount("/static", StaticFiles(directory=index.parent / "static"))
    app.add_api_route("/prejoin", lambda: FileResponse(index), methods=["GET"])
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=2))
            .not_valid_after(now + datetime.timedelta(hours=1)).add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        pem = serialization.Encoding.PEM
        private, public = Path(tmp) / "key.pem", Path(tmp) / "cert.pem"
        private.write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        public.write_bytes(cert.public_bytes(pem))
        sock.bind(("127.0.0.1", 0))
        settings.APP_BASE_URL = f"https://127.0.0.1:{sock.getsockname()[1]}"
        config = uvicorn.Config(app, ssl_keyfile=str(private), ssl_certfile=str(public),
                                access_log=False, log_level="error", proxy_headers=False, lifespan="off")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            yield settings.APP_BASE_URL, public
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def measure(origin, cert):
    import ssl
    with httpx.Client(verify=ssl.create_default_context(cafile=str(cert)), trust_env=False,
                      base_url=origin, timeout=15) as client:
        def read(i):
            path = "/api/v1/public/careers/alpha/jobs" + ("/qa-engineer" if i % 2 else "")
            start = time.perf_counter()
            response = client.get(path)
            response.raise_for_status()
            assert response.json()["items"][0]["title"] == "QA Engineer"
            return (time.perf_counter() - start) * 1000
        read(0)
        start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=8) as pool:
            times = sorted(pool.map(read, range(200)))
        print(f"200 successful job reads at concurrency 8 in {time.perf_counter()-start:.2f} s. "
              f"p50 {times[99]:.1f}, p95 {times[189]:.1f}, p99 {times[197]:.1f} ms.")


def main():
    url = test_url()
    from app.core.config import settings
    from app.core.db import SessionLocal
    from app.main import app
    from app.models.user import AdminUser
    from app.recruitment.records import Prejoin
    from app.services.email.outbox import send_pending
    from .leave_helpers import make_user, bearer, token_for
    from .test_recruitment_flow import company, complete_interviews, accept_offer

    with (SessionLocal() as db, TestClient(app) as client, local_service(Scanner) as scanner,
          local_service(Mailbox) as smtp, serve(app, settings) as (origin, cert)):
        if db.get_bind().url != url or db.query(AdminUser).filter_by(username="tester.hr").count():
            raise SystemExit("Use a fresh local test database.")
        settings.RECRUITMENT_CLAMD_HOST, settings.RECRUITMENT_CLAMD_PORT = scanner.server_address
        enable_mailbox(db, smtp)
        admin = make_user(db, "tester.hr", role="HR")
        db.commit()
        client.headers.update(bearer(token_for(client, admin.username)))
        org = company.__wrapped__(client, db, admin)
        measure(origin, cert)
        command = ["node", str(Path(__file__).with_suffix(".cjs")), origin]
        subprocess.run(command + ["apply"], stdin=subprocess.DEVNULL, timeout=60, check=True)
        assert scanner.messages == [b"%PDF-1.5 synthetic"]
        assert send_pending(db)["sent"] >= 1
        assert any(m["Subject"] == "Application received" for m in smtp.messages)
        print("Desktop search, mobile application, upload and receipt passed.")
        complete_interviews(org, client, db)
        accept_offer(org, client, before_accept=lambda: send_pending(db))
        assert any(a.get_payload(decode=True).startswith(b"%PDF") for m in smtp.messages for a in m.iter_attachments())
        send_pending(db)
        def body(subject):
            return next(m.get_body(preferencelist=("plain",)).get_content() for m in reversed(smtp.messages)
                        if m["Subject"] == subject)
        token = body("Complete your pre-joining details").split("#")[1].strip()
        with subprocess.Popen(command + ["prejoin"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                print(token, file=child.stdin, flush=True)
                assert child.stdout.readline().strip() == "OTP"
                assert send_pending(db)["sent"] >= 1
                code = re.search(r"\d{6}", body("Pre-joining verification")).group()
                output, _ = child.communicate(code + "\n", timeout=45)
                assert child.returncode == 0 and "OK" in output
            finally:
                if child.poll() is None:
                    child.kill()
        db.expire_all()
        row = db.query(Prejoin).one()
        assert not row.session_hash and "Browser draft" in row.draft
        print("Offer PDF, mobile OTP, draft persistence and logout passed.")


if __name__ == "__main__":
    main()
