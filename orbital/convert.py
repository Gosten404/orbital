"""Conversión, edición y lectura de archivos: PDF, imágenes, documentos, audio/vídeo y texto.

Herramientas deterministas (sin modelo): pdf, image, doc, media, ocr, replace.
translate y digest viven en core.py porque llaman al modelo, pero reutilizan de aquí la lectura
(`read_any`) y el troceado (`chunks`): el texto largo pasa por el modelo en trozos y el resultado
va a un archivo, nunca al contexto del agente.

Reglas comunes: nunca sobrescribir (`unique` añade _2, _3…), nunca borrar, salida junto al origen
salvo que `dest` indique otra carpeta, y un mensaje claro con la orden de instalación si falta un programa.
"""
from __future__ import annotations

import asyncio
import glob as _glob
import re
import shutil
import tempfile
from pathlib import Path

PDF_TOOLS = {"pdf", "image", "doc", "media", "ocr", "replace"}
MODEL_TOOLS = {"translate", "digest"}
TOOL_NAMES = PDF_TOOLS | MODEL_TOOLS

DOCS = """\
- Todas las de abajo aceptan "name"?: nombre del resultado SIN extensión ("rifajambo" -> rifajambo.png); no hace falta renombrar después con move ni mv.
- pdf {"op": "info|pick|images|extract|split|merge|rotate|text", "source": str|[str], "pages"?: "2"|"1-3,5"|"all", "dest"?: carpeta, "dpi"?: int, "format"?: "png|jpg", "angle"?: 90|180|270}: PDF → imágenes por página (images), páginas sueltas a otro PDF (extract), un PDF por página (split), unir (merge), girar (rotate), texto a .txt (text), datos (info), pick = lista páginas con su cantidad de texto y primera línea para ELEGIR una (pages por defecto 1-40; marca la de más texto; 0 caracteres = página-imagen). Una página a PNG con nombre: images + pages + name + dest. Escribe archivos nuevos junto al origen; no sobrescribe.
- image {"source": str|[str]|glob, "to"?: "png|jpg|webp|gif|pdf", "resize"?: "50%"|"800x600"|"w800"|"h600", "rotate"?: grados, "crop"?: "x,y,ancho,alto", "grayscale"?: bool, "quality"?: 1-100, "dest"?: carpeta}: convertir, redimensionar, girar, recortar; varios archivos de una vez.
- doc {"source": str|[str], "to": "pdf|docx|odt|txt|md|html|epub", "dest"?: carpeta}: convertir documentos (LibreOffice para office, pandoc para md/html/epub/txt).
- media {"source": str, "to": "mp3|wav|ogg|mp4|webm|gif|...", "start"?: "00:01:30", "duration"?: "30", "dest"?: carpeta}: convertir/recortar audio y vídeo (ffmpeg).
- ocr {"source": imagen|pdf, "pages"?: "1-3", "lang"?: "spa+eng", "dest"?: carpeta}: texto de imágenes y PDF escaneados a un .txt (tesseract).
- replace {"source": str|[str]|glob, "find": str, "replace": str, "regex"?: bool, "ignore_case"?: bool, "dry_run"?: bool}: buscar y reemplazar en varios archivos de texto; guarda copia de lo modificado en la carpeta temporal.
- translate {"source": archivo (txt, md, pdf, docx…), "to": "inglés", "pages"?: "1-5", "dest"?: carpeta}: traduce documentos LARGOS por trozos y escribe el resultado en un archivo (el texto no pasa por el contexto). Usar esto, no read_file + traducir a mano.
- digest {"source": str|[str], "goal": str, "dest"?: carpeta}: lee secuencias largas (libros, actas, logs, varios documentos) por trozos y devuelve solo lo relevante al objetivo (resumen, datos, respuesta)."""

OFFICE = {".docx", ".doc", ".odt", ".rtf", ".xlsx", ".xls", ".ods", ".pptx", ".ppt", ".odp"}
PANDOC_IN = {".md", ".markdown", ".html", ".htm", ".epub", ".txt", ".rst", ".tex", ".docx", ".odt", ".rtf"}
TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log", ".srt", ".vtt", ".xml", ".yml", ".yaml",
            ".ini", ".toml", ".py", ".js", ".ts", ".html", ".htm", ".css", ".sh", ".c", ".h", ".cpp", ".java", ".tex", ".rst"}
HINTS = {
    "pdftoppm": "sudo apt install poppler-utils", "pdfinfo": "sudo apt install poppler-utils",
    "pdfseparate": "sudo apt install poppler-utils", "pdfunite": "sudo apt install poppler-utils",
    "pdftotext": "sudo apt install poppler-utils", "qpdf": "sudo apt install qpdf",
    "soffice": "sudo apt install libreoffice-core libreoffice-writer", "pandoc": "sudo apt install pandoc",
    "ffmpeg": "sudo apt install ffmpeg", "tesseract": "sudo apt install tesseract-ocr tesseract-ocr-spa",
    "convert": "sudo apt install imagemagick",
}


class ToolError(Exception):
    pass


def need(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise ToolError(f"falta {binary}: {HINTS.get(binary, 'instalarlo con apt')}")
    return path


async def sh(argv: list[str], timeout: int = 120) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise ToolError(f"{argv[0]} agotó {timeout} s")
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def unique(p: Path) -> Path:
    """Nunca sobrescribe: nombre_2, nombre_3…"""
    if not p.exists():
        return p
    for i in range(2, 1000):
        q = p.with_name(f"{p.stem}_{i}{p.suffix}")
        if not q.exists():
            return q
    raise ToolError(f"demasiadas copias de {p.name}")


def out_stem(args: dict, default: str, index: int | None = None, many: bool = False) -> str:
    """Nombre base del resultado: el que pide el usuario ('name'), sin extensión ni rutas, o el predeterminado."""
    name = str(args.get("name") or "").strip()
    if not name:
        return default
    name = re.sub(r"[\\/]+", "_", name)
    name = re.sub(r"\.(png|jpe?g|webp|gif|pdf|txt|docx?|odt|md|html|epub|mp3|wav|mp4)$", "", name, flags=re.I) or default
    return f"{name}_{index}" if many and index else name


def parse_pages(spec, total: int | None = None, cap: int = 200) -> list[int]:
    """'2' | '1-3,5' | 'all' | 'last' -> [2] | [1,2,3,5] (1-based, sin repetir, en orden)."""
    spec = str(spec if spec not in (None, "") else "all").strip().lower()
    if spec in ("all", "todas", "*"):
        if total is None:
            raise ToolError("sin número de páginas: indicar 'pages'")
        return list(range(1, min(total, cap) + 1))
    if spec in ("last", "ultima", "última"):
        if total is None:
            raise ToolError("sin número de páginas")
        return [total]
    pages: list[int] = []
    for part in re.split(r"[,\s;]+", spec):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        if not m:
            raise ToolError(f"páginas no válidas: {part!r} (ejemplos: 2 · 1-3,5 · all)")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        pages += list(range(a, b + 1)) if a <= b else list(range(a, b - 1, -1))
    pages = list(dict.fromkeys(pages))
    if total is not None:
        bad = [p for p in pages if p < 1 or p > total]
        if bad:
            raise ToolError(f"el PDF tiene {total} páginas; fuera de rango: {bad[:5]}")
    if not pages:
        raise ToolError("sin páginas")
    if len(pages) > cap:
        raise ToolError(f"{len(pages)} páginas; máximo {cap} por llamada")
    return pages


def sources(args: dict, key: str = "source") -> list[Path]:
    """Rutas de origen: una, una lista o un patrón glob (*, ?). Solo archivos que existen."""
    raw = args.get(key) or args.get("path") or []
    raw = [raw] if isinstance(raw, str) else list(raw)
    out: list[Path] = []
    for r in raw:
        r = str(Path(str(r)).expanduser())
        found = sorted(_glob.glob(r)) if any(c in r for c in "*?[") else [r]
        out += [Path(x) for x in found if Path(x).is_file()]
    if not out:
        raise ToolError(f"no existe el archivo de origen: {raw[0] if raw else '(sin source)'}")
    return out


def outdir(args: dict, src: Path) -> Path:
    d = Path(str(args["dest"])).expanduser() if args.get("dest") else src.parent
    d.mkdir(parents=True, exist_ok=True)
    return d


def writes(tool: str, args: dict) -> bool:
    """¿Esta llamada crea o cambia archivos? Decide el permiso (leer libre, escribir con nivel/confirmación)."""
    if tool == "pdf":
        return str(args.get("op", "")) not in ("info", "pick") and not (args.get("op") == "text" and not args.get("dest"))
    if tool == "replace":
        return not args.get("dry_run")
    if tool in ("digest",):
        return bool(args.get("dest"))
    return True


def write_target(tool: str, args: dict) -> Path:
    """Carpeta donde escribe la llamada: la de dest o la del primer origen."""
    if args.get("dest"):
        return Path(str(args["dest"])).expanduser()
    raw = args.get("source") or args.get("path") or "."
    first = raw if isinstance(raw, str) else (raw[0] if raw else ".")
    p = Path(str(first)).expanduser()
    return p if tool == "replace" else p.parent


# ---------------------------------------------------------------- lectura y troceado

async def pdf_pages(src: Path) -> int:
    need("pdfinfo")
    rc, out, err = await sh(["pdfinfo", str(src)], 30)
    m = re.search(r"^Pages:\s+(\d+)", out, re.M)
    if rc or not m:
        raise ToolError(f"pdfinfo no pudo leer {src.name}: {err.strip()[:120]}")
    return int(m.group(1))


async def read_any(src: Path, pages: str | None = None) -> str:
    """Texto de un archivo: texto plano, PDF (pdftotext), docx/odt/rtf/html/epub (pandoc)."""
    ext = src.suffix.lower()
    if ext == ".pdf":
        need("pdftotext")
        argv = ["pdftotext", "-q", "-layout"]
        if pages:
            ps = parse_pages(pages, await pdf_pages(src))
            argv += ["-f", str(min(ps)), "-l", str(max(ps))]
        rc, out, err = await sh(argv + [str(src), "-"], 120)
        if rc:
            raise ToolError(f"pdftotext falló: {err.strip()[:120]}")
        text = out
        if not text.strip():
            raise ToolError(f"{src.name} no tiene texto (escaneo): usar ocr primero")
    elif ext in TEXT_EXT or ext == "":
        text = src.read_text(errors="replace")
    elif ext in PANDOC_IN | OFFICE:
        if shutil.which("pandoc") and ext in PANDOC_IN:
            rc, text, err = await sh(["pandoc", str(src), "-t", "plain", "--wrap=none"], 120)
            if rc:
                raise ToolError(f"pandoc falló: {err.strip()[:120]}")
        else:
            with tempfile.TemporaryDirectory() as tmp:
                need("soffice")
                rc, _, err = await sh(["soffice", "--headless", "--convert-to", "txt:Text", "--outdir", tmp, str(src)], 180)
                files = list(Path(tmp).glob("*.txt"))
                if rc or not files:
                    raise ToolError(f"LibreOffice no pudo leer {src.name}: {err.strip()[:120]}")
                text = files[0].read_text(errors="replace")
    else:
        raise ToolError(f"formato {ext or '(sin extensión)'} no legible como texto")
    return re.sub(r"[ \t]+\n", "\n", text).replace("\r\n", "\n").replace("\x0c", "\n\n")


def chunks(text: str, size: int) -> list[str]:
    """Trozos de ~size caracteres cortando en párrafo, luego en línea, luego en frase; nunca a media palabra."""
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    out: list[str] = []
    cur = ""
    for para in re.split(r"(\n\s*\n)", text):
        if len(cur) + len(para) <= size:
            cur += para
            continue
        if cur.strip():
            out.append(cur.strip())
            cur = ""
        while len(para) > size:   # párrafo gigante: línea o frase
            cut = max(para.rfind("\n", 0, size), para.rfind(". ", 0, size) + 1, para.rfind(" ", 0, size))
            cut = cut if cut > size // 3 else size
            out.append(para[:cut].strip())
            para = para[cut:]
        cur = para
    if cur.strip():
        out.append(cur.strip())
    return [c for c in out if c]


# ---------------------------------------------------------------- pdf

async def pdf_tool(args: dict) -> str:
    op = str(args.get("op", "info")).lower()
    srcs = sources(args)
    src = srcs[0]
    fmt = str(args.get("format", "png")).lower().replace("jpeg", "jpg")
    if op == "merge":
        need("pdfunite")
        if len(srcs) < 2:
            raise ToolError("merge necesita 2 PDF o más en 'source'")
        out = unique(outdir(args, srcs[0]) / f"{out_stem(args, srcs[0].stem + '_unido')}.pdf")
        rc, _, err = await sh(["pdfunite", *map(str, srcs), str(out)], 120)
        if rc:
            raise ToolError(f"pdfunite falló: {err.strip()[:160]}")
        return f"UNIDO {len(srcs)} PDF -> {out}"
    total = await pdf_pages(src)
    if op == "info":
        need("pdfinfo")
        _, o, _ = await sh(["pdfinfo", str(src)], 30)
        keep = [l for l in o.splitlines() if l.split(":")[0] in ("Title", "Author", "Pages", "Page size", "File size", "Creator", "CreationDate")]
        return f"{src.name}\n" + "\n".join(keep)
    if op == "pick":
        need("pdftotext")
        rng = parse_pages(args.get("pages") or f"1-{min(total, 40)}", total, cap=60)
        async def one(n: int):
            _, o, _ = await sh(["pdftotext", "-f", str(n), "-l", str(n), "-layout", str(src), "-"], 30)
            t = re.sub(r"\s+", " ", o).strip()
            return n, len(t), t[:70]
        rows = await asyncio.gather(*(one(n) for n in rng))
        best = max(rows, key=lambda r: r[1])
        lines = [f"{src.name}: {total} páginas; vistas {len(rows)}"]
        lines += [f"  p{n}: {c} caracteres" + (f" · «{first}»" if first else " · (sin texto: imagen)") for n, c, first in rows]
        lines.append(f"más texto: p{best[0]} ({best[1]} caracteres)" if best[1] else "NINGUNA de esas páginas tiene texto (escaneo): probar otro rango o usar ocr")
        return "\n".join(lines)
    pages = parse_pages(args.get("pages"), total, cap=200 if op == "split" else 100)
    d = outdir(args, src)
    if op == "images":
        need("pdftoppm")
        dpi = max(50, min(int(args.get("dpi", 150) or 150), 400))
        made = []
        for n in pages:
            base = Path(tempfile.mkdtemp()) / "p"
            rc, _, err = await sh(["pdftoppm", f"-{'jpeg' if fmt == 'jpg' else 'png'}", "-r", str(dpi), "-f", str(n), "-l", str(n),
                                   "-singlefile", str(src), str(base)], 120)
            tmp = base.with_suffix(".jpg" if fmt == "jpg" else ".png")
            if rc or not tmp.exists():
                raise ToolError(f"pdftoppm falló en la página {n}: {err.strip()[:120]}")
            out = unique(d / f"{out_stem(args, f'{src.stem}_p{n}', n, len(pages) > 1)}.{fmt}")
            shutil.move(str(tmp), out)
            made.append(out)
        return f"IMÁGENES {len(made)} ({dpi} dpi, {fmt}):\n" + "\n".join(str(m) for m in made)
    if op == "extract":
        need("pdfseparate")
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for n in pages:
                f = Path(tmp) / f"{n:05d}.pdf"
                rc, _, err = await sh(["pdfseparate", "-f", str(n), "-l", str(n), str(src), str(f)], 60)
                if rc:
                    raise ToolError(f"pdfseparate falló: {err.strip()[:120]}")
                files.append(f)
            label = str(args.get("pages")).replace(",", "_").replace(" ", "")
            out = unique(d / f"{out_stem(args, f'{src.stem}_p{label}')}.pdf")
            if len(files) == 1:
                shutil.copy(files[0], out)
            else:
                need("pdfunite")
                rc, _, err = await sh(["pdfunite", *map(str, files), str(out)], 120)
                if rc:
                    raise ToolError(f"pdfunite falló: {err.strip()[:120]}")
        return f"EXTRAÍDAS {len(pages)} página(s) -> {out}"
    if op == "split":
        need("pdfseparate")
        folder = d / f"{src.stem}_paginas"
        folder.mkdir(exist_ok=True)
        made = []
        for n in pages:
            out = unique(folder / f"{src.stem}_p{n}.pdf")
            rc, _, err = await sh(["pdfseparate", "-f", str(n), "-l", str(n), str(src), str(out)], 60)
            if rc:
                raise ToolError(f"pdfseparate falló: {err.strip()[:120]}")
            made.append(out)
        return f"DIVIDIDO en {len(made)} PDF -> {folder}"
    if op == "rotate":
        need("qpdf")
        angle = int(args.get("angle", 90) or 90)
        if angle not in (90, 180, 270):
            raise ToolError("angle: 90, 180 o 270")
        sel = "1-z" if str(args.get("pages", "all")).lower() == "all" else ",".join(map(str, pages))
        out = unique(d / f"{out_stem(args, f'{src.stem}_giro{angle}')}.pdf")
        rc, _, err = await sh(["qpdf", f"--rotate=+{angle}:{sel}", str(src), str(out)], 120)
        if rc not in (0, 3):
            raise ToolError(f"qpdf falló: {err.strip()[:160]}")
        return f"GIRADO {angle}° -> {out}"
    if op == "text":
        text = await read_any(src, args.get("pages"))
        if not args.get("dest"):
            return text[:6000] + (f"\n…[{len(text)} caracteres en total; usar dest para guardarlo]" if len(text) > 6000 else "")
        out = unique(d / f"{out_stem(args, src.stem)}.txt")
        out.write_text(text, encoding="utf-8")
        return f"TEXTO {len(text)} caracteres -> {out}"
    raise ToolError("op: info, images, extract, split, merge, rotate o text")


# ---------------------------------------------------------------- image

def _parse_resize(spec: str, size: tuple[int, int]) -> tuple[int, int]:
    spec = spec.strip().lower()
    w, h = size
    if spec.endswith("%"):
        k = float(spec[:-1]) / 100
        return max(1, int(w * k)), max(1, int(h * k))
    m = re.fullmatch(r"w(\d+)", spec)
    if m:
        return int(m.group(1)), max(1, round(h * int(m.group(1)) / w))
    m = re.fullmatch(r"h(\d+)", spec)
    if m:
        return max(1, round(w * int(m.group(1)) / h)), int(m.group(1))
    m = re.fullmatch(r"(\d+)\s*x\s*(\d+)", spec)
    if m:   # ajusta dentro de la caja conservando la proporción
        k = min(int(m.group(1)) / w, int(m.group(2)) / h)
        return max(1, int(w * k)), max(1, int(h * k))
    raise ToolError(f"resize no válido: {spec!r} (50% · 800x600 · w800 · h600)")


def _parse_crop(spec: str) -> tuple[int, int, int, int]:
    try:
        x, y, w, h = (int(float(v)) for v in re.split(r"[,\sx]+", str(spec).strip()))
        return x, y, w, h
    except ValueError:
        raise ToolError("crop: x,y,ancho,alto (píxeles)")


async def image_tool(args: dict) -> str:
    srcs = sources(args)
    if len(srcs) > 300:
        raise ToolError(f"{len(srcs)} imágenes; máximo 300 por llamada")
    to = str(args.get("to") or "").lower().lstrip(".").replace("jpeg", "jpg")
    done: list[str] = []
    try:
        from PIL import Image, ImageOps   # noqa: PLC0415
    except ImportError:
        Image = None
    for k, src in enumerate(srcs, 1):
        ext = to or src.suffix.lower().lstrip(".").replace("jpeg", "jpg")
        suffix = "" if to and to != src.suffix.lower().lstrip(".") else "_mod"
        out = unique(outdir(args, src) / f"{out_stem(args, src.stem + suffix, k, len(srcs) > 1)}.{ext}")
        if Image is not None:
            with Image.open(src) as im:
                im = ImageOps.exif_transpose(im)
                if args.get("crop"):
                    x, y, w, h = _parse_crop(args["crop"])
                    im = im.crop((x, y, x + w, y + h))
                if args.get("rotate"):
                    im = im.rotate(-float(args["rotate"]), expand=True)
                if args.get("resize"):
                    im = im.resize(_parse_resize(str(args["resize"]), im.size))
                if args.get("grayscale"):
                    im = ImageOps.grayscale(im)
                if ext in ("jpg", "pdf") and im.mode in ("RGBA", "LA", "P"):
                    im = im.convert("RGB")
                kw = {"quality": int(args["quality"])} if args.get("quality") and ext in ("jpg", "webp") else {}
                im.save(out, **kw)
        else:
            exe = shutil.which("magick") or shutil.which("convert")
            if not exe:
                raise ToolError("falta Pillow o ImageMagick: pip install pillow  (o sudo apt install imagemagick)")
            cmd = [exe, str(src), "-auto-orient"]
            if args.get("crop"):
                x, y, w, h = _parse_crop(args["crop"])
                cmd += ["-crop", f"{w}x{h}+{x}+{y}", "+repage"]
            if args.get("rotate"):
                cmd += ["-rotate", str(args["rotate"])]
            if args.get("resize"):
                r = str(args["resize"]).strip().lower()
                cmd += ["-resize", (r[1:] + "x" if r.startswith("w") else "x" + r[1:] if r.startswith("h") else r)]
            if args.get("grayscale"):
                cmd += ["-colorspace", "Gray"]
            if args.get("quality"):
                cmd += ["-quality", str(int(args["quality"]))]
            rc, _, err = await sh(cmd + [str(out)], 120)
            if rc:
                raise ToolError(f"ImageMagick falló en {src.name}: {err.strip()[:120]}")
        done.append(str(out))
    return f"IMÁGENES {len(done)}:\n" + "\n".join(done[:40]) + (f"\n…y {len(done) - 40} más" if len(done) > 40 else "")


# ---------------------------------------------------------------- doc / media / ocr

async def doc_tool(args: dict) -> str:
    to = str(args.get("to") or "pdf").lower().lstrip(".")
    done = []
    for src in sources(args)[:50]:
        d = outdir(args, src)
        out = unique(d / f"{out_stem(args, src.stem)}.{to}")
        ext = src.suffix.lower()
        if ext in OFFICE or (to == "pdf" and ext in {".html", ".htm", ".txt", ".md"} and not shutil.which("pandoc")):
            need("soffice")
            with tempfile.TemporaryDirectory() as tmp:
                rc, _, err = await sh(["soffice", "--headless", "--convert-to", to, "--outdir", tmp, str(src)], 240)
                made = list(Path(tmp).glob(f"*.{to}")) or list(Path(tmp).glob("*"))
                if rc or not made:
                    raise ToolError(f"LibreOffice no pudo convertir {src.name} a {to}: {err.strip()[:120]}")
                shutil.move(str(made[0]), out)
        else:
            need("pandoc")
            cmd = ["pandoc", str(src), "-o", str(out)]
            if to == "pdf":
                if shutil.which("soffice") is None and shutil.which("xelatex") is None and shutil.which("pdflatex") is None:
                    raise ToolError("convertir a pdf necesita LibreOffice: " + HINTS["soffice"])
                # pandoc -> docx -> pdf con LibreOffice evita depender de LaTeX
                with tempfile.TemporaryDirectory() as tmp:
                    mid = Path(tmp) / f"{src.stem}.docx"
                    rc, _, err = await sh(["pandoc", str(src), "-o", str(mid)], 120)
                    if rc:
                        raise ToolError(f"pandoc falló: {err.strip()[:120]}")
                    need("soffice")
                    rc, _, err = await sh(["soffice", "--headless", "--convert-to", "pdf", "--outdir", tmp, str(mid)], 240)
                    pdf = Path(tmp) / f"{src.stem}.pdf"
                    if rc or not pdf.exists():
                        raise ToolError(f"LibreOffice falló: {err.strip()[:120]}")
                    shutil.move(str(pdf), out)
            else:
                rc, _, err = await sh(cmd, 120)
                if rc:
                    raise ToolError(f"pandoc falló: {err.strip()[:120]}")
        done.append(str(out))
    return f"DOCUMENTOS {len(done)}:\n" + "\n".join(done)


async def media_tool(args: dict) -> str:
    need("ffmpeg")
    src = sources(args)[0]
    to = str(args.get("to") or "").lower().lstrip(".")
    if not to:
        raise ToolError("media necesita 'to' (mp3, wav, mp4, gif…)")
    out = unique(outdir(args, src) / f"{out_stem(args, src.stem)}.{to}")
    cmd = ["ffmpeg", "-nostdin", "-n", "-loglevel", "error"]
    if args.get("start"):
        cmd += ["-ss", str(args["start"])]
    cmd += ["-i", str(src)]
    if args.get("duration"):
        cmd += ["-t", str(args["duration"])]
    if to in ("mp3", "wav", "ogg", "flac", "m4a", "aac", "opus"):
        cmd += ["-vn"]
    rc, _, err = await sh(cmd + [str(out)], 900)
    if rc or not out.exists():
        raise ToolError(f"ffmpeg falló: {err.strip()[-200:]}")
    return f"MEDIA -> {out} ({out.stat().st_size / 1e6:.1f} MB)"


async def ocr_tool(args: dict) -> str:
    need("tesseract")
    src = sources(args)[0]
    lang = str(args.get("lang") or "spa+eng")
    _, langs, _ = await sh(["tesseract", "--list-langs"], 20)
    have = set(langs.split()[1:])
    lang = "+".join(l for l in lang.split("+") if l in have) or "eng"
    parts: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        if src.suffix.lower() == ".pdf":
            need("pdftoppm")
            images = []
            for n in parse_pages(args.get("pages"), await pdf_pages(src), cap=60):
                base = Path(tmp) / f"p{n}"
                rc, _, err = await sh(["pdftoppm", "-png", "-r", "200", "-f", str(n), "-l", str(n), "-singlefile", str(src), str(base)], 120)
                if rc:
                    raise ToolError(f"pdftoppm falló: {err.strip()[:120]}")
                images.append((n, base.with_suffix(".png")))
        else:
            images = [(0, src)]
        for n, img in images:
            rc, text, err = await sh(["tesseract", str(img), "stdout", "-l", lang], 180)
            if rc:
                raise ToolError(f"tesseract falló: {err.strip()[:120]}")
            parts.append((f"--- página {n} ---\n" if n else "") + text.strip())
    text = "\n\n".join(parts)
    out = unique(outdir(args, src) / f"{out_stem(args, src.stem + '_ocr')}.txt")
    out.write_text(text, encoding="utf-8")
    return f"OCR {len(text)} caracteres ({lang}) -> {out}\n{text[:400]}"


# ---------------------------------------------------------------- replace

async def replace_tool(args: dict) -> str:
    find = args.get("find")
    if not find:
        raise ToolError("replace necesita 'find'")
    repl = str(args.get("replace", ""))
    flags = re.I if args.get("ignore_case") else 0
    rx = re.compile(str(find) if args.get("regex") else re.escape(str(find)), flags)
    backup = Path(str(args["_backup"])) if args.get("_backup") else None
    lines, total = [], 0
    for src in sources(args)[:500]:
        if src.suffix.lower() not in TEXT_EXT and src.suffix:
            continue
        try:
            text = src.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        new, n = rx.subn((lambda m: repl) if not args.get("regex") else repl, text)
        if not n:
            continue
        total += n
        lines.append(f"{src}: {n}")
        if not args.get("dry_run"):
            if backup:
                backup.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, unique(backup / src.name))
            src.write_text(new, encoding="utf-8")
    head = "SIMULACIÓN" if args.get("dry_run") else "REEMPLAZADO"
    if not total:
        return "(sin coincidencias; nada modificado)"
    return f"{head} {total} coincidencias en {len(lines)} archivo(s)" + (f"; copias en {backup}" if backup and not args.get("dry_run") else "") + "\n" + "\n".join(lines[:40])


async def run_tool(name: str, args: dict) -> str:
    try:
        fn = {"pdf": pdf_tool, "image": image_tool, "doc": doc_tool, "media": media_tool,
              "ocr": ocr_tool, "replace": replace_tool}[name]
        return await fn(args)
    except ToolError as e:
        return f"ERROR: {e}"
