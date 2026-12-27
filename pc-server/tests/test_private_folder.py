import base64
import http.client
import json
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from files.private_folder import PrivateFolder
from core.dashboard_server import _valid_local_request


def client_identity(name):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
            .not_valid_after(__import__("datetime").datetime.now(__import__("datetime").timezone.utc) + __import__("datetime").timedelta(days=2))
            .sign(key, hashes.SHA256()))
    return key, cert


class PrivateFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.base = Path(self.tmp.name)
        self.shared = self.base / "shared"; self.shared.mkdir()
        (self.shared / "ciao.txt").write_text("ciao")
        self.patch = patch("files.private_folder.app_dir", return_value=self.base / "app")
        self.patch.start()
        self.app = PrivateFolder(port=0); self.app.set_folder(str(self.shared)); self.app.start()
        self.thread = threading.Thread(target=lambda: self.app.server.serve_forever(), daemon=True)
        # start() owns its serve_forever thread; retained for cleanup compatibility.
        self.ctx = ssl._create_unverified_context()
        self.key1, self.cert1 = client_identity("telefono uno")

    def tearDown(self):
        self.app.server.shutdown(); self.app.server.server_close(); self.patch.stop(); self.tmp.cleanup()

    def request(self, method, path, body=None, cert=None, key=None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.app.port, context=self.ctx, timeout=4)
        if cert:
            # client cert needs temporary PEM files for stdlib SSLContext
            certfile = self.base / "client.pem"; keyfile = self.base / "key.pem"
            certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            keyfile.write_bytes((key or self.key1).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            ctx = ssl._create_unverified_context(); ctx.load_cert_chain(certfile, keyfile)
            conn = http.client.HTTPSConnection("127.0.0.1", self.app.port, context=ctx, timeout=4)
        conn.request(method, path, body=body, headers={"Content-Type": "application/json"} if isinstance(body, bytes) else {})
        res = conn.getresponse(); data = res.read(); conn.close()
        return res.status, data

    def pair(self, secret, name="Phone", cert=None):
        cert = cert or self.cert1
        data = json.dumps({"secret": secret, "name": name, "cert": base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode()}).encode()
        return self.request("POST", "/pair", data)

    def test_pair_secret_reuse_expiry_and_replacement(self):
        self.app.open_pairing(); secret = self.app.secret
        self.assertEqual(self.pair("sbagliato")[0], 403)
        self.assertEqual(self.pair(secret)[0], 200)
        self.assertEqual(self.pair(secret)[0], 403)
        key2, cert2 = client_identity("telefono due"); self.app.open_pairing()
        self.assertEqual(self.pair(self.app.secret, "Due", cert2)[0], 200)
        self.assertEqual(self.request("GET", "/list", cert=cert2, key=key2)[0], 200)
        self.app.open_pairing(); self.app.deadline = 0
        self.assertEqual(self.pair(self.app.secret)[0], 403)
        self.app.unpair(); self.assertFalse(self.app.status()["paired"])

    def test_routes_and_path_checks(self):
        self.app.open_pairing(); self.pair(self.app.secret)
        self.assertEqual(self.request("GET", "/list")[0], 403)
        status, data = self.request("GET", "/list", cert=self.cert1)
        self.assertEqual(status, 200); self.assertEqual(json.loads(data)["entries"][0]["name"], "ciao.txt")
        self.assertEqual(self.request("GET", "/file?path=ciao.txt", cert=self.cert1)[1], b"ciao")
        self.assertEqual(self.request("PUT", "/file?path=ciao.txt", b"nuovo", cert=self.cert1)[0], 200)
        self.assertEqual((self.shared / "ciao (1).txt").read_text(), "nuovo")
        for value in ("..", "../x", "C:/x", "%2e%2e", "/etc/passwd"):
            self.assertIn(self.request("GET", "/list?path=" + value, cert=self.cert1)[0], (400, 404))

    def test_upload_resta_dentro_la_cartella(self):
        self.app.open_pairing(); self.pair(self.app.secret)
        before = sorted(p.name for p in self.base.iterdir())
        for value in ("", "..%2Ffuori.txt", "sotto%2F..%2F..%2Ffuori.txt", "nonesiste%2Ffile.txt"):
            self.assertEqual(self.request("PUT", "/file?path=" + value, b"x", cert=self.cert1)[0], 400, value)
        self.assertEqual([n for n in sorted(p.name for p in self.base.iterdir()) if n != "client.pem" and n != "key.pem"], before)
        self.assertEqual(sorted(p.name for p in self.shared.iterdir()), ["ciao.txt"])

    def test_un_altro_telefono_non_entra(self):
        self.app.open_pairing(); self.pair(self.app.secret)
        other_key, other_cert = client_identity("estraneo")
        try:
            status, _ = self.request("GET", "/list", cert=other_cert, key=other_key)
        except (OSError, http.client.HTTPException):
            return  # rifiutato gia' durante il collegamento cifrato
        self.assertEqual(status, 403)

    def test_il_codice_qr_si_ridimensiona_senza_tagli(self):
        svg = self.app.open_pairing()
        self.assertIn("viewBox=", svg)
        self.assertNotRegex(svg.split(">", 1)[0], r'\swidth=')

    def test_dopo_un_riavvio_il_codice_compare_ancora(self):
        # processo nuovo con i certificati gia' esistenti, come alla seconda apertura del programma
        code = ("import sys; from pathlib import Path; from files import private_folder as p; "
                "p.app_dir = lambda: Path(sys.argv[1]); print(p.PrivateFolder(port=0).open_pairing()[:4])")
        done = subprocess.run([sys.executable, "-c", code, str(self.base / "app")], capture_output=True, text=True,
                              cwd=str(Path(__file__).resolve().parent.parent))
        self.assertEqual(done.stdout.strip(), "<svg", done.stderr[-800:])

    def test_miniature_di_foto_e_video(self):
        import io
        import av
        from PIL import Image
        Image.new("RGB", (800, 600), "red").save(self.shared / "foto.png")
        with av.open(str(self.shared / "clip.mp4"), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 320, 240, "yuv420p"
            for _ in range(30):
                for packet in stream.encode(av.VideoFrame.from_image(Image.new("RGB", (320, 240), "blue"))):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
        (self.shared / "rotto.jpg").write_bytes(b"non sono una foto")
        before = sorted(p.name for p in self.base.rglob("*"))
        self.app.open_pairing(); self.pair(self.app.secret)
        for name in ("foto.png", "clip.mp4"):
            status, data = self.request("GET", f"/thumb?path={name}&size=256", cert=self.cert1)
            self.assertEqual(status, 200, name)
            self.assertLessEqual(max(Image.open(io.BytesIO(data)).size), 256)
        big = self.request("GET", "/thumb?path=foto.png&size=99999", cert=self.cert1)[1]
        self.assertLessEqual(max(Image.open(io.BytesIO(big)).size), 256)
        for name, expected in (("ciao.txt", 404), ("rotto.jpg", 404), ("..%2Fsegreto.png", 400)):
            self.assertEqual(self.request("GET", "/thumb?path=" + name, cert=self.cert1)[0], expected, name)
        self.assertEqual(self.request("GET", "/thumb?path=foto.png")[0], 403)
        after = [n for n in sorted(p.name for p in self.base.rglob("*"))
                 if n not in ("client.pem", "key.pem", "private_folder.json")]
        self.assertEqual(after, [n for n in before if n != "private_folder.json"])   # nessuna miniatura su disco

    def test_la_dashboard_non_da_anteprime_ad_altri_siti(self):
        from PIL import Image
        from core import dashboard_server
        Image.new("RGB", (50, 50), "red").save(self.shared / "foto.png")
        with patch.object(dashboard_server, "DASHBOARD_PORT", 0), \
                patch.object(dashboard_server, "_valid_local_request", return_value=True):
            servers = []
            original = dashboard_server.ThreadingHTTPServer
            with patch.object(dashboard_server, "ThreadingHTTPServer",
                              side_effect=lambda *a: servers.append(original(*a)) or servers[-1]):
                dashboard_server.start(lambda: {}, lambda a, p: {}, private_provider=lambda: self.app)
            try:
                def get(path, site):
                    conn = http.client.HTTPConnection("127.0.0.1", servers[0].server_address[1], timeout=4)
                    conn.request("GET", path, headers={"Sec-Fetch-Site": site})
                    response = conn.getresponse(); response.read(); conn.close()
                    return response.status
                self.assertEqual(get("/private/thumb?path=foto.png", "same-origin"), 200)
                self.assertEqual(get("/private/list", "same-origin"), 200)
                self.assertEqual(get("/private/thumb?path=foto.png", "cross-site"), 403)
                self.assertEqual(get("/private/list", "same-site"), 403)
            finally:
                servers[0].shutdown(); servers[0].server_close()

    def test_pezzi_di_file_e_copertine_degli_album(self):
        import io
        from PIL import Image
        (self.shared / "video.mp4").write_bytes(bytes(range(256)) * 40)
        (self.shared / "album" / "dentro").mkdir(parents=True)
        Image.new("RGB", (300, 300), "red").save(self.shared / "album" / "dentro" / "a.png")
        (self.shared / "vuota").mkdir()
        self.app.open_pairing(); self.pair(self.app.secret)
        def get(path, rng=None):
            import ssl as tls
            certfile, keyfile = self.base / "client.pem", self.base / "key.pem"
            certfile.write_bytes(self.cert1.public_bytes(serialization.Encoding.PEM))
            keyfile.write_bytes(self.key1.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                        serialization.NoEncryption()))
            ctx = tls._create_unverified_context(); ctx.load_cert_chain(certfile, keyfile)
            conn = http.client.HTTPSConnection("127.0.0.1", self.app.port, context=ctx, timeout=4)
            conn.request("GET", path, headers={"Range": rng} if rng else {})
            res = conn.getresponse(); data = res.read(); conn.close()
            return res.status, data, res.getheader("Content-Range")
        whole = bytes(range(256)) * 40
        self.assertEqual(get("/file?path=video.mp4"), (200, whole, None))
        self.assertEqual(get("/file?path=video.mp4", "bytes=100-199"), (206, whole[100:200], "bytes 100-199/10240"))
        self.assertEqual(get("/file?path=video.mp4", "bytes=10000-"), (206, whole[10000:], "bytes 10000-10239/10240"))
        self.assertEqual(get("/file?path=video.mp4", "bytes=-16")[1], whole[-16:])
        self.assertEqual(get("/file?path=video.mp4", "bytes=20000-")[0], 416)
        status, data, _ = get("/thumb?path=album&size=256")
        self.assertEqual(status, 200); self.assertEqual(Image.open(io.BytesIO(data)).size, (256, 256))
        self.assertEqual(get("/thumb?path=vuota")[0], 404)

    def test_dashboard_host_origin(self):
        self.assertTrue(_valid_local_request("localhost:8771"))
        self.assertTrue(_valid_local_request("127.0.0.1:8771", "http://localhost:8771"))
        self.assertFalse(_valid_local_request("evil.example:8771"))
        self.assertFalse(_valid_local_request("localhost:8771", "https://localhost:8771"))


if __name__ == "__main__": unittest.main()
