"""Calificación de resultados de búsqueda: 1 a 5 estrellas.

Sistema aparte y determinista (sin modelo): puntúa 21 parámetros entre 0 y 1, los pondera según lo que la
tarea NECESITA (libro oficial, noticia reciente, archivo PDF...) y devuelve estrellas con el desglose.

Honestidad: los pesos y los niveles de confianza por dominio son criterio de diseño, NO están calibrados con
datos. Sirven para ordenar y descartar lo evidentemente malo; no son una medida objetiva de verdad.
Los parámetros de contenido (fechas, autor, idioma) solo se conocen tras leer la página (rate_deep): sin eso
valen 0.5 (neutro) y el resultado se marca como «sin leer».
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlparse

PARAMS = [   # (clave, grupo, descripción)
    ("source_tier", "fiabilidad", "tipo de sitio: gobierno/universidad/editorial vs agregador, foro o spam"),
    ("title_coverage", "relevancia", "términos de la consulta presentes en el título"),
    ("snippet_coverage", "relevancia", "términos de la consulta presentes en el fragmento"),
    ("phrase_match", "relevancia", "frases entre comillas aparecen tal cual"),
    ("entity_match", "relevancia", "nombres propios (autor, institución, obra) presentes"),
    ("url_match", "relevancia", "términos clave en la ruta de la URL"),
    ("filetype_match", "formato", "el formato pedido (pdf, docx...) coincide"),
    ("direct_link", "formato", "enlace directo al archivo, no una página intermedia"),
    ("institution_match", "fiabilidad", "el dominio pertenece a la institución nombrada (unam → unam.mx)"),
    ("https", "fiabilidad", "conexión cifrada"),
    ("url_cleanliness", "fiabilidad", "URL corta y sin rastreadores ni parámetros opacos"),
    ("spam_signals", "fiabilidad", "acortadores, TLD de spam, guiones y números en exceso"),
    ("engine_agreement", "consenso", "cuántos buscadores lo devolvieron"),
    ("best_rank", "consenso", "mejor posición en algún buscador"),
    ("rank_stability", "consenso", "posiciones parecidas entre buscadores"),
    ("freshness", "contenido", "antigüedad frente a lo que la tarea necesita"),
    ("date_declared", "contenido", "la página declara fecha de publicación o actualización"),
    ("author_declared", "contenido", "la página declara autor o institución"),
    ("snippet_quality", "contenido", "fragmento informativo, no vacío ni clickbait"),
    ("language_match", "contenido", "idioma de la página = idioma de la consulta"),
    ("access_friction", "contenido", "sin muro de registro, pago ni «descargar gratis» dudoso"),
]
assert len(PARAMS) == 21
KEYS = [k for k, _, _ in PARAMS]
DEEP = {"freshness", "date_declared", "author_declared", "language_match"}   # solo se conocen leyendo la página

STOP = set("de la el los las un una unos unas y o u en del al por para con sin sobre que se su sus es lo como mas pero the of and in to for a an on at by from".split())
FILETYPES = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "epub", "txt", "csv", "zip", "mp3", "mp4", "png", "jpg", "jpeg"}
SHORTENERS = {"bit.ly", "t.co", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "cutt.ly", "rb.gy", "shorturl.at"}
SPAM_TLD = {"xyz", "top", "click", "loan", "work", "gq", "tk", "ml", "cf", "ga", "buzz", "icu", "rest", "monster"}
AGGREGATORS = {"scribd.com": 0.3, "slideshare.net": 0.35, "coursehero.com": 0.2, "studocu.com": 0.3, "pdfcoffee.com": 0.25, "docplayer.net": 0.25,
               "docplayer.es": 0.25, "vdocuments.mx": 0.25, "vdocuments.site": 0.25, "dokumen.pub": 0.25, "pdfdrive.com": 0.2, "yumpu.com": 0.3,
               "pinterest.com": 0.25, "quora.com": 0.4, "reddit.com": 0.4, "facebook.com": 0.3, "tiktok.com": 0.2, "youtube.com": 0.5,
               "blogspot.com": 0.35, "wordpress.com": 0.4, "medium.com": 0.5, "academia.edu": 0.5, "researchgate.net": 0.6}
KNOWN = {"wikipedia.org": 0.8, "wikimedia.org": 0.8, "arxiv.org": 0.85, "archive.org": 0.6, "github.com": 0.7, "stackoverflow.com": 0.75,
         "openverse.org": 0.7, "who.int": 0.95, "un.org": 0.95, "nih.gov": 0.97, "doi.org": 0.9, "springer.com": 0.85, "sciencedirect.com": 0.85,
         "nature.com": 0.9, "jstor.org": 0.85, "mercadolibre.com.mx": 0.5, "amazon.com": 0.5, "amazon.com.mx": 0.5}
RECENT_RX = re.compile(r"\b(reciente|recientes|actual|actuales|hoy|ultim[oa]s?|nuev[oa]s?|202\d|latest|news|noticias?|precio|version)\b", re.I)
OFFICIAL_RX = re.compile(r"\b(oficial|libro|manual|norma|ley|reglamento|tesis|apuntes|documentaci[oó]n|paper|articulo|art[ií]culo|gu[ií]a)\b", re.I)
FRICTION_RX = re.compile(r"(descarga gratis|descargar gratis|free download|sin registro|crack|keygen|login|iniciar sesi[oó]n|suscr[ií]bete|subscribe to (read|download)|premium|unlock)", re.I)
CLICKBAIT_RX = re.compile(r"(no creer[aá]s|increíble|increible|you won't believe|top \d+|los mejores \d+|truco|secreto|gratis!!)", re.I)
INSTITUTIONS = {"unam": ["unam.mx"], "ipn": ["ipn.mx"], "mit": ["mit.edu"], "harvard": ["harvard.edu"], "stanford": ["stanford.edu"],
                "conacyt": ["conacyt.mx", "secihti.mx"], "sep": ["sep.gob.mx"], "inegi": ["inegi.org.mx"], "oms": ["who.int"], "onu": ["un.org"]}


def fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


def words(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9ñ]+", fold(s)) if w not in STOP and len(w) > 1]


@dataclass
class Need:
    terms: list[str]
    phrases: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    filetype: str = ""
    institutions: list[str] = field(default_factory=list)
    wants_recent: bool = False
    wants_official: bool = False
    lang: str = "es"


def parse_need(query: str, task: str = "") -> Need:
    """Qué necesita la tarea, deducido de la consulta (con sus operadores) y del texto de la tarea."""
    q = query or ""
    phrases = [fold(p) for p in re.findall(r'"([^"]{3,})"', q)] or [fold(p) for p in re.findall(r'"([^"]{3,})"', task or "")]
    ft = re.search(r"filetype:(\w+)", q, re.I)
    plain = re.sub(r'"[^"]*"|\b\w+:\S+|(?<!\w)-\w+', " ", q)
    ents = [fold(e) for e in re.findall(r"\b[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}(?:\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,})*", plain)]
    for m in re.finditer(r"\b(?:publicad[oa]s?|escrit[oa]s?|autor(?:ía)?|de(?:l)? autor)\s+(?:por\s+|:\s*)?((?:[a-záéíóúñ]{3,}\s+){1,3}?[a-záéíóúñ]{3,})(?:\s+[a-z]\b\.?)?(?=\s+(?:en|y|que|como|con|para|del?|a)\b|[.,;\n]|$)", f"{task or ''}", re.I):
        e = fold(m.group(1)).strip()
        if e and e not in ents:
            ents.append(e)
    low = fold(f"{q} {task}")
    inst = [k for k in INSTITUTIONS if re.search(rf"\b{k}\b", low)]
    filetype = (ft.group(1).lower() if ft else "")
    if not filetype:
        m = re.search(r"\b(?:en formato|formato)\s+(\w+)|\b(pdf|docx|epub)\b", task or q, re.I)
        filetype = ((m.group(1) or m.group(2)) if m else "").lower()
    if filetype not in FILETYPES:
        filetype = ""
    lang = "en" if len([w for w in words(q) if w in {"the", "of", "and", "how", "what"}]) >= 2 else "es"
    return Need(terms=list(dict.fromkeys(words(plain) + [w for p in phrases for w in words(p)])), phrases=phrases, entities=ents, filetype=filetype,
                institutions=inst, wants_recent=bool(RECENT_RX.search(q + " " + (task or ""))),
                wants_official=bool(OFFICIAL_RX.search(q + " " + (task or ""))), lang=lang)


def weights(need: Need) -> dict[str, float]:
    """Pesos según la necesidad. Suman lo que sumen: se normalizan al final."""
    w = {"source_tier": 3.0, "title_coverage": 2.5, "snippet_coverage": 1.5, "phrase_match": 1.5, "entity_match": 2.0, "url_match": 1.0,
         "filetype_match": 0.5, "direct_link": 0.5, "institution_match": 0.5, "https": 0.4, "url_cleanliness": 0.6, "spam_signals": 1.2,
         "engine_agreement": 1.6, "best_rank": 1.0, "rank_stability": 0.4, "freshness": 0.3, "date_declared": 0.3, "author_declared": 0.4,
         "snippet_quality": 0.6, "language_match": 0.6, "access_friction": 1.2}
    if need.filetype:
        w.update(filetype_match=2.5, direct_link=1.5)
    if need.institutions:
        w["institution_match"] = 2.5
    if need.wants_official:
        w.update(source_tier=4.0, author_declared=1.0, date_declared=0.6)
    if need.wants_recent:
        w.update(freshness=3.0, date_declared=1.2)
    if not need.phrases:
        w["phrase_match"] = 0.0
    if not need.entities:
        w["entity_match"] = 0.0
    return w


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _base(host: str, table: dict) -> str | None:
    return next((d for d in table if host == d or host.endswith("." + d)), None)


def source_tier(host: str) -> tuple[float, str]:
    if host in SHORTENERS:
        return 0.1, "acortador de enlaces"
    if re.search(r"\.(gob|gov)(\.\w{2})?$|\.(edu)(\.\w{2})?$|\.ac\.\w{2}$|\.mil$", host):
        return 0.95, "sitio gubernamental o universitario"
    inst = next((d for ds in INSTITUTIONS.values() for d in ds if host == d or host.endswith("." + d)), None)
    if inst:
        return 0.9, f"institución conocida ({inst})"
    k = _base(host, AGGREGATORS)
    if k:
        return AGGREGATORS[k], f"agregador/foro ({k})"
    k = _base(host, KNOWN)
    if k:
        return KNOWN[k], f"sitio conocido ({k})"
    tld = host.rsplit(".", 1)[-1] if "." in host else ""
    if tld in SPAM_TLD:
        return 0.2, f"TLD de spam (.{tld})"
    if tld == "org" or host.endswith(".org.mx"):
        return 0.6, "organización (.org)"
    if re.match(r"^(\d{1,3}\.){3}\d{1,3}$", host):
        return 0.15, "IP sin dominio"
    return 0.5, "sitio comercial genérico"


def _coverage(terms: list[str], text: str) -> float:
    if not terms:
        return 0.5
    t = fold(text)
    return sum(1 for w in terms if re.search(rf"\b{re.escape(w)}", t)) / len(terms)


def score_params(r: dict, need: Need, deep: dict | None = None) -> dict[str, float]:
    """r: {title,url,snippet,ranks:{motor:posición}}. deep: {published, modified, author, lang, size_mb} si se leyó la página."""
    url, title, snip = r.get("url", ""), r.get("title", ""), r.get("snippet", "")
    u = urlparse(url)
    host = _host(url)
    path = fold(unquote(u.path))
    ranks = r.get("ranks") or {}
    out: dict[str, float] = {}
    out["source_tier"] = source_tier(host)[0]
    out["title_coverage"] = _coverage(need.terms, title)
    out["snippet_coverage"] = _coverage(need.terms, snip)
    hay = fold(f"{title} {snip} {unquote(url)}")
    out["phrase_match"] = (sum(1 for p in need.phrases if p in hay) / len(need.phrases)) if need.phrases else 0.5
    out["entity_match"] = (sum(1 for e in need.entities if all(tok in hay for tok in e.split())) / len(need.entities)) if need.entities else 0.5
    out["url_match"] = min(1.0, 2 * _coverage(need.terms, path + " " + host.replace(".", " "))) if need.terms else 0.5
    ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    if need.filetype:
        out["filetype_match"] = 1.0 if ext == need.filetype else (0.5 if need.filetype in fold(url) else 0.1)
        out["direct_link"] = 1.0 if ext == need.filetype else 0.2
    else:
        out["filetype_match"] = 0.5
        out["direct_link"] = 0.5
    if need.institutions:
        doms = [d for k in need.institutions for d in INSTITUTIONS[k]]
        out["institution_match"] = 1.0 if any(host == d or host.endswith("." + d) for d in doms) else 0.2
    else:
        out["institution_match"] = 0.5
    out["https"] = 1.0 if u.scheme == "https" else 0.3
    q = parse_qs(u.query)
    junk = sum(1 for k in q if re.match(r"(utm_|fbclid|gclid|ref|sid|session|token|track)", k))
    out["url_cleanliness"] = max(0.0, 1.0 - 0.25 * junk - (0.2 if len(url) > 180 else 0) - (0.2 if len(q) > 4 else 0))
    spam = 1.0
    if host in SHORTENERS:
        spam -= 0.6
    if host.rsplit(".", 1)[-1] in SPAM_TLD:
        spam -= 0.5
    if host.count("-") >= 3:
        spam -= 0.3
    if len(re.findall(r"\d", host)) >= 4:
        spam -= 0.3
    out["spam_signals"] = max(0.0, spam)
    n = len(ranks)
    out["engine_agreement"] = {0: 0.3, 1: 0.4, 2: 0.75}.get(n, 1.0)
    best = min(ranks.values()) if ranks else 10
    out["best_rank"] = max(0.0, 1.0 - (best - 1) / 10)
    out["rank_stability"] = (1.0 if max(ranks.values()) - min(ranks.values()) <= 2 else 0.6 if max(ranks.values()) - min(ranks.values()) <= 5 else 0.3) if n > 1 else 0.5
    d = deep or {}
    pub = d.get("modified") or d.get("published")
    if pub:
        age = _age_years(pub)
        if need.wants_recent:
            out["freshness"] = 1.0 if age <= 0.5 else 0.7 if age <= 1.5 else 0.4 if age <= 3 else 0.1
        else:
            out["freshness"] = 0.6 if age <= 15 else 0.5   # lo atemporal casi no envejece
        out["date_declared"] = 1.0
    else:
        out["freshness"] = 0.5
        out["date_declared"] = 0.5 if not deep else 0.2
    out["author_declared"] = (1.0 if d.get("author") else 0.2) if deep else 0.5
    out["language_match"] = ((1.0 if (d.get("lang") or "").lower().startswith(need.lang) else 0.3) if d.get("lang") else 0.5)
    sq = 0.5
    if snip:
        sq = 0.3 if len(snip) < 40 else 0.9 if len(snip) >= 100 else 0.65
        if CLICKBAIT_RX.search(title + " " + snip):
            sq -= 0.3
    else:
        sq = 0.2
    out["snippet_quality"] = max(0.0, sq)
    fr = 1.0
    if FRICTION_RX.search(f"{title} {snip} {url}"):
        fr -= 0.5
    if _base(host, AGGREGATORS):
        fr -= 0.3
    out["access_friction"] = max(0.0, fr)
    if d.get("size_mb") and need.filetype == "pdf":   # PDF enorme = probablemente escaneo sin texto
        out["direct_link"] = min(out["direct_link"], 0.6 if d["size_mb"] > 30 else out["direct_link"])
    return out


def _age_years(date_str: str) -> float:
    m = re.search(r"(\d{4})-(\d{2})(?:-(\d{2}))?", date_str)
    if not m:
        m2 = re.search(r"\b(19|20)\d{2}\b", date_str)
        if not m2:
            return 5.0
        y, mo = int(m2.group(0)), 6
    else:
        y, mo = int(m.group(1)), int(m.group(2))
    now = datetime.now(timezone.utc)
    return max(0.0, (now.year - y) + (now.month - mo) / 12)


def stars_from(score: float) -> int:
    return 1 if score < 0.35 else 2 if score < 0.50 else 3 if score < 0.62 else 4 if score < 0.74 else 5


def rate(r: dict, need: Need, deep: dict | None = None) -> dict:
    p = score_params(r, need, deep)
    w = weights(need)
    tot = sum(w.values())
    score = sum(p[k] * w[k] for k in KEYS) / tot
    stars = stars_from(score)
    host = _host(r.get("url", ""))
    tier, why_tier = source_tier(host)
    caps = []
    if tier <= 0.25 and stars > 2:
        stars, _ = 2, caps.append(f"tope 2★: fuente poco fiable ({why_tier})")
    if need.filetype and p["filetype_match"] <= 0.1 and stars > 3:
        stars, _ = 3, caps.append(f"tope 3★: no es {need.filetype}")
    if need.entities and need.wants_official and p["entity_match"] == 0 and stars > 3:
        stars, _ = 3, caps.append("tope 3★: el autor/obra pedido no aparece")
    if p["spam_signals"] <= 0.4 and stars > 2:
        stars, _ = 2, caps.append("tope 2★: señales de spam")
    if not deep and stars == 5:   # 5★ exige haber leído la página (fechas, autor, idioma)
        stars = 4
        caps.append("tope 4★ hasta leer la página")
    contrib = sorted(((p[k] - 0.5) * w[k] / tot, k) for k in KEYS if w[k] > 0)
    down = [k for c, k in contrib[:3] if c < -0.01]
    up = [k for c, k in contrib[::-1][:3] if c > 0.01]
    return {"stars": stars, "score": round(score, 3), "params": {k: round(v, 2) for k, v in p.items()}, "weights": w,
            "up": up, "down": down, "caps": caps, "tier": why_tier, "deep": bool(deep)}


def label(rt: dict) -> str:
    s = rt["stars"]
    txt = "★" * s + "☆" * (5 - s)
    bits = []
    if rt["up"]:
        bits.append("+" + ",".join(rt["up"][:2]))
    if rt["down"]:
        bits.append("-" + ",".join(rt["down"][:2]))
    bits += rt["caps"][:1]
    return f"{txt} {s}/5 · {rt['tier']}" + (" · " + " ".join(bits) if bits else "") + ("" if rt["deep"] else " · sin leer")


def explain(rt: dict) -> str:
    lines = [label(rt), f"puntuación {rt['score']} (0-1)"]
    for k, g, d in PARAMS:
        lines.append(f"  {rt['params'][k]:.2f} × {rt['weights'][k]:.1f}  {k} [{g}]: {d}")
    return "\n".join(lines)
