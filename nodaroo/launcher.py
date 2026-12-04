"""Nodaroo python-generic container launcher.

Runs VLESS+REALITY (xray) and Hysteria2 on the single allocated port
(Pterodactyl SERVER_PORT, same number for TCP and UDP). Secrets are
generated inside the container on first boot and persisted to
/home/container/secrets.json -- nothing secret lives in this file or
in the repo. A stdin shell loop is kept for maintenance via the panel
console: type any shell command, its output is printed back.
"""
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
import io

HOME = "/home/container"
BINDIR = os.path.join(HOME, "bin")
os.makedirs(BINDIR, exist_ok=True)
PORT = int(os.environ.get("SERVER_PORT", "25906"))
HOST = "us5.nodaroo.fun"
SECRETS_FILE = os.path.join(HOME, "secrets.json")
XRAY_URL = "https://github.com/XTLS/Xray-core/releases/download/v26.11.9/Xray-linux-64.zip"
HY2_URL = "https://github.com/apernet/hysteria/releases/download/app/v2.14.0/hysteria-linux-amd64"


def log(*a):
    print("[launcher]", *a, flush=True)


def fetch(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    with open(dest, "wb") as f:
        f.write(data)
    log("downloaded", url, len(data), "bytes ->", dest)


def ensure_bins():
    xray = os.path.join(BINDIR, "xray")
    if not os.path.exists(xray):
        z = os.path.join(BINDIR, "xray.zip")
        fetch(XRAY_URL, z)
        with zipfile.ZipFile(z) as zf:
            zf.extract("xray", BINDIR)
        os.chmod(xray, 0o755)
        os.remove(z)
    else:
        log("xray already present")
    hy2 = os.path.join(BINDIR, "hysteria")
    if not os.path.exists(hy2):
        fetch(HY2_URL, hy2)
        os.chmod(hy2, 0o755)
    else:
        log("hysteria already present")
    return xray, hy2


def load_or_create_secrets(xray):
    if os.path.exists(SECRETS_FILE):
        with open(SECRETS_FILE) as f:
            s = json.load(f)
        log("secrets loaded from", SECRETS_FILE)
        return s
    out = subprocess.run([xray, "x25519"], capture_output=True, text=True, timeout=30)
    priv = pub = None
    for line in out.stdout.splitlines():
        if line.startswith("PrivateKey:"):
            priv = line.split(":", 1)[1].strip()
        if line.startswith("Password (PublicKey):"):
            pub = line.split(":", 1)[1].strip()
    if not priv or not pub:
        raise RuntimeError("xray x25519 failed: " + out.stdout + out.stderr)
    s = {
        "vless_uuid": str(uuid.uuid4()),
        "reality_priv": priv,
        "reality_pub": pub,
        "reality_sid": secrets.token_hex(4),
        "hy2_pass": "".join(secrets.choice(
            "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789")
            for _ in range(20)),
    }
    with open(SECRETS_FILE, "w") as f:
        json.dump(s, f)
    os.chmod(SECRETS_FILE, 0o600)
    log("secrets generated and saved")
    return s


def write_configs(s):
    xcfg = {
        "log": {"loglevel": "warning"},
        "inbounds": [{
            "port": PORT, "listen": "0.0.0.0", "protocol": "vless",
            "settings": {"clients": [{"id": s["vless_uuid"], "flow": ""}],
                         "decryption": "none"},
            "streamSettings": {
                "network": "tcp", "security": "reality",
                "realitySettings": {
                    "show": False, "dest": "apple.com:443", "xver": 0,
                    "serverNames": ["apple.com"],
                    "privateKey": s["reality_priv"],
                    "shortIds": [s["reality_sid"]],
                },
            },
            "sniffing": {"enabled": True, "destOverride": ["http", "tls"]},
        }],
        "outbounds": [{"protocol": "freedom", "tag": "direct"}],
    }
    with open(os.path.join(BINDIR, "xray.json"), "w") as f:
        json.dump(xcfg, f)
    hcfg = ("listen: :%d\n" % PORT) + (
        "tls:\n"
        "  cert: %s/cert.pem\n"
        "  key: %s/key.pem\n"
        "auth:\n"
        "  type: password\n"
        "  password: %s\n" % (BINDIR, BINDIR, s["hy2_pass"]))
    with open(os.path.join(BINDIR, "hy2.yaml"), "w") as f:
        f.write(hcfg)
    log("configs written")


def ensure_cert():
    cert = os.path.join(BINDIR, "cert.pem")
    key = os.path.join(BINDIR, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        log("tls cert already present")
        return True
    r = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048",
         "-keyout", key, "-out", cert, "-days", "3650", "-nodes",
         "-subj", "/CN=" + HOST],
        capture_output=True, text=True, timeout=120)
    if r.returncode == 0 and os.path.exists(cert):
        log("self-signed cert generated")
        return True
    log("openssl cert failed:", r.stderr[-500:])
    return False


def stream_output(proc, name):
    for line in proc.stdout:
        print("[%s]" % name, line, end="", flush=True)


children = {}


def start_proc(name, cmd):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
    children[name] = (cmd, p)
    threading.Thread(target=stream_output, args=(p, name), daemon=True).start()
    log("started", name, "pid", p.pid)
    return p


def watchdog():
    while True:
        time.sleep(10)
        for name, (cmd, p) in list(children.items()):
            if p.poll() is not None:
                log(name, "exited code", p.returncode, "- restarting")
                start_proc(name, cmd)


def shell_loop():
    log("shell ready: type commands, output comes back here")
    while True:
        try:
            line = sys.stdin.readline()
        except Exception:
            break
        if not line:
            log("stdin closed, staying alive")
            time.sleep(3600)
            continue
        line = line.strip()
        if not line:
            continue
        try:
            p = subprocess.run(line, shell=True, capture_output=True,
                               text=True, timeout=120)
            sys.stdout.write(p.stdout)
            sys.stdout.write(p.stderr)
            sys.stdout.flush()
        except Exception as e:
            print("[shell] error: %r" % (e,), flush=True)


def main():
    log("launcher starting, port", PORT)
    xray, hy2 = ensure_bins()
    s = load_or_create_secrets(xray)
    write_configs(s)
    cert_ok = ensure_cert()
    start_proc("xray", [xray, "-c", os.path.join(BINDIR, "xray.json")])
    if cert_ok:
        start_proc("hy2", [hy2, "server", "-c",
                            os.path.join(BINDIR, "hy2.yaml")])
    else:
        log("HY2 SKIPPED: no tls cert")
    time.sleep(3)
    vless = ("vless://%s@%s:%d?encryption=none&security=reality"
             "&sni=apple.com&fp=chrome&pbk=%s&sid=%s&type=tcp"
             "#nodaroo-vless" % (s["vless_uuid"], HOST, PORT,
                                 s["reality_pub"], s["reality_sid"]))
    print("[LINK-VLESS]", vless, flush=True)
    if cert_ok:
        hy2link = ("hysteria2://%s@%s:%d/?sni=%s&insecure=1#nodaroo-hy2"
                   % (s["hy2_pass"], HOST, PORT, HOST))
        print("[LINK-HY2]", hy2link, flush=True)
    threading.Thread(target=watchdog, daemon=True).start()
    shell_loop()


if __name__ == "__main__":
    main()
