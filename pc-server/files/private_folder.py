"""Server HTTPS isolato per la cartella privata abbinata a un telefono."""
import base64
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from core.paths import app_dir
from files import thumbnails

log = logging.getLogger("hub-server")
PORT = 8775
MAX_BODY = 16 * 1024
WINDOW_SECONDS = 120
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class PrivateFolder:
    def __init__(self, port=PORT):
        self.port = port
        self.root_dir = Path(app_dir())
        self.state_path = self.root_dir / "private_folder.json"
        self.cert_path = self.root_dir / "private_cert.pem"
        self.key_path = self.root_dir / "private_key.pem"
        self.lock = threading.RLock()
        self.state = self._load_state()
        self.secret = ""
        self.deadline = 0.0
        self.attempts = 0
        self.pair_generation = 0
        self._ensure_identity()
        self.server = None

    def _load_state(self):
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return {"folder": str(data.get("folder", "")), "phone_cert": str(data.get("phone_cert", "")),
                    "phone_name": str(data.get("phone_name", ""))}
        except (OSError, ValueError, TypeError):
            return {"folder": "", "phone_cert": "", "phone_name": ""}

    def _save(self):
        self.root_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".private-", dir=self.root_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        finally:
            try: os.unlink(tmp)
            except OSError: pass

    def _ensure_identity(self):
        if self.cert_path.exists() or self.key_path.exists():
            if self.cert_path.exists() and self.key_path.exists(): return
            raise RuntimeError("Identita' TLS incompleta; i file esistenti non vengono rigenerati")
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        import datetime
        self.root_dir.mkdir(parents=True, exist_ok=True)
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Connexus PC")])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(minutes=1))
                .not_valid_after(now+datetime.timedelta(days=3650)).sign(key, hashes.SHA256()))
        self.key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    @property
    def fingerprint(self):
        from cryptography import x509
        cert = x509.load_pem_x509_certificate(self.cert_path.read_bytes())
        return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()

    def open_pairing(self):
        with self.lock:
            self.secret = secrets.token_urlsafe(32)
            self.deadline = time.monotonic() + WINDOW_SECONDS
            self.attempts = 0
            from core import pairing
            from urllib.parse import urlencode
            hosts = [pairing.lan_ip()]
            remote = pairing.remote_ip()
            if remote: hosts.append(remote)
            params = "&".join("h=" + __import__("urllib.parse", fromlist=["quote"]).quote(h) for h in hosts)
            payload = f"connexus://private?{params}&p={self.port}&fp={self.fingerprint}&s={self.secret}"
            import segno
            return segno.make(payload, error="m").svg_inline(scale=6, border=3, dark="#000000", light="#ffffff", omitsize=True)

    def set_folder(self, folder):
        path = Path(folder)
        if not path.is_dir(): raise ValueError("La cartella scelta non esiste")
        path = path.resolve()
        if path.parent == path: raise ValueError("Non puoi condividere la radice di un disco")
        own = self.root_dir.resolve()
        if path == own or path in own.parents or own in path.parents: raise ValueError("La cartella non può sovrapporsi ai dati di Connexus")
        with self.lock:
            self.state["folder"] = str(path)
            self._save()

    def unpair(self):
        with self.lock:
            self.state["phone_cert"] = ""
            self.state["phone_name"] = ""
            self._save()

    def clear_folder(self):
        with self.lock:
            self.state["folder"] = ""
            self._save()

    def status(self):
        with self.lock:
            return {"ok": True, "folder": self.state["folder"], "phone_name": self.state["phone_name"],
                    "paired": bool(self.state["phone_cert"]), "pair_generation": self.pair_generation}

    def _context(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(self.cert_path), str(self.key_path))
        ctx.verify_mode = ssl.CERT_OPTIONAL
        with self.lock: phone_cert = self.state["phone_cert"]
        if phone_cert: ctx.load_verify_locations(cadata=phone_cert)
        return ctx

    def start(self):
        owner = self
        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
            def handle_error(self, request, client_address):
                log.info("Cartella privata: collegamento chiuso dall'altra parte")
            def process_request_thread(self, request, client_address):
                try:
                    request.settimeout(30)
                    conn = owner._context().wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                    conn.do_handshake()
                except (OSError, ssl.SSLError) as exc:
                    log.info("Cartella privata: handshake TLS fallito (%s)", type(exc).__name__)
                    self.shutdown_request(request)
                    return
                super().process_request_thread(conn, client_address)
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, fmt, *args): pass
            def reply(self, status, data):
                body = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(status); self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def denied(self): self.reply(403, {"ok": False, "error": "Telefono non abbinato"})
            def authorized(self):
                cert = self.connection.getpeercert(binary_form=True)
                with owner.lock: expected = owner.state["phone_cert"]
                return bool(cert and expected and hmac.compare_digest(hashlib.sha256(cert).hexdigest(), owner._phone_fp(expected)))
            def do_POST(self):
                self.close_connection = True
                if urlparse(self.path).path != "/pair":
                    if not self.authorized(): return self.denied()
                    return self.reply(404, {"ok": False, "error": "Non trovato"})
                length = self.headers.get("Content-Length")
                try:
                    if length is None or int(length) > MAX_BODY or int(length) < 0: raise ValueError()
                    data = json.loads(self.rfile.read(int(length)))
                    from cryptography import x509
                    der = base64.b64decode(data["cert"], validate=True)
                    cert = x509.load_der_x509_certificate(der)
                    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
                except Exception: return owner._bad_pair(self)
                with owner.lock:
                    valid = owner.secret and time.monotonic() < owner.deadline and hmac.compare_digest(str(data.get("secret", "")).encode(), owner.secret.encode())
                    if not valid:
                        owner.attempts += 1
                        if owner.attempts >= 5: owner.secret = ""
                        return self.reply(403, {"ok": False, "error": "Finestra chiusa o segreto non valido"})
                    owner.state["phone_cert"] = pem; owner.state["phone_name"] = str(data.get("name", "Telefono"))[:100]
                    owner.pair_generation += 1
                    owner.secret = ""; owner._save()
                    log.info("Cartella privata: abbinato il telefono '%s'", owner.state["phone_name"])
                self.reply(200, {"ok": True, "pc": __import__("platform").node() or "PC"})
            def do_GET(self):
                if not self.authorized(): return self.denied()
                parsed = urlparse(self.path); query = parse_qs(parsed.query); rel = query.get("path", [""])[0]
                try: target = owner._resolve(rel)
                except FileNotFoundError: return self.reply(409, {"ok": False, "error": "Nessuna cartella scelta sul PC"})
                except ValueError: return self.reply(400, {"ok": False, "error": "Percorso non valido"})
                if not target.exists(): return self.reply(404, {"ok": False, "error": "Elemento non trovato"})
                if parsed.path == "/list" and target.is_dir():
                    return self.reply(200, {"ok": True, "entries": owner.listing(rel)})
                if parsed.path == "/thumb":
                    size = query.get("size", ["256"])[0]
                    data = owner.thumbnail(rel, int(size) if size.isdigit() else 256)
                    if data is None: return self.reply(404, {"ok": False, "error": "Nessuna anteprima"})
                    self.send_response(200); self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(data))); self.end_headers()
                    self.wfile.write(data)
                    return
                if parsed.path == "/file" and target.is_file():
                    return self.send_file(target)
                self.reply(404, {"ok": False, "error": "Elemento non trovato"})
            def send_file(self, target):
                """File intero o un pezzo (Range): senza i pezzi un video non si puo' scorrere."""
                size = target.stat().st_size
                start, end, status = 0, size - 1, 200
                wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
                if wanted and (wanted[1] or wanted[2]):
                    status = 206
                    if wanted[1]:
                        start = int(wanted[1])
                        if wanted[2]: end = min(int(wanted[2]), size - 1)
                    else:
                        start = max(0, size - int(wanted[2]))
                    if start > end or start >= size:
                        self.send_response(416); self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0"); self.end_headers()
                        return
                self.send_response(status)
                self.send_header("Accept-Ranges", "bytes")
                if status == 206: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(end - start + 1)); self.end_headers()
                self.connection.settimeout(600)     # un video in pausa smette di leggere per un bel po'
                try:
                    with target.open("rb") as f:
                        f.seek(start)
                        left = end - start + 1
                        while left > 0 and (block := f.read(min(65536, left))):
                            self.wfile.write(block); left -= len(block)
                finally:
                    self.connection.settimeout(30)
            def do_PUT(self):
                if not self.authorized(): self.close_connection = True; return self.denied()
                length = self.headers.get("Content-Length")
                parsed = urlparse(self.path); rel = parse_qs(parsed.query).get("path", [""])[0]
                try:
                    if length is None or int(length) < 0: raise ValueError()
                    target = owner._resolve(rel, allow_missing=True)
                    if parsed.path != "/file" or not rel or target.is_dir() and not target.name: raise ValueError()
                    if not target.parent.is_dir() or target == Path(owner.state["folder"]).resolve(): raise ValueError()
                except FileNotFoundError:
                    self.close_connection = True
                    return self.reply(409, {"ok": False, "error": "Nessuna cartella scelta sul PC"})
                except (ValueError, OSError): self.close_connection = True; return self.reply(400, {"ok": False, "error": "Percorso non valido"})
                try:
                    fd, tmp = tempfile.mkstemp(prefix=".private-upload-", dir=target.parent)
                    with os.fdopen(fd, "wb") as f:
                        remaining = int(length)
                        while remaining:
                            block = self.rfile.read(min(65536, remaining))
                            if not block: raise ConnectionError("Upload interrotto")
                            f.write(block); remaining -= len(block)
                    name = target.name; dest = target
                    index = 0
                    while True:
                        try:
                            os.rename(tmp, dest); break
                        except FileExistsError:
                            index += 1
                            p = Path(name); dest = target.with_name(f"{p.stem} ({index}){p.suffix}")
                    self.reply(200, {"ok": True, "name": dest.name})
                except Exception:
                    try: os.unlink(tmp)
                    except (OSError, UnboundLocalError): pass
                    self.close_connection = True
                    return
        self.server = Server(("0.0.0.0", self.port), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    @staticmethod
    def _bad_pair(handler):
        handler.reply(400, {"ok": False, "error": "Richiesta di abbinamento non valida"})

    @staticmethod
    def _phone_fp(pem):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        return hashlib.sha256(x509.load_pem_x509_certificate(pem.encode()).public_bytes(serialization.Encoding.DER)).hexdigest()

    @staticmethod
    def _bad_name(name):
        return not name or name in (".", "..") or any(c in name for c in '<>:"/\\|?*\x00') or name.rstrip(" .") != name or name.split(".", 1)[0].upper() in _RESERVED

    def listing(self, rel=""):
        """Contenuto di una sottocartella (cartelle prima), senza le voci che puntano fuori."""
        target = self._resolve(rel)
        root = Path(self.state["folder"]).resolve()
        entries = []
        for child in target.iterdir():
            try:
                child.resolve().relative_to(root)
                if self._bad_name(child.name) or child.name.startswith(".private-upload-"): continue
                st = child.stat()
                entries.append({"name": child.name, "dir": child.is_dir(), "size": st.st_size, "mtime": int(st.st_mtime)})
            except (OSError, ValueError): continue
        entries.sort(key=lambda e: (not e["dir"], e["name"].casefold()))
        return entries

    def thumbnail(self, rel, size=256):
        """Miniatura di un file; per una cartella la copertina dell'album (la foto o il video piu' recente)."""
        target = self._resolve(rel)
        if target.is_dir():
            target = self._cover(target, 2)
        return thumbnails.thumbnail(target, size) if target and target.is_file() else None

    def _cover(self, folder, depth):
        root = Path(self.state["folder"]).resolve()
        media, subfolders = [], []
        try:
            for child in folder.iterdir():
                try:
                    child.resolve().relative_to(root)
                    if self._bad_name(child.name): continue
                    if child.is_dir(): subfolders.append(child)
                    elif child.suffix.lower() in thumbnails.IMAGES | thumbnails.VIDEOS:
                        media.append((child.stat().st_mtime, child))
                except (OSError, ValueError): continue
        except OSError:
            return None
        if media:
            return max(media, key=lambda item: item[0])[1]
        if depth:
            for child in sorted(subfolders)[:8]:
                if found := self._cover(child, depth - 1): return found
        return None

    def _resolve(self, rel, allow_missing=False):
        root = Path(self.state["folder"])
        if not self.state["folder"] or not root.is_dir(): raise FileNotFoundError()
        if not rel: return root.resolve()
        if "\x00" in rel or ":" in rel or Path(rel).is_absolute() or rel.startswith(("/", "\\")): raise ValueError()
        parts = rel.replace("\\", "/").split("/")
        if any(p == ".." or self._bad_name(p) for p in parts): raise ValueError()
        target = root.joinpath(*parts).resolve(strict=False)
        target.relative_to(root.resolve())
        return target
