"""Нарезка под Bambu A1: STL → готовый к печати .gcode.3mf.

Bambu Studio CLI живёт в образе a1-slicer (slicer/Dockerfile). Системные профили
в нём наследуются друг от друга (inherits, include), а CLI цепочки не разворачивает —
без этого вес пластика 0 и нет стартового g-кода A1. Поэтому профили собираем
здесь в плоские json и кладём рядом с моделью.
"""
import json
import os
import shutil
import subprocess
import zipfile
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILES = ROOT / "slicer" / "dl" / "squashfs-root" / "resources" / "profiles" / "BBL"
IMAGE = os.environ.get("A1_SLICER_IMAGE", "a1-slicer")

MACHINE = "Bambu Lab A1 0.4 nozzle"
PROCESS = "0.20mm Standard @BBL A1"
# A1 Combo идёт с текстурной PEI-пластиной; без этого слайсер берёт Cool Plate и стол 35°
BED = "Textured PEI Plate"
# материал → профиль пластика; подтип из AMS («PLA Matte») уточняет, если такой профиль есть
FILAMENTS = {"PLA": "Bambu PLA Basic @BBL A1", "PETG": "Bambu PETG HF @BBL A1",
             "TPU": "Bambu TPU 95A HF @BBL A1", "ABS": "Bambu ABS @BBL A1"}
SKIP = {"inherits", "include", "instantiation", "setting_id", "base_id", "filament_id_new"}


@lru_cache(maxsize=None)
def index() -> dict:
    out = {}
    for kind in ("machine", "process", "filament"):
        for f in (PROFILES / kind).glob("*.json"):
            try:
                out[json.loads(f.read_text())["name"]] = f
            except (KeyError, json.JSONDecodeError):
                continue
    return out


def resolve(name: str) -> dict:
    """Профиль со всей цепочкой предков и шаблонами include, ключи ребёнка сильнее."""
    d = json.loads(index()[name].read_text())
    out = resolve(d["inherits"]) if d.get("inherits") else {}
    for inc in d.get("include", []):
        out.update({k: v for k, v in resolve(inc).items() if k not in ("name", "type")})
    out.update(d)
    return out


def flat(name: str, extra: dict | None = None) -> dict:
    d = {k: v for k, v in resolve(name).items() if k not in SKIP}
    d.update(extra or {}, name=name, **{"from": "system"})
    return d


def flush_volume(src: str, dst: str) -> int:
    """Промывка, мм³, при смене пластика цвета src на dst — формула Bambu Studio
    (FlushVolCalculator). CLI её сам не считает и берёт матрицу из 3mf как есть,
    а та у наших сборок досталась от чужого набора цветов: чёрный→белый было 152
    вместо ~500, белое серело."""
    import colorsys
    import math

    def parse(c):
        c = c.lstrip("#")[:6]
        return [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]

    (r1, g1, b1), (r2, g2, b2) = parse(src), parse(dst)
    h1, s1, v1 = colorsys.rgb_to_hsv(r1, g1, b1)
    h2, s2, v2 = colorsys.rgb_to_hsv(r2, g2, b2)
    dx = math.cos(h1 * 2 * math.pi) * s1 * v1 - math.cos(h2 * 2 * math.pi) * s2 * v2
    dy = math.sin(h1 * 2 * math.pi) * s1 * v1 - math.sin(h2 * 2 * math.pi) * s2 * v2
    hs = min(1.2, math.hypot(dx, dy))
    l1, l2 = (0.3 * r1 + 0.59 * g1 + 0.11 * b1), (0.3 * r2 + 0.59 * g2 + 0.11 * b2)
    if l2 >= l1:  # на светлое: следы тёмного видно сильнее всего
        lumi = (l2 - l1) ** 0.7 * 560
    else:
        lumi = (l1 - l2) * 80
        hs = min(hs, 0.67 * v2 + 0.33 * v1)
    hsf = 230 * hs
    vol = math.sqrt(hsf ** 2 + lumi ** 2 - 2 * hsf * lumi * math.cos(math.radians(120)))
    return min(int(max(vol, 60)), 800)


def flush_matrix(colors: list[str], light_boost: float = 1.2) -> list[str]:
    """flush_volumes_matrix построчно (из i в j). На очень светлое (белый, натуральный)
    с запасом light_boost: на нём остаток цвета виден первым."""
    out = []
    for a in colors:
        for b in colors:
            v = 0 if a == b else flush_volume(a, b)
            r, g, bl = (int(b.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
            if a != b and 0.3 * r + 0.59 * g + 0.11 * bl > 0.85 * 255:
                v = min(int(v * light_boost), 800)
            out.append(str(v))
    return out


def set_flush(src_3mf: Path, dst_3mf: Path, colors: list[str], extra: dict | None = None):
    """Копия 3mf с матрицей промывки под эти цвета (и цветами в project_settings)."""
    with zipfile.ZipFile(src_3mf) as zi, zipfile.ZipFile(dst_3mf, "w", zipfile.ZIP_DEFLATED) as zo:
        for it in zi.infolist():
            data = zi.read(it.filename)
            if it.filename == "Metadata/project_settings.config":
                ps = json.loads(data)
                ps.update(flush_volumes_matrix=flush_matrix(colors), flush_multiplier=["1"],
                          filament_colour=list(colors), **(extra or {}))
                data = json.dumps(ps, indent=4).encode()
            zo.writestr(it, data)


def filament_for(material: str, sub: str = "") -> str:
    cand = f"Bambu {sub} @BBL A1" if sub else ""
    if cand in index():
        return cand
    return FILAMENTS.get(material.upper(), FILAMENTS["PLA"])


def slice_plate(stls: list[Path], out_dir: Path, material: str = "PLA", sub: str = "",
                support: bool | str = False, timeout: int = 1800) -> dict:
    """Режет детали одной пластиной. Возвращает {file, minutes, grams, warning, filament}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o777)  # в контейнере другой uid может оказаться
    work = out_dir / "in"
    work.mkdir(exist_ok=True)
    names = []
    for i, s in enumerate(stls, 1):
        n = f"part-{i}.stl" if not s.name.endswith(".stl") else s.name
        shutil.copy(s, work / n)
        names.append(n)
    fil = filament_for(material, sub)
    proc_extra = {"enable_support": "1", "support_type": "tree(auto)"} if support else {"enable_support": "0"}
    if support == "plate":  # подвижная модель целиком: поддержки только от стола, иначе спекут суставы
        proc_extra["support_on_build_plate_only"] = "1"
    proc_extra["curr_bed_type"] = BED
    for fname, prof in (("machine.json", flat(MACHINE)), ("process.json", flat(PROCESS, proc_extra)),
                        ("filament.json", flat(fil))):
        (work / fname).write_text(json.dumps(prof, ensure_ascii=False))
    out_name = "plate.gcode.3mf"
    cmd = ["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
           "-v", f"{out_dir}:/work", "-w", "/work", IMAGE,
           "--debug", "1", "--arrange", "1", "--orient", "0",
           "--load-settings", "in/machine.json;in/process.json", "--load-filaments", "in/filament.json",
           "--slice", "1", "--outputdir", "/work", "--export-3mf", out_name, *[f"in/{n}" for n in names]]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    res = {}
    try:
        res = json.loads((out_dir / "result.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    out = out_dir / out_name
    if p.returncode or not out.exists() or res.get("return_code", 0):
        msg = res.get("error_string") or (p.stderr or p.stdout)[-400:]
        raise RuntimeError(f"слайсер: {msg.strip()}")
    shutil.rmtree(work, ignore_errors=True)
    for junk in out_dir.glob("plate_*.gcode"):
        junk.unlink()
    plate = (res.get("sliced_plates") or [{}])[0]
    grams = sum(f.get("total_used_g", 0) for f in plate.get("filaments", []))
    with zipfile.ZipFile(out) as z:
        names_in = z.namelist()
    return {"file": str(out), "minutes": round(plate.get("total_predication", 0) / 60),
            "grams": round(grams, 1), "warning": plate.get("warning_message", ""), "filament": fil,
            "thumbnail": "Metadata/plate_1.png" in names_in}


if __name__ == "__main__":
    import sys
    print(json.dumps(slice_plate([Path(a) for a in sys.argv[2:]], Path(sys.argv[1]),
                                 support={"1": True, "plate": "plate"}.get(os.environ.get("SUPPORT", ""), False)),
                     ensure_ascii=False, indent=1))
