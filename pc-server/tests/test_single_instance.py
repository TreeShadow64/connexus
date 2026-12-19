import subprocess
import sys
import textwrap
import time
import unittest
import uuid
from pathlib import Path

PC = Path(__file__).resolve().parent.parent


class SingleInstanceTest(unittest.TestCase):
    def test_seconda_copia_non_parte_e_richiama_la_prima(self):
        name = "test-" + uuid.uuid4().hex[:8]
        first = subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(f"""
                import sys, time
                sys.path.insert(0, r"{PC}")
                from core import single_instance
                assert single_instance.acquire("{name}")
                shown = []
                single_instance.watch("{name}", lambda: shown.append(1))
                print("pronta", flush=True)
                t = time.time()
                while time.time() - t < 8 and not shown:
                    time.sleep(0.05)
                print("richiamata" if shown else "NON richiamata", flush=True)
            """)],
            stdout=subprocess.PIPE, text=True, cwd=str(PC))
        try:
            self.assertEqual(first.stdout.readline().strip(), "pronta")
            second = subprocess.run(
                [sys.executable, "-c", textwrap.dedent(f"""
                    import sys
                    sys.path.insert(0, r"{PC}")
                    from core import single_instance
                    ok = single_instance.acquire("{name}")
                    if not ok:
                        single_instance.signal_existing("{name}")
                    print("seconda_copia_bloccata" if not ok else "SECONDA_PARTITA")
                """)],
                capture_output=True, text=True, cwd=str(PC), timeout=20)
            self.assertIn("seconda_copia_bloccata", second.stdout)
            self.assertEqual(first.stdout.readline().strip(), "richiamata")
        finally:
            first.kill()

    def test_dopo_la_chiusura_la_copia_puo_ripartire(self):
        name = "test-" + uuid.uuid4().hex[:8]
        code = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, r"{PC}")
            from core import single_instance
            print(single_instance.acquire("{name}"))
        """)
        run = lambda: subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                     cwd=str(PC), timeout=20).stdout.strip()
        self.assertEqual(run(), "True")
        time.sleep(0.3)
        self.assertEqual(run(), "True")      # la prima e' finita: il sistema ha liberato il mutex da solo


if __name__ == "__main__":
    unittest.main()
