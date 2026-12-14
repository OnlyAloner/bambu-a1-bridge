"""Bambu A1 по локальной сети: MQTT (состояние и команды) и FTPS (файл на карту).

Принтер должен быть в режиме «Только LAN» с включённым «Режимом разработчика»:
с прошивок 2025 года без него сторонние программы печать не запускают.
Доступ — IP, серийный номер и код доступа с экрана принтера (~/.claude/a1.env).
"""
import ftplib
import json
import os
import ssl
import threading
import time
from pathlib import Path

import paho.mqtt.client as mqtt

ENV = Path(os.environ.get("A1_ENV") or Path.home() / ".claude" / "a1.env")
# куда принтер ищет загруженный файл; у A1 и P1 — корень карты по ftp
URL_PREFIX = os.environ.get("A1_URL_PREFIX", "ftp:///")
EXTERNAL = 254  # внешняя катушка сзади (vt_tray), не AMS lite


def config() -> dict:
    out = {}
    try:
        for line in ENV.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    except FileNotFoundError:
        pass
    return {"host": out.get("A1_HOST", ""), "serial": out.get("A1_SERIAL", ""), "code": out.get("A1_ACCESS_CODE", "")}


def tls() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False  # сертификат у принтера самоподписанный
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def deep_merge(dst: dict, src: dict):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v


def color(c: str) -> str:
    return "#" + c[:6].lower() if c and len(c) >= 6 else ""


class Printer:
    """Держит MQTT-соединение и последний полный отчёт принтера (A1 шлёт дельты)."""

    def __init__(self):
        self.cfg = config()
        self.state: dict = {}
        self.online = False
        self.updated = 0
        self.error = ""
        self.lock = threading.Lock()
        self.client = None
        self.seq = 0

    @property
    def configured(self) -> bool:
        return all(self.cfg.values())

    def start(self):
        if not self.configured:
            return
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"a1-int-{os.getpid()}")
        c.username_pw_set("bblp", self.cfg["code"])
        c.tls_set_context(tls())
        c.reconnect_delay_set(5, 120)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.connect_async(self.cfg["host"], 8883, keepalive=60)
        c.loop_start()
        self.client = c

    def stop(self):
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()

    def _on_connect(self, c, _ud, _flags, rc, _props=None):
        if rc != 0:
            self.error = f"принтер не пустил по MQTT: {rc} (проверь код доступа)"
            return
        self.online, self.error = True, ""
        c.subscribe(f"device/{self.cfg['serial']}/report")
        self.publish({"pushing": {"command": "pushall", "version": 1, "push_target": 1}})

    def _on_disconnect(self, _c, _ud, _flags, rc, _props=None):
        self.online = False
        if rc != 0:
            self.error = f"связь с принтером оборвалась: {rc}"

    def _on_message(self, _c, _ud, msg):
        try:
            data = json.loads(msg.payload)
        except json.JSONDecodeError:
            return
        with self.lock:
            deep_merge(self.state, data)
            self.updated = int(time.time())

    def publish(self, payload: dict):
        if not (self.client and self.online):
            raise RuntimeError("принтер не на связи")
        self.seq += 1
        body = next(iter(payload.values()))
        body.setdefault("sequence_id", str(self.seq))
        self.client.publish(f"device/{self.cfg['serial']}/request", json.dumps(payload), qos=0)

    # --- что показать наружу ---------------------------------------------------------

    def trays(self) -> list[dict]:
        p = self.state.get("print", {})
        out = []
        for unit in (p.get("ams") or {}).get("ams") or []:
            for t in unit.get("tray") or []:
                if t.get("tray_type"):
                    out.append({"slot": int(unit.get("id", 0)) * 4 + int(t.get("id", 0)),
                                "type": t["tray_type"], "sub": t.get("tray_sub_brands", ""),
                                "color": color(t.get("tray_color", ""))})
        vt = p.get("vt_tray") or {}
        if vt.get("tray_type"):
            out.append({"slot": EXTERNAL, "type": vt["tray_type"], "sub": vt.get("tray_sub_brands", ""),
                        "color": color(vt.get("tray_color", ""))})
        return out

    def status(self) -> dict:
        if not self.configured:
            return {"configured": False, "online": False}
        p = self.state.get("print", {})
        return {"configured": True, "online": self.online, "error": self.error, "updated": self.updated,
                "state": p.get("gcode_state", ""), "percent": p.get("mc_percent"),
                "remaining_min": p.get("mc_remaining_time"), "layer": p.get("layer_num"),
                "layers": p.get("total_layer_num"), "job": p.get("subtask_name", ""),
                "nozzle": p.get("nozzle_temper"), "bed": p.get("bed_temper"),
                "print_error": p.get("print_error") or 0, "trays": self.trays()}

    def busy(self) -> bool:
        return self.state.get("print", {}).get("gcode_state") in ("PREPARE", "RUNNING", "PAUSE", "SLICING")

    # --- печать -----------------------------------------------------------------------

    def upload(self, local: Path, remote: str):
        ftp = ImplicitFTPS(context=tls())
        ftp.connect(self.cfg["host"], 990, timeout=30)
        try:
            ftp.login("bblp", self.cfg["code"])
            ftp.prot_p()
            ftp.voidcmd("TYPE I")
            # не storbinary: тот в конце делает TLS unwrap, на котором принтер виснет
            with open(local, "rb") as f, ftp.transfercmd(f"STOR {remote}") as conn:
                while chunk := f.read(256 * 1024):
                    conn.sendall(chunk)
            ftp.voidresp()
        finally:
            try:
                ftp.quit()
            except (OSError, EOFError, ftplib.Error):
                ftp.close()

    def start_print(self, remote: str, name: str, slot: int | list[int], plate: int = 1):
        """slot — катушка AMS, а у многоцветной пластины список: i-й пластик → катушка.
        plate — номер пластины в .gcode.3mf на несколько пластин."""
        ext = slot == EXTERNAL
        mapping = list(slot) if isinstance(slot, list) else [slot]
        self.publish({"print": {
            "command": "project_file", "param": f"Metadata/plate_{plate}.gcode", "url": URL_PREFIX + remote,
            "subtask_name": name, "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0",
            "md5": "", "timelapse": False, "bed_type": "auto", "bed_leveling": True, "bed_levelling": True,
            "flow_cali": True, "vibration_cali": True, "layer_inspect": False,
            "use_ams": not ext, "ams_mapping": [] if ext else mapping}})

    def control(self, cmd: str):
        if cmd not in ("pause", "resume", "stop"):
            raise ValueError("нет такой команды")
        self.publish({"print": {"command": cmd, "param": ""}})


class ImplicitFTPS(ftplib.FTP_TLS):
    """FTPS с TLS сразу на 990 и тем же TLS-сеансом в канале данных — иначе принтер рвёт передачу."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size
