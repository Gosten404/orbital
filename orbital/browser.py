"""Navegador controlado por el protocolo DevTools (CDP): abrir, leer, hacer clic, escribir, deslizar, ejecutar JS
(lo que se haría con F12), capturar pantalla y ver consola y red. Sirve para sitios con JavaScript, inicios de
sesión hechos por el usuario y para probar proyectos locales (localhost).

Usa un perfil PROPIO (data_dir/browser-profile): no toca las sesiones, contraseñas ni pestañas del navegador
diario. Brave, Chrome o Chromium; sin pantalla (servicio sin DISPLAY) arranca sin ventana.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .convert import unique
from .web import UNTRUSTED, WebError, check_url, mark

CANDIDATES = ["brave-browser", "brave", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
DOCS = """\
- browser {"op": str, ...}: navegador real (perfil propio, sin las sesiones del usuario) para páginas con JavaScript y para probar localhost. Ops:
  results (en una página de buscador abierta: título, URL y fragmento de cada resultado) · open {"url"} · read {"selector"?, "offset"?} texto visible · html {"selector"?, "offset"?} código del DOM · query {"selector"} lista elementos (tag, id, clase, texto, href/src) para elegir selectores · links {"contains"?} · images {"min_px"?} (img, srcset, fondos CSS, con medidas y conteo por tamaño)
  click {"selector" | "text" | "x","y"} · type {"selector","text","enter"?,"clear"?} · press {"key": "Enter|Tab|Escape|PageDown|ArrowDown..."} · scroll {"to"?: "top|bottom", "dy"?, "selector"?, "times"?} (times repite para cargar contenido perezoso)
  eval {"js"} ejecuta JavaScript en la página (leer o CAMBIAR el DOM/estilos, como F12) · screenshot {"selector"?, "full_page"?, "dest"?, "name"?} · console (mensajes y errores JS) · network (peticiones fallidas o 4xx/5xx) · back · forward · reload · close
  external {"browser": "firefox|brave|chrome", "url"} abre la URL en el navegador PERSONAL del usuario solo para que la vea (no devuelve contenido; Firefox no se puede controlar, solo abrir). El resto de ops acepta "browser": "brave|chrome|chromium" para elegir motor de los instalados.
  Tras click/type/scroll devuelve URL y título nuevos. Sin ventana si el servicio no tiene pantalla."""

KEYS = {"Enter": (13, "Enter", "\r"), "Tab": (9, "Tab", ""), "Escape": (27, "Escape", ""), "Backspace": (8, "Backspace", ""),
        "ArrowDown": (40, "ArrowDown", ""), "ArrowUp": (38, "ArrowUp", ""), "ArrowLeft": (37, "ArrowLeft", ""),
        "ArrowRight": (39, "ArrowRight", ""), "PageDown": (34, "PageDown", ""), "PageUp": (33, "PageUp", ""),
        "End": (35, "End", ""), "Home": (36, "Home", ""), "Space": (32, "Space", " ")}

JS_FIND = """(sel, text) => {
  if (sel) { try { return document.querySelector(sel); } catch (e) { return null; } }
  const want = (text || '').trim().toLowerCase();
  const all = document.querySelectorAll('a,button,input[type=submit],input[type=button],[role=button],label,summary,li,span,div,h1,h2,h3,td');
  let best = null;
  for (const el of all) {
    const t = (el.innerText || el.value || '').trim().toLowerCase();
    if (!t) continue;
    if (t === want) return el;
    if (t.includes(want) && (!best || t.length < (best.innerText || '').length)) best = el;
  }
  return best;
}"""


RESULTS_JS = """(() => { const bad = /(^|\\.)(duckduckgo|google|bing|brave|yahoo|startpage|apple|microsoft)\\./; const seen = new Set(), out = [];
                  for (const a of document.querySelectorAll('a[href^="http"]')) {
                    let h; try { h = new URL(a.href); } catch (e) { continue; }
                    if ((bad.test(h.hostname) && !/^\\/ck\\/a/.test(h.pathname)) || seen.has(a.href)) continue;
                    const t = (a.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (t.length < 12) continue;
                    seen.add(a.href);
                    const box = a.closest('article, li, [data-testid], .result, .g, div') || a.parentElement;
                    const sn = ((box && box.innerText) || '').replace(/\\s+/g, ' ').replace(t, '').trim().slice(0, 200);
                    out.push([t.slice(0, 110), a.href, sn]);
                  } return out.slice(0, 30); })()"""


def open_external(which: str, url: str) -> str:
    """Abre la URL en el navegador PERSONAL del usuario (Firefox, Brave, Chrome...) para que la vea él. No devuelve contenido."""
    names = {"firefox": ["firefox", "firefox-esr"], **__import__("orbital.web", fromlist=["BROWSER_NAMES"]).BROWSER_NAMES}
    exe = next((shutil.which(n) for n in names.get(which.lower(), [which]) if shutil.which(n)), None)
    if not exe:
        raise WebError(f"{which} no está instalado")
    subprocess.Popen([exe, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return f"ABIERTO en {Path(exe).name} (ventana del usuario; el contenido no vuelve al asistente): {url}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_browser(preferred: str = "") -> str | None:
    from .web import BROWSER_NAMES
    pref = [preferred] if preferred else []
    if preferred.lower() in BROWSER_NAMES:   # "brave" | "chrome" | "chromium"
        pref = BROWSER_NAMES[preferred.lower()]
    elif preferred.lower() == "firefox":
        return None   # Firefox no habla CDP: no se puede controlar con este módulo
    for name in pref + ([] if preferred.lower() in BROWSER_NAMES else CANDIDATES):
        path = shutil.which(name) if name and "/" not in name else (name if name and os.access(name, os.X_OK) else None)
        if path:
            return path
    return None


class Browser:
    def __init__(self, cfg: dict, data_dir: Path, which: str = ""):
        self.cfg = cfg
        self.which = which
        self.data_dir = data_dir
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.ws = None
        self.seq = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.reader: asyncio.Task | None = None
        self.console: list[str] = []
        self.failed: list[str] = []
        self.main_status: int | None = None
        self.loaded = asyncio.Event()
        self.headless = False
        self.lock = asyncio.Lock()
        atexit.register(self.kill)

    # ---------- ciclo de vida
    def kill(self) -> None:
        if self.reader is not None and not self.reader.done():
            try:
                self.reader.cancel()
            except RuntimeError:   # el bucle ya se cerró
                pass
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    async def ensure(self) -> None:
        if self.ws is not None and self.proc and self.proc.poll() is None:
            return
        try:
            import websockets
        except ImportError:
            raise WebError("falta el paquete websockets: pip install websockets (o reinstalar con orbital update)")
        exe = find_browser(self.which or str(self.cfg.get("browser", "")))
        if not exe:
            raise WebError("no hay navegador: instalar Brave, Chrome o Chromium (o indicar web.browser en config.toml)")
        self.port = free_port()
        headless_cfg = self.cfg.get("headless", "auto")
        env = dict(os.environ)
        disp = str(self.cfg.get("display") or "")
        if (not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY") and re.fullmatch(r":\d+", disp)
                and Path("/tmp/.X11-unix", "X" + disp[1:]).exists()):
            env["DISPLAY"] = disp   # servicio de usuario sin pantalla heredada: se usa la principal SI existe
        has_screen = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
        self.headless = headless_cfg is True or headless_cfg == "true" or (headless_cfg == "auto" and not has_screen)
        profile = self.data_dir / ("browser-profile" + (f"-{self.which}" if self.which else ""))
        profile.mkdir(parents=True, exist_ok=True)
        args = [exe, f"--remote-debugging-port={self.port}", "--remote-debugging-address=127.0.0.1", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--window-size=1280,900", "about:blank"]
        if self.headless:
            args.insert(1, "--headless=new")
        if os.geteuid() == 0:
            args.insert(1, "--no-sandbox")
        self.proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        async with httpx.AsyncClient(timeout=3) as c:
            for _ in range(60):
                if self.proc.poll() is not None:
                    raise WebError("el navegador se cerró al arrancar (¿ya hay uno abierto con ese perfil, o falta pantalla?)")
                try:
                    pages = (await c.get(f"http://127.0.0.1:{self.port}/json/list")).json()
                    page = next((p for p in pages if p.get("type") == "page"), None)
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.25)
        if not ws_url:
            self.kill()
            raise WebError("el navegador no respondió en 15 s")
        self.ws = await websockets.connect(ws_url, max_size=None, ping_interval=None)
        self.reader = asyncio.create_task(self._read())
        for dom in ("Page", "Runtime", "Network", "Log"):
            await self.send(f"{dom}.enable")
        if self.headless:   # "HeadlessChrome" en el User-Agent dispara los captchas de los buscadores
            ua = (await self.send("Browser.getVersion")).get("userAgent", "").replace("HeadlessChrome", "Chrome")
            if ua:
                await self.send("Network.setUserAgentOverride", {"userAgent": ua, "acceptLanguage": "es-MX,es;q=0.9,en;q=0.5"})

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self.pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                else:
                    await self._event(msg.get("method", ""), msg.get("params", {}))
        except Exception:  # noqa: BLE001 - conexión cerrada
            pass
        finally:
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(WebError("se perdió la conexión con el navegador"))
            self.ws = None

    async def _event(self, method: str, p: dict) -> None:
        if method == "Page.loadEventFired":
            self.loaded.set()
        elif method == "Runtime.consoleAPICalled":
            text = " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))
            self.console.append(f"[{p.get('type')}] {text[:300]}")
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            self.console.append(f"[excepción] {d.get('exception', {}).get('description', d.get('text', ''))[:300]} ({d.get('url', '')}:{d.get('lineNumber', '')})")
        elif method == "Log.entryAdded":
            e = p.get("entry", {})
            self.console.append(f"[{e.get('level')}] {e.get('text', '')[:200]} {e.get('url', '')}")
        elif method == "Network.responseReceived":
            r = p.get("response", {})
            if p.get("type") == "Document" and self.main_status is None:
                self.main_status = int(r.get("status", 0))
            if int(r.get("status", 0)) >= 400:
                self.failed.append(f"{r.get('status')} {r.get('url', '')[:200]}")
        elif method == "Network.loadingFailed" and not p.get("canceled"):
            self.failed.append(f"FALLÓ {p.get('errorText', '')} ({p.get('type', '')})")
        elif method == "Page.javascriptDialogOpening":
            self.console.append(f"[diálogo {p.get('type')}] {p.get('message', '')[:200]} (cerrado)")
            await self.send("Page.handleJavaScriptDialog", {"accept": False})
        del self.console[:-200], self.failed[:-200]

    async def send(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        if self.ws is None:
            raise WebError("el navegador no está abierto: usar op open")
        self.seq += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.seq] = fut
        await self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params or {}}))
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise WebError(f"{method} agotó {timeout:.0f} s")
        if "error" in msg:
            raise WebError(f"{method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result", {})

    async def js(self, expr: str, timeout: float = 30):
        r = await self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True,
                                                  "userGesture": True, "allowUnsafeEvalBlockedByCSP": True}, timeout)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise WebError("JavaScript: " + (d.get("exception", {}).get("description") or d.get("text", "error"))[:300])
        return r.get("result", {}).get("value")

    def fn(self, body: str, *args) -> str:
        return f"({body})(" + ",".join(json.dumps(a) for a in args) + ")"

    async def state(self) -> str:
        return await self.js("document.title + ' · ' + location.href") or ""

    async def settle(self, wait: float = 0.6) -> None:
        await asyncio.sleep(wait)
        for _ in range(20):
            if await self.js("document.readyState") == "complete":
                return
            await asyncio.sleep(0.25)

    # ---------- operaciones
    async def run(self, args: dict, max_out: int, temp_dir: Path) -> str:
        op = str(args.get("op") or "").lower()
        if not op:
            raise WebError("browser necesita 'op' (open, read, click, ...)")
        async with self.lock:
            if op == "close":
                self.kill()
                self.ws = None
                return "Navegador cerrado."
            if op == "open":
                url = await check_url(str(args.get("url") or ""), bool(self.cfg.get("allow_lan")))
                await self.ensure()
                self.loaded.clear()
                self.main_status = None
                self.console.clear()
                self.failed.clear()
                r = await self.send("Page.navigate", {"url": url})
                if r.get("errorText"):
                    raise WebError(f"no se pudo abrir {url}: {r['errorText']}")
                try:
                    await asyncio.wait_for(self.loaded.wait(), 30)
                except asyncio.TimeoutError:
                    pass
                await self.settle(0.8)
                head = await self.js("(() => { const m = n => (document.querySelector(`meta[name=\"${n}\"],meta[property=\"${n}\"]`) || {}).content || ''; "
                                     "return JSON.stringify({t: document.title, u: location.href, d: m('description') || m('og:description'), "
                                     "h1: (document.querySelector('h1') || {}).innerText || '', lm: document.lastModified}); })()")
                info = json.loads(head)
                shown = "con ventana" if not self.headless else "SIN ventana (el servicio no tiene pantalla)"
                return mark(f"ABIERTO {info['u']} (HTTP {self.main_status or '?'}, {shown})\nTítulo: {info['t']}\nh1: {info['h1'][:120]}\n"
                            f"Descripción: {info['d'][:200]}\nÚltima modificación declarada por el documento: {info['lm']}")
            await self.ensure()
            if op in ("read", "html"):
                sel = args.get("selector")
                expr = self.fn("(sel, html) => { const el = sel ? document.querySelector(sel) : (html ? document.documentElement : document.body);"
                               " if (!el) return null; return html ? el.outerHTML : el.innerText; }", sel, op == "html")
                text = await self.js(expr)
                if text is None:
                    raise WebError(f"no existe el selector {sel!r}")
                off = max(0, int(args.get("offset", 0) or 0))
                chunk = text[off:off + max_out]
                more = f"\n…[{len(text) - off - len(chunk)} caracteres más: offset {off + len(chunk)}]" if len(text) > off + len(chunk) else ""
                return mark(f"{await self.state()}\n{chunk}{more}")
            if op == "query":
                rows = await self.js(self.fn("sel => [...document.querySelectorAll(sel)].slice(0, 25).map(e => ({tag: e.tagName.toLowerCase(), id: e.id, cls: String(e.className || '').slice(0, 60),"
                                             " text: (e.innerText || e.value || '').trim().slice(0, 70), href: e.href || e.src || '', n: e.querySelectorAll('*').length}))", args.get("selector") or "*"))
                total = await self.js(self.fn("sel => document.querySelectorAll(sel).length", args.get("selector") or "*"))
                lines = [f"{total} elementos para {args.get('selector')!r}:"]
                lines += [f"- <{r['tag']}{'#' + r['id'] if r['id'] else ''}{'.' + r['cls'].split()[0] if r['cls'] else ''}> {r['text']!r} {r['href']}" for r in rows]
                return mark("\n".join(lines))
            if op == "results":
                from .web import decode_redirect
                rows = [(t, decode_redirect(h), sn) for t, h, sn in await self.js(RESULTS_JS)]
                return mark(f"{len(rows)} resultados:\n" + "\n".join(f"{i}. {t} — {urlparse(h).hostname}\n   {h}\n   {sn}" for i, (t, h, sn) in enumerate(rows, 1)))
            if op == "links":
                needle = str(args.get("contains") or "").lower()
                rows = await self.js("[...document.querySelectorAll('a[href]')].map(a => [a.innerText.trim().slice(0, 80), a.href])")
                seen, out = set(), []
                for t, h in rows:
                    if h in seen or (needle and needle not in h.lower() and needle not in t.lower()):
                        continue
                    seen.add(h)
                    out.append(f"- {t or '(sin texto)'} -> {h}")
                return mark(f"{len(out)} enlaces" + (f" con {needle!r}" if needle else "") + "\n" + "\n".join(out[:60]))
            if op == "images":
                min_px = int(args.get("min_px", 0) or 0)
                rows = await self.js("""(() => { const seen = new Map();
                  for (const i of document.images) { const u = i.currentSrc || i.src; if (u && !u.startsWith('data:')) seen.set(u, [i.naturalWidth, i.naturalHeight, i.alt || '']); }
                  for (const e of document.querySelectorAll('*')) { const b = getComputedStyle(e).backgroundImage; const m = b && b.match(/url\\(["']?([^"')]+)/);
                    if (m && !m[1].startsWith('data:') && !seen.has(m[1])) seen.set(m[1], [0, 0, 'fondo CSS']); }
                  return [...seen.entries()].map(([u, v]) => [u, ...v]); })()""")
                from collections import Counter
                def cls(w, h):
                    s = max(w, h)
                    return "sin_medida" if not s else "iconos(<64)" if s < 64 else "pequeñas(<300)" if s < 300 else "medianas(<1000)" if s < 1000 else "grandes"
                rows = [r for r in rows if not min_px or max(r[1], r[2]) >= min_px or not max(r[1], r[2])]
                cnt = Counter(cls(r[1], r[2]) for r in rows)
                top = sorted(rows, key=lambda r: r[1] * r[2], reverse=True)[:15]
                return mark(f"{len(rows)} imágenes en la página: {dict(cnt)}\nlas mayores:\n" + "\n".join(f"- {r[1]}x{r[2]} {r[0]}" for r in top))
            if op == "click":
                sel, text = args.get("selector"), args.get("text")
                if args.get("x") is not None and args.get("y") is not None:
                    x, y = float(args["x"]), float(args["y"])
                else:
                    if not (sel or text):
                        raise WebError("click necesita selector, text o x,y")
                    box = await self.js(f"(() => {{ const el = ({JS_FIND})({json.dumps(sel)}, {json.dumps(text)}); if (!el) return null;"
                                        " el.scrollIntoView({block: 'center', inline: 'center'}); const r = el.getBoundingClientRect();"
                                        " return [r.x + r.width / 2, r.y + r.height / 2, r.width, r.height]; })()")
                    if not box or not box[2] or not box[3]:
                        raise WebError(f"no se encontró o no es visible: {sel or text!r}")
                    x, y = box[0], box[1]
                before = await self.state()
                for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                    await self.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})
                await self.settle()
                after = await self.state()
                return mark(f"CLIC en {sel or text or (x, y)!r} -> " + (after if after != before else "(la página no cambió de URL ni título)"))
            if op == "type":
                sel = args.get("selector")
                if not sel:
                    raise WebError("type necesita selector")
                ok = await self.js(self.fn("(sel, clear) => { const el = document.querySelector(sel); if (!el) return false; el.scrollIntoView({block: 'center'}); el.focus();"
                                           " if (clear && 'value' in el) { el.value = ''; el.dispatchEvent(new Event('input', {bubbles: true})); } return true; }", sel, bool(args.get("clear"))))
                if not ok:
                    raise WebError(f"no existe el selector {sel!r}")
                await self.send("Input.insertText", {"text": str(args.get("text", ""))})
                if args.get("enter"):
                    await self.key("Enter")
                    await self.settle()
                return mark(f"ESCRITO en {sel}: {await self.state()}")
            if op == "press":
                await self.key(str(args.get("key") or "Enter"))
                await self.settle(0.4)
                return mark(f"TECLA {args.get('key', 'Enter')}: {await self.state()}")
            if op == "scroll":
                times = max(1, min(int(args.get("times", 1) or 1), 30))
                heights = []
                for _ in range(times):
                    if args.get("selector"):
                        await self.js(self.fn("sel => { const e = document.querySelector(sel); if (e) e.scrollIntoView({block: 'center'}); }", args["selector"]))
                    elif args.get("to") == "top":
                        await self.js("window.scrollTo(0, 0)")
                    elif args.get("to") == "bottom" or not args.get("dy"):
                        await self.js("window.scrollTo(0, document.documentElement.scrollHeight)")
                    else:
                        await self.js(self.fn("dy => window.scrollBy(0, dy)", int(args["dy"])))
                    await asyncio.sleep(0.7 if times > 1 else 0.2)
                    heights.append(await self.js("document.documentElement.scrollHeight"))
                pos = await self.js("[Math.round(scrollY), document.documentElement.scrollHeight, innerHeight]")
                grew = f"; alto de página {heights[0]} -> {heights[-1]}" if len(heights) > 1 and heights[0] != heights[-1] else ""
                return f"SCROLL posición {pos[0]} de {pos[1]} (ventana {pos[2]}){grew}"
            if op == "eval":
                val = await self.js(str(args.get("js") or ""))
                text = json.dumps(val, ensure_ascii=False, default=str) if not isinstance(val, str) else val
                return mark(f"JS -> {text[:max_out]}" + ("…[recortado]" if len(text) > max_out else ""))
            if op == "screenshot":
                params: dict = {"format": "png"}
                if args.get("selector"):
                    box = await self.js(self.fn("sel => { const e = document.querySelector(sel); if (!e) return null; e.scrollIntoView({block: 'center'}); const r = e.getBoundingClientRect();"
                                                " return [r.x + scrollX, r.y + scrollY, r.width, r.height]; }", args["selector"]))
                    if not box:
                        raise WebError(f"no existe el selector {args['selector']!r}")
                    params["clip"] = {"x": box[0], "y": box[1], "width": box[2], "height": box[3], "scale": 1}
                    params["captureBeyondViewport"] = True
                elif args.get("full_page"):
                    m = await self.send("Page.getLayoutMetrics")
                    cs = m.get("cssContentSize") or m["contentSize"]
                    params["clip"] = {"x": 0, "y": 0, "width": cs["width"], "height": min(cs["height"], 16000), "scale": 1}
                    params["captureBeyondViewport"] = True
                data = base64.b64decode((await self.send("Page.captureScreenshot", params, 60))["data"])
                folder = Path(args["dest"]).expanduser() if args.get("dest") else temp_dir
                folder.mkdir(parents=True, exist_ok=True)
                stem = re.sub(r"[^\w.-]+", "_", str(args.get("name") or f"captura_{int(time.time())}")).removesuffix(".png")
                out = unique(folder / f"{stem}.png")
                out.write_bytes(data)
                return f"CAPTURA {out} ({len(data) / 1000:.0f} kB)"
            if op == "console":
                rows = self.console[-30:]
                if args.get("clear"):
                    self.console.clear()
                return mark(f"{len(rows)} mensajes de consola:\n" + "\n".join(rows) if rows else "(consola sin mensajes ni errores)")
            if op == "network":
                rows = self.failed[-30:]
                return mark(f"{len(rows)} peticiones fallidas o con error HTTP:\n" + "\n".join(rows) if rows else "(sin peticiones fallidas)")
            if op in ("back", "forward", "reload"):
                self.loaded.clear()
                if op == "reload":
                    await self.send("Page.reload")
                else:
                    hist = await self.send("Page.getNavigationHistory")
                    i = hist["currentIndex"] + (-1 if op == "back" else 1)
                    if not 0 <= i < len(hist["entries"]):
                        raise WebError("no hay más historial en esa dirección")
                    await self.send("Page.navigateToHistoryEntry", {"entryId": hist["entries"][i]["id"]})
                try:
                    await asyncio.wait_for(self.loaded.wait(), 20)
                except asyncio.TimeoutError:
                    pass
                await self.settle()
                return mark(await self.state())
            raise WebError(f"op desconocida: {op} (open, read, html, query, links, images, click, type, press, scroll, eval, screenshot, console, network, back, forward, reload, close)")

    async def serp(self, url: str, engine: str, n: int) -> list[dict]:
        """Abre la página de resultados de un buscador y devuelve [{title, url, snippet}]."""
        from .web import BLOCKED_RX, decode_redirect
        async with self.lock:
            await self.ensure()
            self.loaded.clear()
            await self.send("Page.navigate", {"url": await check_url(url, bool(self.cfg.get("allow_lan")))})
            try:
                await asyncio.wait_for(self.loaded.wait(), 25)
            except asyncio.TimeoutError:
                pass
            await self.settle(0.8)
            peek = str(await self.js("location.href + ' ' + (document.body ? document.body.innerText.slice(0, 700) : '')") or "")
            if BLOCKED_RX.search(peek):
                raise WebError(f"{engine} pidió verificación (captcha): bloqueado para consultas automáticas")
            rows = await self.js(RESULTS_JS)
        out = [{"title": t, "url": decode_redirect(h), "snippet": sn} for t, h, sn in rows or []]
        if not out:
            raise WebError(f"{engine} no devolvió resultados reconocibles")
        return out[:n]

    async def key(self, name: str) -> None:
        code, key, text = KEYS.get(name, (0, name, name if len(name) == 1 else ""))
        base = {"key": key, "code": key, "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
        await self.send("Input.dispatchKeyEvent", {**base, "type": "keyDown", **({"text": text} if text else {})})
        await self.send("Input.dispatchKeyEvent", {**base, "type": "keyUp"})
