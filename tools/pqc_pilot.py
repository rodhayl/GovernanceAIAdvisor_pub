#!/usr/bin/env python3
"""Opt-in, isolated Linux TLS pilot. Uses real Nginx, OpenSSL and the Server.

No installed service or system trust store is modified. Supply an Nginx linked
against OpenSSL >= 3.5 and that OpenSSL CLI. Results contain no session secrets.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
HYBRID = "X25519MLKEM768"


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def wait_port(number, process):
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError("QA process exited; inspect its local log")
        try:
            with socket.create_connection(("127.0.0.1", number), timeout=.2):
                return
        except OSError:
            time.sleep(.05)
    raise TimeoutError("QA listener did not start")


def run(nginx: Path, openssl: Path, output: Path):
    output.mkdir(parents=True, exist_ok=False)
    os.chmod(output, 0o700)
    app_port, edge_port, origin_port = port(), port(), port()
    password = secrets.token_urlsafe(24)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HOME": str(output / "home"), "PYTHONPATH": str(ROOT / "src") + os.pathsep + str(ROOT),
           "XDG_CONFIG_HOME": str(output / "config"), "XDG_STATE_HOME": str(output / "state"),
           "GOVAI_STATE_DIR": str(output / "state"), "GOVAI_SERVER_DB": str(output / "server.db"),
           "GOVAI_SERVER_HOST": "127.0.0.1", "GOVAI_SERVER_PORT": str(app_port),
           "GOVAI_COOKIE_SECURE": "1", "GOVAI_ADMIN_PASSWORD": password,
           "OPENSSL_CONF": os.devnull}

    def command(args):
        return subprocess.run(args, cwd=output, env=env, capture_output=True,
                              text=True, timeout=30, check=True)

    versions = {"openssl": command([str(openssl), "version"]).stdout.strip(),
                "nginx": command([str(nginx), "-V"]).stderr.strip()}
    assert HYBRID in command([str(openssl), "list", "-tls-groups"]).stdout
    command([str(openssl), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=Governance QA temporary CA", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-keyout", "ca.key", "-out", "ca.crt"])
    for name in ("edge", "origin"):
        hostname = name + ".governance.invalid"
        (output / (name + ".ext")).write_text(
            f"subjectAltName=DNS:{hostname}\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n")
        command([str(openssl), "req", "-new", "-newkey", "rsa:2048", "-nodes",
                 "-subj", f"/CN={hostname}", "-keyout", name + ".key", "-out", name + ".csr"])
        command([str(openssl), "x509", "-req", "-in", name + ".csr", "-CA", "ca.crt",
                 "-CAkey", "ca.key", "-CAcreateserial", "-days", "1", "-extfile", name + ".ext",
                 "-out", name + ".crt"])
    for key in output.glob("*.key"):
        key.chmod(0o600)

    app = proxy = None
    records = []
    app_log = (output / "app.log").open("w")
    proxy_log = (output / "proxy.log").open("w")

    def profile(groups, *, upstream_groups=None, upstream_name="origin.governance.invalid"):
        nonlocal proxy
        stop(proxy)
        # A separate TLS origin listener exposes the otherwise plaintext app hop.
        # Both listeners and the app bind only to ephemeral loopback ports.
        config = f'''worker_processes 1;
daemon off;
master_process off;
pid {output}/nginx.pid;
error_log {output}/nginx-error.log warn;
events {{ worker_connections 64; }}
http {{
    log_format tls '$server_port $ssl_protocol $ssl_curve $status';
    access_log {output}/tls.log tls;
    ssl_protocols TLSv1.3;
    ssl_ecdh_curve {groups};
    ssl_session_cache off;
    ssl_session_tickets off;
    server {{
        listen 127.0.0.1:{edge_port} ssl;
        ssl_certificate {output}/edge.crt;
        ssl_certificate_key {output}/edge.key;
        location ^~ /internal/ {{ deny all; }}
        location / {{
            proxy_pass https://127.0.0.1:{origin_port};
            proxy_ssl_protocols TLSv1.3;
            proxy_ssl_conf_command Groups {upstream_groups or groups};
            proxy_ssl_server_name on;
            proxy_ssl_name {upstream_name};
            proxy_ssl_verify on;
            proxy_ssl_trusted_certificate {output}/ca.crt;
            proxy_ssl_session_reuse off;
            proxy_set_header Host edge.governance.invalid;
            proxy_set_header X-Forwarded-Proto https;
        }}
    }}
    server {{
        listen 127.0.0.1:{origin_port} ssl;
        ssl_certificate {output}/origin.crt;
        ssl_certificate_key {output}/origin.key;
        location ^~ /internal/ {{ deny all; }}
        location / {{
            proxy_pass http://127.0.0.1:{app_port};
            proxy_set_header Host edge.governance.invalid;
            proxy_set_header X-Forwarded-Proto https;
        }}
    }}
}}
'''
        config_path = output / "nginx.conf"
        config_path.write_text(config)
        command([str(nginx), "-p", str(output), "-c", str(config_path), "-t"])
        proxy = subprocess.Popen([str(nginx), "-p", str(output), "-c", str(config_path)],
                                 cwd=output, env=env, stdout=proxy_log, stderr=proxy_log)
        wait_port(edge_port, proxy)

    def request(path="/health", *, groups=HYBRID, data=None, cookie="", hostname="edge.governance.invalid"):
        body = urllib.parse.urlencode(data).encode() if data is not None else b""
        method = "POST" if data is not None else "GET"
        wire = (f"{method} {path} HTTP/1.1\r\nHost: edge.governance.invalid\r\n"
                "Connection: close\r\nContent-Type: application/x-www-form-urlencoded\r\n"
                f"Content-Length: {len(body)}\r\n" + (f"Cookie: {cookie}\r\n" if cookie else "")
                + "\r\n").encode() + body
        result = subprocess.run([str(openssl), "s_client", "-connect", f"127.0.0.1:{edge_port}",
                                 "-servername", "edge.governance.invalid", "-verify_hostname", hostname,
                                 "-verify_return_error", "-CAfile", str(output / "ca.crt"),
                                 "-tls1_3", "-groups", groups, "-quiet", "-no_ticket"],
                                input=wire, capture_output=True, timeout=15, env=env)
        response = result.stdout.decode("utf-8", errors="replace")
        match = re.match(r"HTTP/1\.[01] (\d+)", response)
        return int(match[1]) if match else None, response, result.returncode

    def native_client():
        context = ssl.create_default_context(cafile=str(output / "ca.crt"))
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
        context.set_ecdh_curve("X25519")
        # Connect to loopback while retaining DNS hostname validation and SNI.
        with socket.create_connection(("127.0.0.1", edge_port), timeout=5) as raw:
            with context.wrap_socket(raw, server_hostname="edge.governance.invalid") as secure:
                secure.sendall(b"GET /health HTTP/1.1\r\nHost: edge.governance.invalid\r\nConnection: close\r\n\r\n")
                return secure.recv(4096)

    def assert_groups_since(offset, expected):
        lines = (output / "tls.log").read_text().splitlines()[offset:]
        for number, group in expected.items():
            negotiated = [line.split()[1:3] for line in lines if line.startswith(str(number) + " ")]
            assert negotiated and all(pair == ["TLSv1.3", group] for pair in negotiated), negotiated

    try:
        app = subprocess.Popen([sys.executable, "-m", "apps.server.main"], cwd=output,
                               env=env, stdout=app_log, stderr=app_log)
        wait_port(app_port, app)
        profile(HYBRID)
        assert request()[0] == 200
        assert request(groups="X25519")[0] is None
        try:
            native_client()
        except ssl.SSLError:
            pass
        else:
            raise AssertionError("native classic-only client accepted by mandatory profile")
        assert request(hostname="wrong.governance.invalid")[0] is None
        status, response, _ = request("/login", data={"email": "admin@local", "password": password})
        assert status in (302, 303)
        cookie = re.search(r"(?im)^Set-Cookie: ([^;\r\n]+)", response)[1]
        assert "; Secure" in response
        status, response, _ = request("/config", cookie=cookie)
        assert status == 200
        csrf = re.search(r'name="csrf" value="([^"]+)"', response)[1]
        assert request("/config", cookie=cookie, data={"csrf": csrf, "brand_name": "QA synthetic"})[0] == 303
        assert request("/config", cookie=cookie, data={"csrf": "invalid", "brand_name": "must-not-save"})[0] == 403
        assert "QA synthetic" in request("/config", cookie=cookie)[1]
        assert_groups_since(0, {edge_port: HYBRID, origin_port: HYBRID})
        records.append({"profile": "hybrid-required", "client_proxy": HYBRID,
                        "proxy_origin": HYBRID, "classic_client": "rejected",
                        "certificate_hostname": "verified", "authenticated_config_flow": "pass"})
        profile(HYBRID, upstream_groups="X25519")
        assert request()[0] == 502
        profile(HYBRID, upstream_name="wrong.governance.invalid")
        assert request()[0] == 502
        records.append({"origin_classic_only": "rejected", "origin_wrong_hostname": "rejected"})
        profile(HYBRID + ":X25519")
        offset = len((output / "tls.log").read_text().splitlines())
        assert request(groups="X25519")[0] == 200
        assert b"200" in native_client().split(b"\r\n", 1)[0]
        assert_groups_since(offset, {edge_port: "X25519", origin_port: HYBRID})
        assert request()[0] == 200
        records.append({"profile": "compatible", "classic_client": "accepted, not PQC",
                        "client_proxy": "X25519", "proxy_origin": HYBRID})
        profile("X25519")
        offset = len((output / "tls.log").read_text().splitlines())
        assert request(groups="X25519")[0] == 200
        assert b"200" in native_client().split(b"\r\n", 1)[0]
        assert request()[0] is None
        assert "QA synthetic" in request("/config", groups="X25519", cookie=cookie)[1]
        assert_groups_since(offset, {edge_port: "X25519", origin_port: "X25519"})
        records.append({"profile": "rollback-classic", "config_persisted": True, "group": "X25519"})
        evidence = {"versions": versions, "native_client_ssl": ssl.OPENSSL_VERSION, "results": records,
                    "scope": "QA loopback; fresh TLS connections; real Server and Nginx",
                    "not_migrated": ["origin terminator to app: loopback HTTP", "SaaS",
                                     "RSA certificates", "storage", "production"]}
        (output / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
        print("PASS hybrid-required / classic rejection / verified certificates / authenticated flow / rollback")
        print("Evidence:", output / "evidence.json")
    finally:
        stop(proxy)
        stop(app)
        proxy_log.close()
        app_log.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx", type=Path, required=True)
    parser.add_argument("--openssl", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    destination = args.output or Path(tempfile.mkdtemp(prefix="govai-pqc-")) / "run"
    run(args.nginx.resolve(strict=True), args.openssl.resolve(strict=True), destination.resolve())
