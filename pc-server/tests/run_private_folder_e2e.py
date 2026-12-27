"""Esecuzione manuale del test Android end-to-end della cartella privata."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from files import private_folder  # noqa: E402
from files.private_folder import PrivateFolder  # noqa: E402


def main():
    repo = Path(__file__).resolve().parents[2]
    android = repo / "android-client"
    config = android / "app" / "build" / "pf-e2e.json"
    server = None
    temp = tempfile.TemporaryDirectory(prefix="connexus-pf-e2e-")
    try:
        root = Path(temp.name) / "shared"; root.mkdir()
        (root / "ciao.txt").write_text("ciao dal PC", encoding="utf-8")
        (root / "foto").mkdir()
        from PIL import Image
        Image.new("RGB", (640, 480), "green").save(root / "foto.png")
        Image.new("RGB", (64, 64), "blue").save(root / "foto" / "copertina.png")
        # identita' e stato del server di prova restano nella cartella temporanea
        private_folder.app_dir = lambda: Path(temp.name) / "app"
        server = PrivateFolder(port=0)
        server.set_folder(str(root)); server.start(); server.open_pairing()
        key = ec.generate_private_key(ec.SECP256R1())
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Telefono E2E")])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now).not_valid_after(now + __import__("datetime").timedelta(days=2)).sign(key, hashes.SHA256()))
        p12 = Path(temp.name) / "phone.p12"
        p12.write_bytes(pkcs12.serialize_key_and_certificates(b"telefono", key, cert, None,
                         serialization.BestAvailableEncryption(b"test")))
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"host": "127.0.0.1", "port": server.port, "fp": server.fingerprint,
                                      "secret": server.secret, "p12": str(p12.resolve())}), encoding="utf-8")
        result = subprocess.run([str(android / "gradlew.bat"), "testReleaseUnitTest", "--tests",
                                 "com.hubpc.client.PrivateFolderE2ETest", "--rerun", "--console=plain"], cwd=android)
        print(f"Esito Gradle: {result.returncode}", flush=True)
        uploaded = root / "dal-telefono.txt"
        if uploaded.exists() and uploaded.read_text(encoding="utf-8") == "ciao dal telefono":
            print("Upload dal telefono verificato.", flush=True)
        else:
            print("Upload dal telefono non trovato o contenuto errato.", flush=True)
        return result.returncode
    finally:
        if server and server.server:
            server.server.shutdown(); server.server.server_close()
        try: config.unlink()
        except OSError: pass
        temp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
