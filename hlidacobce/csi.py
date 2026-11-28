"""Česká školní inspekce – InspIS PORTÁL (https://portal.csicr.cz): školy a školky podle obce a druhu, jejich kontakty a web.

Ověřeno naživo: vyhledávací formulář je POST na /Search/SchoolSearch s `page=1` (s page=0 vrací jen hlavičku tabulky); řádky mají odkaz
/School/{REDIZO}. Profil školy je HTML s poli „Web:“, „Email:“, „IČ:“, „RED-IZO:“, „Zřizovatel:“. Portál vyhledává podle názvu obce jako
podřetězce, proto se řádky filtrují na přesný název obce a škola se přiřadí obci jen tehdy, když sídlo její právnické osoby (podle IČ z profilu)
leží v ARES ve stejné obci."""
import html as htmllib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import ares, net
from .htmlutil import parse_html
from .util import fold, norm_ico

PORTAL = "https://portal.csicr.cz"
SEARCH_URL = PORTAL + "/Search/SchoolSearch?Length=6"
PROFILE_URL = PORTAL + "/School/{redizo}"
SRC = "Česká školní inspekce – InspIS PORTÁL"
DRUH = {"ms": "A", "zs": "B"}  # kódy druhu zařízení ve formuláři
PAGE_SIZE = 100
MAX_PAGES = 3
MAX_SCHOOLS = 40
CACHE_S = 600
_cache, _lock = {}, threading.Lock()


def _form(page, **filters):
    base = {"FilterType": "Default", "advancedFilter": "false", "pageSize": str(PAGE_SIZE), "totalFound": "0", "page": str(page),
            "a03ICO": "", "a03REDIZO": "", "a17UIVCode": "", "a03Name": "", "a03Street": "", "a03City": "", "PouzeSkolySVyplnenymProfilem": "false"}
    base.update({k: v for k, v in filters.items() if v})
    return base


def _text(fragment):
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_rows(html):
    """Řádky výsledků hledání: [{redizo, name, city, street}] a celkový počet nalezených (nebo None)."""
    m = re.search(r"Bylo nalezeno\s*<strong>\s*(\d+)\s*</strong>", html)
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        link = re.search(r'href="/School/(\d+)"[^>]*>(.*?)</a>', tr, re.S | re.I)
        if not link:
            continue
        cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)]
        rows.append({"redizo": link.group(1), "name": _text(link.group(2)), "city": cells[1] if len(cells) > 1 else "",
                     "street": cells[2] if len(cells) > 2 else ""})
    return rows, (int(m.group(1)) if m else None)


def search(**filters):
    """Vyhledá školy (a03City, a03ICO, a17UIVCode…). Vrací seznam řádků; když je nalezených víc než načtených, zkusí další stránky."""
    out, seen = [], set()
    for page in range(1, MAX_PAGES + 1):
        _, html = net.fetch_page(SEARCH_URL, timeout=25, form=_form(page, **filters))
        rows, total = parse_rows(html)
        new = [r for r in rows if r["redizo"] not in seen]
        for r in new:
            seen.add(r["redizo"])
        out += new
        if not new or total is None or len(out) >= total:
            break
    return out


def _web(value):
    v = (value or "").strip().rstrip(".,;")
    if not v or not re.search(r"\.[a-z]{2,}", v, re.I):
        return ""
    return v if re.match(r"^https?://", v, re.I) else "http://" + v


def parse_profile(html):
    """Údaje z profilu školy; chybějící pole jsou prázdná. Texty polí jsou oddělené popisky, proto se čtou z textu stránky."""
    p = parse_html(html)
    t = " ".join(" ".join(p.parts).split())

    def f(rx):
        m = re.search(rx, t)
        return m.group(1).strip() if m else ""
    return {"name": f(r"Název školy:\s*(.+?)\s+Adresa školy:"), "ico": norm_ico(f(r"IČ:\s*(\d{6,8})")), "red_izo": f(r"RED-IZO:\s*(\d{9})"),
            "web": _web(f(r"Web:\s*(\S+)")), "email": f(r"Email:\s*(\S+@\S+)"), "phone": f(r"Telefon:\s*(\+?[\d ]{6,20}?)\s+(?:Email|Web):"),
            "founder": f(r"Zřizovatel:\s*(.+?)\s+Typ zřizovatele:"), "founder_type": f(r"Typ zřizovatele:\s*(\S+)"),
            "street": f(r"Ulice:\s*(.+?)\s+Obec:"), "city": f(r"Obec:\s*(.+?)\s+Kraj:")}


def profile(redizo):
    _, html = net.fetch_page(PROFILE_URL.format(redizo=redizo), timeout=20)
    d = parse_profile(html)
    d["red_izo"] = d["red_izo"] or str(redizo)
    d["url"] = PROFILE_URL.format(redizo=redizo)
    return d


def _cached(key, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_S:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.monotonic(), val)
    return val


def by_ico(ico):
    """Profily zařízení se zadaným IČO (jedna škola může mít víc zařízení, např. ZŠ i MŠ). Prázdný seznam = IČO v portálu není."""
    ico = norm_ico(ico)

    def run():
        rows = search(a03ICO=ico)[:6]
        with ThreadPoolExecutor(max_workers=3) as pool:
            profs = list(pool.map(lambda r: profile(r["redizo"]), rows))
        return [p for p in profs if p["ico"] == ico]
    return _cached(("ico", ico), run)


def websites_by_ico(ico):
    """Adresy webu školy z jejího profilu (bez duplicit)."""
    return list(dict.fromkeys(p["web"] for p in by_ico(ico) if p["web"]))


def obec_core_name(name):
    return re.sub(r"^(statutární město|hlavní město|město|městys|obec)\s+", "", str(name or "").strip(), flags=re.I)


def _same_city(row_city, core):
    return bool(re.fullmatch(re.escape(fold(core)) + r"(\s+\d+)?", fold(row_city)))


def schools(obec_ico, kind):
    """Školy (kind='zs') nebo školky (kind='ms') v obci podle ČŠI. Řádek se přijme, když název obce sedí přesně a sídlo právnické osoby
    (IČ z profilu → ARES) je v téže obci; tím se vyloučí stejnojmenné obce. Prázdný seznam = nic nenalezeno; chyba = zdroj selhal."""
    b = ares.basic(norm_ico(obec_ico))
    core = obec_core_name(b["name"])
    rows = [r for r in search(a03City=core, a17UIVCode=DRUH[kind]) if _same_city(r["city"], core)][:MAX_SCHOOLS]

    def check(r):
        try:
            p = profile(r["redizo"])
            if not p["ico"] or ares.basic(p["ico"])["kod_obce"] != b["kod_obce"]:
                return None
        except (net.ApiError, ValueError):
            return None
        return {"ico": p["ico"], "name": r["name"], "red_izo": r["redizo"], "kinds": [kind], "web": p["web"],
                "address": ", ".join(x for x in (r["street"], r["city"]) if x), "source": "ČŠI (InspIS PORTÁL)"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        found = [x for x in pool.map(check, rows) if x]
    uniq = {}
    for x in found:
        uniq.setdefault(x["ico"], x)
    if rows and not uniq:
        raise net.ApiError("ČŠI našla zařízení v obci, ale žádné se nepodařilo spolehlivě přiřadit (profil nebo ARES nedostupný)")
    return list(uniq.values())
