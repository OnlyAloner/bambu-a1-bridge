"""Интегратор с Bambu A1 Combo: нарезка STL и отправка на печать по локальной сети.

Только 127.0.0.1:8814 (A1_PORT) — снаружи не виден, им пользуются «Объём» и сессии.
  GET  /status            — принтер: связь, состояние, прогресс, катушки AMS lite
  POST /jobs              — {name, files:[STL], material, slot, support, send, by, source} → {id}
  GET  /jobs/<id>         — задание: queued → slicing → sliced → uploading → sent → printing → done
  GET  /jobs/<id>/file    — готовый .gcode.3mf
  POST /jobs/<id>/send    — отправить нарезанное (если принтер подключили позже)
  POST /control           — {cmd: pause|resume|stop}
  GET  /cam.jpg           — свежий кадр камеры (камеру держим, пока кадры спрашивают)
Без ~/.claude/a1.env только режет: файл готов, отправка ждёт подключения.
"""
import json
import os
import queue
import re
import secrets
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import printer
import slicer
from tools import camrec

ROOT = Path(__file__).resolve().parent
JOBS = Path(os.environ.get("A1_DATA") or ROOT / "data") / "jobs"
PORT = int(os.environ.get("A1_PORT", "8814"))
MATERIALS = ("PLA", "PETG", "TPU", "ABS")

lock = threading.RLock()
work: "queue.Queue[str]" = queue.Queue()
pr = printer.Printer()


def now() -> int:
    return int(time.time())


def jpath(jid: str) -> Path:
    return JOBS / jid / "job.json"


def load(jid: str) -> dict:
    return json.loads(jpath(jid).read_text())


def save(j: dict):
    j["updated"] = now()
    p = jpath(j["id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(j, ensure_ascii=False, indent=1))
    tmp.replace(p)


def update(jid: str, **kw) -> dict:
    with lock:
        j = load(jid)
        j.update(kw)
        save(j)
        return j


def pick_slot(material: str) -> int:
    """Катушка под материал: TPU — только внешняя, остальное — первая подходящая в AMS lite."""
    trays = pr.trays()
    if material == "TPU":
        return printer.EXTERNAL
    for t in trays:
        if t["slot"] != printer.EXTERNAL and t["type"].upper().startswith(material):
            return t["slot"]
    for t in trays:
        if t["type"].upper().startswith(material):
            return t["slot"]
    raise RuntimeError(f"в принтере нет катушки {material}: вставьте её в AMS lite или сзади")


def send(jid: str):
    j = load(jid)
    if not pr.configured:
        return update(jid, status="sliced", step="", note="Принтер ещё не подключён — файл готов, отправлю, когда подключим")
    if not pr.online:
        raise RuntimeError("принтер не на связи: включён ли он и в той же ли сети")
    if pr.busy():
        raise RuntimeError("принтер сейчас печатает другое")
    slot = j["slot"] if j.get("slot") is not None else pick_slot(j["material"])
    remote = f"io-{jid}.gcode.3mf"
    update(jid, status="uploading", step="Передаю файл на принтер", slot=slot, note="")
    pr.upload(Path(j["file"]), remote)
    pr.start_print(remote, j["name"], slot, int(j.get("plate") or 1))
    return update(jid, status="sent", step="", remote=remote, sent=now())


def worker():
    while True:
        jid = work.get()
        try:
            j = load(jid)
            if j["status"] in ("queued", "slicing"):
                update(jid, status="slicing", step="Нарезаю под A1", error="")
                sub = next((t["sub"] for t in pr.trays() if t["slot"] == j.get("slot")), "")
                res = slicer.slice_plate([Path(f) for f in j["files"]], JOBS / jid, j["material"], sub, j["support"])
                j = update(jid, status="sliced", step="", **res)
            if j["status"] == "sliced" and j.get("send"):
                send(jid)
        except Exception as e:  # noqa: BLE001 — в карточку задания
            traceback.print_exc()
            update(jid, status="error", step="", error=str(e)[:300])
        finally:
            work.task_done()


class Cam:
    """Одно соединение с камерой на всех смотрящих: кадр раз в ~2 с, пока его спрашивают."""
    IDLE = 30  # столько секунд без вопросов — и отпускаем камеру

    def __init__(self):
        self.jpg, self.at, self.asked, self.error = b"", 0.0, 0.0, ""
        self.running = False
        self.cv = threading.Condition()

    def frame(self, wait: float = 12.0) -> bytes:
        with self.cv:
            self.asked = time.time()
            if not self.running:
                self.running = True
                threading.Thread(target=self._run, daemon=True).start()
            if time.time() - self.at > 10:
                self.cv.wait_for(lambda: time.time() - self.at <= 10, timeout=wait)
            return self.jpg if time.time() - self.at <= 60 else b""

    def _run(self):
        try:
            while time.time() - self.asked < self.IDLE:
                try:
                    for jpg in camrec.frames(printer.config()):
                        with self.cv:
                            self.jpg, self.at, self.error = jpg, time.time(), ""
                            self.cv.notify_all()
                        if time.time() - self.asked >= self.IDLE:
                            break
                except Exception as e:  # noqa: BLE001 — принтер выключен, сеть, код
                    self.error = str(e)[:200]
                    time.sleep(3)
        finally:
            with self.cv:
                self.running = False


cam = Cam()


def live(j: dict) -> dict:
    """Для отправленного задания — что сейчас с ним на принтере."""
    if j["status"] in ("sent", "printing") and pr.online:
        st = pr.status()
        if st["job"] and st["job"] in (j.get("remote", ""), j["name"], j.get("remote", "").split(".")[0]):
            state = st["state"]
            if state in ("PREPARE", "RUNNING", "PAUSE"):
                j.update(status="printing", percent=st["percent"], remaining_min=st["remaining_min"],
                         paused=state == "PAUSE")
            # FINISH/FAILED сразу после отправки — ещё от прошлой печати: ждём, пока это задание пойдёт
            elif state == "FINISH" and j["status"] == "printing":
                j.update(status="done", percent=100)
            elif state == "FAILED" and j["status"] == "printing":
                j.update(status="failed", error=f"принтер остановил печать (код {st['print_error']})")
            with lock:
                save(j)
    return j


def create(data: dict) -> dict:
    files = [str(Path(f)) for f in data.get("files") or []]
    if not files or not all(f.endswith(".stl") and Path(f).is_file() for f in files):
        raise ValueError("нужны файлы STL")
    slot = data.get("slot")
    slot = None if slot in (None, "", "auto") else int(slot)
    material = str(data.get("material") or "").upper()
    if slot is not None and not material:
        material = next((t["type"].upper().split()[0] for t in pr.trays() if t["slot"] == slot), "PLA")
    material = next((m for m in MATERIALS if material.startswith(m)), "PLA")
    jid = secrets.token_hex(5)
    (JOBS / jid).mkdir(parents=True)
    j = {"id": jid, "name": str(data.get("name") or "io")[:60], "files": files, "material": material,
         "slot": slot, "support": "plate" if data.get("support") == "plate" else bool(data.get("support")), "send": bool(data.get("send", True)),
         "by": str(data.get("by", "")), "source": data.get("source") or {}, "status": "queued",
         "step": "В очереди", "error": "", "note": "", "created": now()}
    with lock:
        save(j)
    work.put(jid)
    return j


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self.json({"ok": True})
        if self.path == "/status":
            return self.json(pr.status())
        if self.path.split("?")[0] == "/cam.jpg":
            if not pr.configured:
                return self.json({"error": "принтер не подключён"}, 503)
            jpg = cam.frame()
            if not jpg:
                return self.json({"error": cam.error or "камера не ответила"}, 503)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.send_header("X-Frame-At", str(int(cam.at)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(jpg)
        m = re.fullmatch(r"/jobs/([a-f0-9]{10})(/file)?", self.path)
        if not m or not jpath(m.group(1)).exists():
            return self.json({"error": "нет такого"}, 404)
        j = live(load(m.group(1)))
        if not m.group(2):
            return self.json(j)
        f = Path(j.get("file") or "")
        if not f.is_file():
            return self.json({"error": "файла ещё нет"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.ms-package.3dmanufacturing-3dmodel+xml")
        self.send_header("Content-Length", str(f.stat().st_size))
        self.send_header("Content-Disposition", f'attachment; filename="{j["id"]}.gcode.3mf"')
        self.end_headers()
        with open(f, "rb") as fh:
            while chunk := fh.read(1 << 20):
                self.wfile.write(chunk)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if self.path == "/jobs":
                return self.json(create(data))
            if self.path == "/control":
                pr.control(str(data.get("cmd", "")))
                return self.json({"ok": True})
            m = re.fullmatch(r"/jobs/([a-f0-9]{10})/send", self.path)
            if m and jpath(m.group(1)).exists():
                j = load(m.group(1))
                if j["status"] not in ("sliced", "error") or not j.get("file"):
                    raise ValueError("задание ещё не нарезано или уже отправлено")
                update(j["id"], status="sliced", send=True, error="", step="В очереди на отправку")
                work.put(j["id"])
                return self.json({"ok": True})
            return self.json({"error": "нет такого"}, 404)
        except (ValueError, RuntimeError, json.JSONDecodeError) as e:
            return self.json({"error": str(e)}, 400)


def requeue():
    for f in sorted(JOBS.glob("*/job.json")):
        j = json.loads(f.read_text())
        if j["status"] in ("queued", "slicing", "uploading"):
            update(j["id"], status="queued" if j["status"] != "uploading" else "sliced")
            work.put(j["id"])


def main():
    JOBS.mkdir(parents=True, exist_ok=True)
    pr.start()
    requeue()
    threading.Thread(target=worker, daemon=True).start()
    print(f"a1 on 127.0.0.1:{PORT}, принтер {'настроен' if pr.configured else 'не настроен'}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
