"""Снимает кадры с камеры A1 (порт 6000) до конца печати и собирает таймлапс.

python camrec.py <каталог> [--once] [--every 2] — кадры в <каталог>/f_00001.jpg, видео <каталог>/print.mp4.
"""
import json, socket, ssl, struct, subprocess, sys, time, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import printer

def frames(cfg):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    s = ctx.wrap_socket(socket.create_connection((cfg["host"], 6000), timeout=15))
    s.sendall(struct.pack("<IIII", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0") + cfg["code"].encode().ljust(32, b"\0"))
    def read(n):
        b = b""
        while len(b) < n:
            c = s.recv(n - len(b))
            if not c:
                raise ConnectionError("камера закрыла связь")
            b += c
        return b
    while True:
        size = struct.unpack("<I", read(16)[:4])[0]
        yield read(size)

def shared():
    """Кадры через интегратор (GET /cam.jpg): камера A1 пускает только два соединения,
    поэтому, пока a1.service жив, к ней ходит он один, а все смотрящие — к нему."""
    seen = None
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8814/cam.jpg", timeout=20) as r:
                at, jpg = r.headers.get("X-Frame-At"), r.read()
        except OSError as e:
            raise ConnectionError(f"интегратор: {e}")
        if at != seen:
            seen = at
            yield jpg
        else:
            time.sleep(0.5)


def server_up():
    try:
        return urllib.request.urlopen("http://127.0.0.1:8814/healthz", timeout=3).status == 200
    except OSError:
        return False


def state():
    try:
        return json.load(urllib.request.urlopen("http://127.0.0.1:8814/status", timeout=10)).get("state", "")
    except Exception:
        return ""

def main():
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    once = "--once" in sys.argv
    every = float(sys.argv[sys.argv.index("--every") + 1]) if "--every" in sys.argv else 2.0
    cfg, n, last, seen_run, done_at = printer.config(), 0, 0.0, False, None
    while True:
        try:
            for jpg in (shared() if server_up() else frames(cfg)):
                now = time.time()
                if now - last < every:
                    continue
                last, n = now, n + 1
                (out / f"f_{n:05d}.jpg").write_bytes(jpg)
                if once:
                    return
                st = state()
                seen_run |= st in ("RUNNING", "PREPARE")
                if seen_run and st in ("FINISH", "FAILED", "IDLE") and done_at is None:
                    done_at = now
                if done_at and now - done_at > 8:  # пару секунд готового человечка в конце
                    raise StopIteration
        except StopIteration:
            break
        except (OSError, ConnectionError) as e:
            print("камера:", e, flush=True); time.sleep(3)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", "24", "-i", str(out / "f_%05d.jpg"),
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", str(out / "print.mp4")], check=True)
    print("готово", n, "кадров", flush=True)

if __name__ == "__main__":
    main()
