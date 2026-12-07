"""Herramientas que el agente puede usar. Cada una recibe args (dict) y devuelve texto."""
from __future__ import annotations

import asyncio
from pathlib import Path

from . import convert

TOOL_DOCS = """\
- read_file {"path": str, "max_chars"?: int, "pages"?: int}: lee un archivo de texto o el TEXTO COMPLETO de un PDF (hasta 12000 caracteres, 30 páginas).
- list {"path": str, "hidden"?: bool}: lista una carpeta: primero archivos (del más reciente al más viejo), luego carpetas.
- recent {"path": str, "hours"?: int, "hidden"?: bool}: archivos modificados en las últimas N horas (24 por defecto), del más nuevo al más viejo, sin carpetas ocultas (cachés de apps). Úsala cuando el usuario diga que creó o cambió algo hace poco, o no sepa el nombre.
- find {"name": str, "path": str}: busca ARCHIVOS Y CARPETAS POR NOMBRE. Sin comodines: todas las palabras en cualquier orden ("pasaporte scout"); con comodines: patrón ("*.pdf"); "|" separa alternativas. Sin acentos ni mayúsculas. Resultados con fecha, del MÁS RECIENTE al más viejo: para "el más reciente" basta el primero (no inferirlo del contenido).
- grep {"pattern": str, "path": str, "include"?: ["pdf","txt"]}: busca TEXTO DENTRO de archivos de texto y PDF de una carpeta (hasta 4 niveles), sin acentos ni mayúsculas. "include" limita por extensión. No sirve para buscar por nombre.
- write_file {"path": str, "content": str}: crea o reemplaza un archivo completo.
- SELECTOR común (classify, move, rename, group, tree, inspect): "filter" (texto o comodines), "ext": [..], "since"/"until": "AAAA-MM-DD", "older_days"/"newer_days": N (última modificación), "min_mb"/"max_mb": N.
- classify {"path": str, "filter"?, "exclude"?, "by"?: "type" | "ext", "by_date"?: "month" | "year", "dest"?: str, "names"?: {"Audio": "Audios"}, "other"?: bool, "rules"?: {"Carpeta": ["ext" | "*patron*"]}, "preview"?: bool}: ordena los archivos SUELTOS en subcarpetas por tipo (Imagenes, Videos, Audio, PDF, Documentos, Hojas, Presentaciones, Comprimidos, Instaladores, Codigo). "by": "ext" crea una subcarpeta por extensión en vez de por tipo. Sin selector mueve TODOS: si piden solo algunos ("los de WhatsApp") usa el selector. "names" cambia cómo se llaman las carpetas. Nunca sobrescribe ni borra.
- move {"source": str, "pattern": str | [str], "dest": str, "exclude"?, "rename"?: bool, "preview"?: bool}: mueve a dest los archivos SUELTOS de source que coinciden; lo de dentro de subcarpetas no se toca. "rename": true añade mes y año de modificación (vaso.blend -> vaso_mar25.blend).
- rename {"paths": [str], "format"?: "{name}_{mon}{yy}", "replace"?: {"from": str, "to": str}, "clean"?: bool, "pattern"?, "depth"?: 1-4, "preview"?: bool}: cambia nombres EN SU LUGAR. Piezas de format: {name} {ext} {mon} {yy} {year} {mm} {dd} {n}. "clean" = minúsculas, sin acentos ni espacios.
- tree {"paths": [str], "depth"?: 1-8 (2), "only"?: "dirs" | "empty", "txt"?: bool}: JERARQUÍA de una o varias carpetas (archivos, tamaño, fechas, [VACÍA]); úsala en vez de list repetido. "txt": true guarda la lista COMPLETA sin resumir en un .txt del proyecto.
- inspect {"paths": [str], "max_files"?: 20, "chars"?: 160}: vistazo al contenido: texto, PDF, imagen (tamaño; NO interpreta lo visual), audio/video (duración, etiquetas), zip.
- map {"paths": [str], "unit"?: "files" | "dirs", "min_group"?: 3, "txt"?: bool}: agrupa lo de la MISMA IDEA/PROYECTO (nombres, fechas, contenido) con cohesión y distancia.
- group {como map + "dest"?: str, "preview"?: bool}: mueve cada grupo a dest/<Nombre>/. Previsualiza primero.
- empties {"paths": [str], "preview"?: bool}: elimina SOLO carpetas sin archivos (undo las recrea). Rechazada si el usuario pidió no borrar.
@@CONVERT@@
- batch {"tool": str, "calls": [{args}, ...]}: varias llamadas de LA MISMA herramienta en un turno.
- undo {"id"?: str}: revierte el último lote de move/classify/rename/group/empties (o el lote con ese id).
- run {"command": str, "cwd": str}: ejecuta un comando bash y devuelve stdout/stderr.
- ask_human {"question": str}: úsala cuando la tarea te supere; el usuario consultará a un modelo más capaz y te devolverá la respuesta."""

TOOL_DOCS = TOOL_DOCS.replace("@@CONVERT@@", convert.DOCS)


def _p(args: dict, key: str = "path") -> Path:
    return Path(args.get(key) or ".").expanduser()


def _pdf_full(p: Path, pages: int) -> str | None:
    import re
    import shutil
    import subprocess
    if not shutil.which("pdftotext"):
        return None
    r = subprocess.run(["pdftotext", "-l", str(pages), "-q", str(p), "-"], capture_output=True, text=True, timeout=30)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", r.stdout)).strip()


async def read_file(args: dict, max_out: int) -> str:
    p = _p(args)
    if p.suffix.lower() == ".pdf":
        pages = max(1, min(int(args.get("pages", 30) or 30), 60))
        text = await asyncio.to_thread(_pdf_full, p, pages)
        if text is None:
            return "ERROR: falta pdftotext (sudo apt install poppler-utils) para leer PDFs."
        if not text:
            return f"PDF sin texto extraíble ({p.name}): puede ser un escaneo."
        limit = min(int(args.get("max_chars", 12000) or 12000), 16000)
        extra = f"\n…[recortado, {len(text)} caracteres en total]" if len(text) > limit else ""
        return text[:limit] + extra
    head = p.open("rb").read(4096)
    if b"\x00" in head:
        kind = {b"PK": "zip", b"\x7fE": "ejecutable ELF", b"%P": "pdf", b"\x89P": "png", b"\xff\xd8": "jpg"}.get(head[:2], "binario")
        return (f"ARCHIVO BINARIO ({kind}, {p.stat().st_size} bytes): no se puede leer como texto. "
                + ("Contenido: run 'unzip -l <path>'." if kind == "zip" else ""))
    limit = min(int(args.get("max_chars", max_out)), max_out)
    text = p.read_text(errors="replace")
    extra = f"\n…[recortado, {len(text)} caracteres en total]" if len(text) > limit else ""
    return text[:limit] + extra


def _is_dir_safe(e) -> bool:
    try:
        return e.is_dir()           # un enlace roto da False, no crashea
    except OSError:
        return False

def _mtime_safe(e) -> float:
    for follow in (True, False):    # enlace colgante: stat() falla, lstat() del propio enlace sí sirve
        try:
            return e.stat(follow_symlinks=follow).st_mtime
        except (OSError, TypeError):
            continue
    return 0.0

async def list_dir(args: dict, max_out: int) -> str:
    p = _p(args)
    show_hidden = bool(args.get("hidden"))
    entries = [e for e in p.iterdir() if show_hidden or not e.name.startswith(".")]
    files = sorted((e for e in entries if not _is_dir_safe(e)), key=_mtime_safe, reverse=True)
    dirs = sorted((e.name for e in entries if _is_dir_safe(e)), key=str.lower)
    hidden = 0 if show_hidden else sum(1 for e in p.iterdir() if e.name.startswith("."))
    if len(files) > 60:  # muchos archivos: resumen por extensión + ejemplos (no inundar el contexto)
        from collections import Counter
        ext = Counter((f.suffix.lower() or "(sin ext)") for f in files)
        resumen = ", ".join(f"{e}×{n}" for e, n in ext.most_common(15))
        ejemplos = ", ".join(f.name for f in files[:8])
        out = [f"ARCHIVOS ({len(files)}). Por extensión: {resumen}",
               f"Ejemplos (más recientes): {ejemplos}",
               "(son muchos: para organizarlos usa classify o move con patrones, primero con "
               "\"preview\": true; no necesitas la lista completa de nombres)"]
    else:
        out = [f"ARCHIVOS ({len(files)}, del más reciente al más viejo): "
               + (", ".join(f.name for f in files) or "(ninguno)")]
    out.append(f"CARPETAS ({len(dirs)}): " + (", ".join(dirs[:150]) or "(ninguna)"))
    if len(dirs) > 150:
        out.append(f"…y {len(dirs) - 150} carpetas más")
    if hidden:
        out.append(f"({hidden} entradas ocultas sin mostrar; \"hidden\": true los incluye)")
    return "\n".join(out)[:max_out]


# carpetas enormes que no vale la pena recorrer (en tu home: VMs, cachés, snaps, entornos virtuales)
HEAVY_DIRS = [".git", "node_modules", ".cache", "snap", ".local", ".venv", "venv", "__pycache__",
              "VirtualBox VMs", ".npm", ".cargo", ".rustup", ".gradle", ".m2", "Library", ".steam"]


def _prune_args() -> list[str]:
    prune: list[str] = []
    for d in HEAVY_DIRS:
        prune += (["-o"] if prune else []) + ["-name", d]
    return ["(", *prune, ")", "-prune", "-o"]


def _grep_walk(root: Path, pattern: str, include: set[str], deadline: float) -> tuple[list[str], int, int, int]:
    """Busca el patrón en archivos de texto y PDF (pdftotext), los MÁS RECIENTES primero.
    Devuelve (líneas, archivos leídos, PDF leídos, PDF sin leer por el tope)."""
    import os
    import re
    import shutil
    import subprocess
    import time
    try:
        rx = re.compile(_norm_keep_case(pattern), re.I)
    except re.error:
        rx = re.compile(re.escape(_norm_keep_case(pattern)), re.I)
    cand: list[tuple[float, Path, str]] = []
    base = len(root.parts)
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in HEAVY_DIRS and not x.startswith(".")]
        if len(Path(d).parts) - base >= 4:
            dirs[:] = []
        for f in files:
            full = Path(d) / f
            ext = full.suffix.lower().lstrip(".")
            if include and ext not in include:
                continue
            try:
                cand.append((full.stat().st_mtime, full, ext))
            except OSError:
                pass
    cand.sort(key=lambda c: c[0], reverse=True)
    out: list[str] = []
    scanned = pdfs = skipped = 0
    can_pdf = bool(shutil.which("pdftotext"))
    for _, full, ext in cand:
        if time.monotonic() > deadline or len(out) >= 60:
            skipped += sum(1 for c in cand if c[2] == "pdf") - pdfs if can_pdf else 0
            break
        try:
            if ext == "pdf":
                if not can_pdf or full.stat().st_size > 30_000_000:
                    continue
                if pdfs >= 60:
                    skipped += 1
                    continue
                pdfs += 1
                text = subprocess.run(["pdftotext", "-q", str(full), "-"], capture_output=True, text=True, timeout=15).stdout
            else:
                if full.stat().st_size > 2_000_000:
                    continue
                raw = full.read_bytes()
                if b"\x00" in raw[:2048]:
                    continue
                text = raw.decode("utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            continue
        scanned += 1
        n = 0
        for i, line in enumerate(text.splitlines(), 1):
            m = rx.search(_norm_keep_case(line))
            if m:
                a = max(0, m.start() - 60)
                out.append(f"{full}:{i}: " + line.strip()[a:a + 160])
                n += 1
                if n >= 5 or len(out) >= 60:
                    break
    return out, scanned, pdfs, max(skipped, 0)


def _norm_keep_case(t: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t) if not unicodedata.combining(c))


async def grep_text(args: dict, max_out: int) -> str:
    """Texto DENTRO de archivos de texto y PDF, sin acentos ni mayúsculas; líneas recortadas a 160 caracteres."""
    import time
    pattern = str(args.get("pattern") or "")
    inc = args.get("include") or args.get("ext") or []
    include = {x.lower().lstrip(".") for x in ([inc] if isinstance(inc, str) else inc)}
    lines, scanned, pdfs, skipped = await asyncio.to_thread(_grep_walk, _p(args), pattern, include, time.monotonic() + 25)
    head = (f"[grep {pattern!r}] {len(lines)} coincidencias en {scanned} archivos" + (f" ({pdfs} PDF)" if pdfs else "")
            + (f"; INCOMPLETO: {skipped} PDF más antiguos sin leer (tope 60; acotar con path o include)" if skipped else ""))
    if not lines:
        return head + " (sin resultados)"
    return (head + "\n" + "\n".join(lines))[:max_out]


async def recent(args: dict, max_out: int) -> str:
    import shlex
    horas = max(1, min(int(args.get("hours", 24) or 24), 24 * 30))
    hidden = [] if args.get("hidden") else ["-path", "*/.*", "-prune", "-o"]  # .config, .mozilla… se reescriben cada minuto
    find = ["find", str(_p(args)), "-maxdepth", "4", *_prune_args(), *hidden, "-type", "f",
            "-mmin", f"-{horas * 60}", "-printf", "%T@ %TY-%Tm-%Td %TH:%TM  %p\\n"]
    cmd = " ".join(shlex.quote(x) for x in find) + " 2>/dev/null | sort -rn | cut -d' ' -f2- | head -n 40"
    out = await _run(["bash", "-c", cmd], cwd=None, timeout=20, max_out=max_out)
    body = out.splitlines()[1:]
    if not any(l.strip() for l in body) and "timeout" not in out:
        return out + f"\n(nada modificado en las últimas {horas} h)"
    return out


def _norm(t: str) -> str:
    """Minúsculas y sin acentos: 'Canción' == 'cancion'."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t.lower()) if not unicodedata.combining(c))


def _matcher(name: str):
    """Predicado sobre nombres: palabras sueltas (todas, en cualquier orden) o patrón con comodines;
    '|' separa alternativas ('*ia*|*ensayo*'). Sin distinguir mayúsculas ni acentos."""
    import fnmatch
    import re
    preds = []
    for alt in [a.strip() for a in name.split("|") if a.strip()] or ["*"]:
        if any(c in alt for c in "*?["):
            rx = re.compile(fnmatch.translate(_norm(alt)))
            preds.append(lambda n, rx=rx: bool(rx.match(n)))
        else:
            toks = [_norm(t) for t in re.split(r"[\s_\-.]+", alt) if t]
            preds.append(lambda n, toks=toks: all(t in n for t in toks))
    return lambda filename: any(p(_norm(filename)) for p in preds)


def _find_walk(root: Path, name: str, depth: int = 6) -> list[tuple[float, str]]:
    import os
    match = _matcher(name)
    hits: list[tuple[float, str]] = []
    base = len(root.parts)
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in HEAVY_DIRS and not x.startswith(".")]
        shallow = len(Path(d).parts) - base < depth
        for f, isdir in [(x, True) for x in dirs] + [(x, False) for x in files]:
            if match(f):
                full = os.path.join(d, f)
                try:
                    hits.append((os.path.getmtime(full), full + ("/" if isdir else "")))
                except OSError:
                    pass
        if not shallow:
            dirs[:] = []
    hits.sort(reverse=True)
    return hits


async def find(args: dict, max_out: int) -> str:
    import datetime as dt
    name = str(args.get("name") or "*")
    hits = await asyncio.to_thread(_find_walk, _p(args), name)
    if not hits:
        return f"[find {name!r}] (sin resultados; probar menos palabras o comodines, p. ej. \"*name*\")"
    lines = [f"{dt.datetime.fromtimestamp(m):%Y-%m-%d %H:%M}  {p}" for m, p in hits[:30]]
    return (f"[find {name!r}] {len(hits)} resultados, más recientes primero\n" + "\n".join(lines)
            + (f"\n…y {len(hits) - 30} más" if len(hits) > 30 else ""))


async def write_file(args: dict, max_out: int) -> str:
    p = _p(args)
    p.parent.mkdir(parents=True, exist_ok=True)
    content = args.get("content", "")
    if p.exists():
        p.with_suffix(p.suffix + ".orbital.bak").write_bytes(p.read_bytes())  # respaldo antes de pisar
    p.write_text(content)
    return f"Escrito {p} ({len(content)} caracteres). Respaldo previo: {p.name}.orbital.bak si existía."


async def run(args: dict, max_out: int, timeout: int = 60, sandbox_argv: list[str] | None = None) -> str:
    cwd = _p(args, "cwd")
    argv = sandbox_argv or ["bash", "-lc", args.get("command", "")]
    return await _run(argv, cwd=cwd if cwd.is_dir() else None, timeout=timeout, max_out=max_out)


async def _run(argv: list[str], cwd: Path | None, timeout: int, max_out: int) -> str:
    import os, re
    # los comandos del agente no heredan keys ni tokens del entorno de orbitald
    env = {k: v for k, v in os.environ.items()
           if not re.search(r"KEY|TOKEN|SECRET|PASSW|PWD|CREDENTIAL", k, re.I)}
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return f"[timeout tras {timeout}s]"
    text = out.decode(errors="replace")
    if len(text) > max_out:
        text = text[: max_out // 2] + "\n…[recortado]…\n" + text[-max_out // 2 :]
    return f"[código de salida {proc.returncode}]\n{text}"


REGISTRY = {
    "read_file": read_file,
    "list": list_dir,
    "grep": grep_text,
    "find": find,
    "recent": recent,
    "write_file": write_file,
    "run": run,
}
