"""Etapa 1: Extração de empresas via Outscraper (Google Maps) ou Overpass API (OpenStreetMap)."""

import logging
import math
import re
import unicodedata
from typing import Any
import pandas as pd
import requests

from .cache import PipelineCache

logger = logging.getLogger("b2b_pipeline.extractor")

OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSM_HEADERS = {
    "User-Agent": "b2b_lead_pipeline/2.1",
    "Accept": "application/json, */*",
}


def _strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


# Chaves sem acento para matching robusto em português
CATEGORY_TO_OSM_TAGS: dict[str, list[tuple[str, str]]] = {
    "odont": [("amenity", "dentist")],
    "dentist": [("amenity", "dentist")],
    "clinica": [("amenity", "clinic"), ("amenity", "doctors")],
    "medic": [("amenity", "clinic"), ("amenity", "doctors")],
    "saude": [("amenity", "clinic"), ("amenity", "doctors")],
    "veterinar": [("amenity", "veterinary")],
    "pet": [("shop", "pet"), ("amenity", "veterinary")],
    "fisioterap": [("healthcare", "physiotherapist"), ("amenity", "clinic")],
    "psicolog": [("healthcare", "psychotherapist"), ("amenity", "clinic")],
    "estetic": [("shop", "beauty")],
    "beleza": [("shop", "beauty"), ("shop", "hairdresser")],
    "salao": [("shop", "hairdresser"), ("shop", "beauty")],
    "cabeleir": [("shop", "hairdresser")],
    "barbear": [("shop", "hairdresser")],
    "farmac": [("amenity", "pharmacy")],
    "drogaria": [("amenity", "pharmacy")],
    "otica": [("shop", "optician")],
    "restauran": [("amenity", "restaurant")],
    "pizzar": [("amenity", "restaurant"), ("amenity", "fast_food")],
    "hamburguer": [("amenity", "fast_food"), ("amenity", "restaurant")],
    "lanchonete": [("amenity", "fast_food"), ("amenity", "cafe")],
    "cafe": [("amenity", "cafe")],
    "padaria": [("shop", "bakery")],
    "confeitaria": [("shop", "bakery"), ("shop", "pastry")],
    "supermercado": [("shop", "supermarket")],
    "mercado": [("shop", "supermarket"), ("shop", "convenience")],
    "academia": [("leisure", "fitness_centre")],
    "pilates": [("leisure", "fitness_centre"), ("leisure", "sports_centre")],
    "escola": [("amenity", "school")],
    "autoescola": [("amenity", "driving_school")],
    "hotel": [("tourism", "hotel")],
    "pousada": [("tourism", "guest_house"), ("tourism", "hotel")],
    "advoc": [("office", "lawyer")],
    "juridic": [("office", "lawyer")],
    "contab": [("office", "accountant")],
    "imobil": [("office", "estate_agent")],
    "arquitet": [("office", "architect")],
    "engenhar": [("office", "engineer"), ("office", "company")],
    "construtor": [("office", "company"), ("office", "engineer")],
    "tecnologia": [("office", "it"), ("office", "company")],
    "software": [("office", "it"), ("office", "company")],
    "marketing": [("office", "advertising_agency"), ("office", "company")],
    "agencia": [("office", "advertising_agency"), ("office", "company")],
    "industr": [("man_made", "works"), ("office", "company"), ("industrial", "factory")],
    "fabrica": [("man_made", "works"), ("industrial", "factory")],
    "metalurg": [("craft", "metal_construction"), ("office", "company")],
    "marcenar": [("craft", "carpenter"), ("shop", "furniture")],
    "moveis": [("shop", "furniture")],
    "mecanic": [("shop", "car_repair")],
    "oficina": [("shop", "car_repair")],
    "borrachar": [("shop", "tyres"), ("shop", "car_repair")],
    "lava jato": [("amenity", "car_wash")],
    "roupa": [("shop", "clothes")],
    "moda": [("shop", "clothes")],
    "construcao": [("shop", "hardware"), ("shop", "doityourself")],
    "ferragem": [("shop", "hardware")],
}

OSM_CATEGORY_PT_BR: dict[str, str] = {
    "dentist": "clínicas odontológicas",
    "clinic": "clínicas médicas",
    "doctors": "consultórios médicos",
    "veterinary": "clínicas veterinárias",
    "pet": "pet shops",
    "physiotherapist": "clínicas de fisioterapia",
    "psychotherapist": "consultórios de psicologia",
    "beauty": "clínicas de estética e beleza",
    "hairdresser": "salões de beleza e barbearias",
    "pharmacy": "farmácias",
    "optician": "óticas",
    "restaurant": "restaurantes",
    "fast_food": "lanchonetes e restaurantes",
    "cafe": "cafeterias",
    "bakery": "padarias",
    "pastry": "confeitarias",
    "supermarket": "supermercados",
    "convenience": "mercados locais",
    "fitness_centre": "academias",
    "sports_centre": "centros esportivos",
    "school": "escolas",
    "language_school": "escolas de idiomas",
    "driving_school": "autoescolas",
    "hotel": "hotéis",
    "guest_house": "pousadas",
    "lawyer": "escritórios de advocacia",
    "accountant": "escritórios de contabilidade",
    "estate_agent": "imobiliárias",
    "architect": "escritórios de arquitetura",
    "engineer": "escritórios de engenharia",
    "it": "empresas de tecnologia",
    "advertising_agency": "agências de marketing",
    "company": "empresas locais",
    "works": "indústrias",
    "factory": "indústrias",
    "metal_construction": "metalúrgicas",
    "carpenter": "marcenarias",
    "furniture": "lojas de móveis",
    "car_repair": "oficinas mecânicas",
    "tyres": "auto centers e borracharias",
    "car_wash": "lava-jatos",
    "clothes": "lojas de moda",
    "hardware": "lojas de materiais e ferragens",
    "doityourself": "lojas de materiais de construção",
    "shop": "comércios locais",
}


def humanize_osm_category(raw_category: str | None) -> str:
    """Converte tags cruas do OSM (ex.: 'car_repair', 'dentist') para rótulos naturais em PT-BR."""
    if not raw_category or not isinstance(raw_category, str):
        return "negócios locais"
    cleaned = raw_category.strip()
    if not cleaned or cleaned.lower() == "nan":
        return "negócios locais"
    lowered = cleaned.lower()
    if lowered in OSM_CATEGORY_PT_BR:
        return OSM_CATEGORY_PT_BR[lowered]
    if "_" in cleaned:
        return cleaned.replace("_", " ").strip()
    return cleaned


def resolve_source(requested_source: str, outscraper_api_key: str | None) -> str:
    """Resolve a fonte efetiva de extração ('outscraper' ou 'overpass')."""
    normalized = (requested_source or "auto").strip().lower()
    if normalized == "auto":
        return "outscraper" if outscraper_api_key else "overpass"
    if normalized not in ("outscraper", "overpass"):
        raise ValueError(f"Fonte inválida: '{requested_source}'. Use 'auto', 'outscraper' ou 'overpass'.")
    if normalized == "outscraper" and not outscraper_api_key:
        raise ValueError("OUTSCRAPER_API_KEY não configurada para a fonte 'outscraper'.")
    return normalized


def _normalize_outscraper_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "company_name": item.get("name"),
        "raw_website": item.get("site"),
        "category": item.get("type") or item.get("category"),
        "city": item.get("city"),
        "state": item.get("state"),
        "phone": item.get("phone"),
        "full_address": item.get("full_address") or item.get("address"),
        "rating": item.get("rating"),
        "reviews": item.get("reviews"),
        "place_id": item.get("place_id") or item.get("google_id"),
        "maps_email": item.get("email"),
        "lat": item.get("latitude"),
        "lon": item.get("longitude"),
    }


def parse_query_location_and_tags(query: str) -> tuple[str, str | None, list[tuple[str, str]]]:
    """Extrai (cidade, uf, tags_osm) de uma busca no formato '<nicho> em <cidade>, <UF>'."""
    match = re.search(r"\bem\s+([^,]+)(?:,\s*([A-Za-z]{2}))?$", query.strip(), re.IGNORECASE)
    if match:
        city = match.group(1).strip()
        state = match.group(2).strip().upper() if match.group(2) else None
        niche = _strip_accents(query[: match.start()].strip().lower())
    else:
        city = query.strip()
        state = None
        niche = _strip_accents(query.strip().lower())

    matched_tags: list[tuple[str, str]] = []
    for keyword, tags in CATEGORY_TO_OSM_TAGS.items():
        if keyword in niche:
            for tag in tags:
                if tag not in matched_tags:
                    matched_tags.append(tag)

    if not matched_tags:
        matched_tags = [("office", "company"), ("shop", "yes")]

    return city, state, matched_tags


def split_bbox(
    bbox: tuple[str, str, str, str] | tuple[float, float, float, float],
    parts: int = 2,
) -> list[tuple[str, str, str, str]]:
    """Divide uma bounding box (south, west, north, east) em fatias para evitar timeout na Overpass."""
    south, west, north, east = map(float, bbox)
    if parts <= 1 or not all(math.isfinite(v) for v in (south, west, north, east)) or south >= north:
        return [(str(south), str(west), str(north), str(east))]

    height = (north - south) / parts
    slices: list[tuple[str, str, str, str]] = []
    for idx in range(parts):
        s_i = south + idx * height
        n_i = north if idx == parts - 1 else south + (idx + 1) * height
        slices.append((f"{s_i:.6f}", f"{west:.6f}", f"{n_i:.6f}", f"{east:.6f}"))
    return slices


def _resolve_city_bbox(
    city: str,
    state: str | None,
    session: requests.Session,
    timeout: int = 10,
) -> tuple[str, str, str, str] | None:
    """Resolve (south, west, north, east) via Nominatim para consultas Overpass mais rápidas."""
    q = f"{city}, {state}, Brazil" if state else f"{city}, Brazil"
    try:
        resp = session.get(
            NOMINATIM_URL,
            params={"q": q, "format": "json", "limit": 1},
            headers=OSM_HEADERS,
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            if data and isinstance(data, list) and "boundingbox" in data[0]:
                south, north, west, east = data[0]["boundingbox"]
                return str(south), str(west), str(north), str(east)
    except requests.RequestException:
        pass
    return None


def _build_overpass_ql(
    city: str,
    tags: list[tuple[str, str]],
    limit: int,
    bbox: tuple[str, str, str, str] | None = None,
    prospecting_mode: str = "corporate",
) -> str:
    """Monta consulta Overpass QL. No modo 'local', inclui negócios sem website (foco em sem_site)."""
    is_local = (prospecting_mode or "corporate").strip().lower() == "local"
    filter_lines: list[str] = []
    if bbox:
        s, w, n, e = bbox
        loc = f"({s},{w},{n},{e})"
        header_area = ""
    else:
        safe_city = city.replace('"', '\\"')
        loc = "(area.searchArea)"
        header_area = f'area["name"="{safe_city}"]["boundary"="administrative"]->.searchArea;\n'

    for k, v in tags:
        base = f'nwr["{k}"="{v}"]' if v != "yes" else f'nwr["{k}"]'
        if is_local:
            filter_lines.append(f'  {base}["name"]{loc};')
        else:
            filter_lines.append(f'  {base}["website"]{loc};')
            filter_lines.append(f'  {base}["contact:website"]{loc};')

    filters = "\n".join(filter_lines)
    # No modo local pedimos folga (até 2x ou +25) para priorizar negócios com telefone/contato sem cortar bons leads
    query_limit = max(1, limit) if not is_local else max(limit, min(limit * 2, limit + 50))
    return f"""
[out:json][timeout:30];
{header_area}(
{filters}
);
out center tags {query_limit};
""".strip()


def _normalize_social_tag(raw_value: str | None, platform: str) -> str | None:
    if not raw_value or not isinstance(raw_value, str):
        return None
    val = raw_value.strip()
    if not val:
        return None
    if val.lower().startswith(("http://", "https://")):
        return val
    handle = val.lstrip("@/")
    if not handle:
        return None
    if platform == "instagram":
        return f"https://instagram.com/{handle}"
    if platform == "facebook":
        return f"https://facebook.com/{handle}"
    return val


def _extract_osm_coords(el: dict[str, Any]) -> tuple[float | None, float | None]:
    if "lat" in el and "lon" in el:
        return el.get("lat"), el.get("lon")
    center = el.get("center")
    if isinstance(center, dict):
        return center.get("lat"), center.get("lon")
    return None, None


def _normalize_overpass_element(
    el: dict[str, Any], default_city: str, default_state: str | None
) -> dict[str, Any] | None:
    tags = el.get("tags", {})
    name = tags.get("name")
    if not name:
        return None

    website = tags.get("website") or tags.get("contact:website") or tags.get("url")
    osm_whatsapp = tags.get("contact:whatsapp") or tags.get("whatsapp")
    phone = (
        tags.get("phone")
        or tags.get("contact:phone")
        or tags.get("contact:mobile")
        or osm_whatsapp
    )
    email = tags.get("email") or tags.get("contact:email")
    osm_instagram = _normalize_social_tag(
        tags.get("contact:instagram") or tags.get("instagram"),
        platform="instagram",
    )
    osm_facebook = _normalize_social_tag(
        tags.get("contact:facebook") or tags.get("facebook"),
        platform="facebook",
    )

    raw_category = (
        tags.get("amenity")
        or tags.get("healthcare")
        or tags.get("office")
        or tags.get("shop")
        or tags.get("craft")
        or tags.get("leisure")
        or tags.get("tourism")
        or tags.get("industrial")
        or tags.get("man_made")
    )
    category = humanize_osm_category(raw_category)

    street = (tags.get("addr:street") or "").strip()
    number = (tags.get("addr:housenumber") or "").strip()
    suburb = (tags.get("addr:suburb") or "").strip()
    addr_parts: list[str] = []
    if street:
        addr_parts.append(f"{street}, {number}" if number else street)
    if suburb:
        addr_parts.append(suburb)
    full_address = " - ".join(addr_parts) if addr_parts else None

    lat, lon = _extract_osm_coords(el)

    return {
        "company_name": name,
        "raw_website": website,
        "category": category,
        "city": tags.get("addr:city") or default_city,
        "state": tags.get("addr:state") or default_state,
        "phone": phone,
        "osm_whatsapp": osm_whatsapp,
        "osm_instagram": osm_instagram,
        "osm_facebook": osm_facebook,
        "full_address": full_address,
        "rating": None,
        "reviews": None,
        "place_id": f"osm_{el.get('type', 'node')}_{el.get('id')}",
        "maps_email": email,
        "lat": lat,
        "lon": lon,
    }


def _extract_outscraper(
    queries: list[str],
    limit_per_query: int,
    session: requests.Session,
    api_key: str,
    cache: PipelineCache | None,
    timeout: int,
    prospecting_mode: str = "corporate",
) -> pd.DataFrame:
    url = "https://api.app.outscraper.com/maps/search-v3"
    headers = {"X-API-KEY": api_key}
    extracted: list[dict[str, Any]] = []

    for query in queries:
        if cache is not None:
            cached = cache.get_extraction(query, limit_per_query, source="outscraper", mode=prospecting_mode)
            if cached is not None:
                logger.info("Cache hit Outscraper para '%s' (%d registros).", query, len(cached))
                extracted.extend(cached)
                continue

        params = {
            "query": [query],
            "limit": limit_per_query,
            "language": "pt",
            "region": "BR",
            "async": "false",
        }
        try:
            response = session.get(url, headers=headers, params=params, timeout=timeout)
            response.raise_for_status()
            raw_batches = response.json().get("data", [])
        except requests.RequestException as exc:
            logger.error("Falha ao extrair query '%s' no Outscraper: %s", query, exc)
            continue

        query_records: list[dict[str, Any]] = []
        for batch in raw_batches:
            if not isinstance(batch, list):
                continue
            for item in batch:
                if isinstance(item, dict):
                    query_records.append(_normalize_outscraper_item(item))

        if cache is not None:
            cache.set_extraction(query, limit_per_query, query_records, source="outscraper", mode=prospecting_mode)

        extracted.extend(query_records)

    df = pd.DataFrame(extracted)
    logger.info("Extração via Outscraper concluída: %d registros brutos.", len(df))
    return df


def _query_overpass_mirrors(
    ql: str,
    session: requests.Session,
    timeout: int,
) -> list[dict[str, Any]] | None:
    """Consulta mirrors da Overpass verificando HTTP, JSON e campo 'remark' (timeouts silenciosos)."""
    last_exc: Exception | str | None = None
    for overpass_url in OVERPASS_URLS:
        try:
            response = session.post(
                overpass_url,
                data={"data": ql},
                headers=OSM_HEADERS,
                timeout=timeout,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                last_exc = "Resposta JSON inesperada da Overpass"
                continue
            remark = payload.get("remark")
            elements = payload.get("elements", [])
            if remark and not elements:
                last_exc = f"Overpass remark: {remark}"
                logger.warning("Endpoint Overpass (%s) retornou remark sem dados: %s", overpass_url, remark)
                continue
            if remark:
                logger.warning("Overpass (%s) concluiu com aviso: %s", overpass_url, remark)
            if isinstance(elements, list):
                return elements
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            logger.warning("Falha no endpoint Overpass (%s): %s", overpass_url, exc)

    logger.error("Todos os mirrors Overpass falharam: %s", last_exc)
    return None


def _extract_overpass(
    queries: list[str],
    limit_per_query: int,
    session: requests.Session,
    cache: PipelineCache | None,
    timeout: int,
    prospecting_mode: str = "corporate",
) -> pd.DataFrame:
    extracted: list[dict[str, Any]] = []
    is_local = (prospecting_mode or "corporate").strip().lower() == "local"

    for query in queries:
        if cache is not None:
            cached = cache.get_extraction(query, limit_per_query, source="overpass", mode=prospecting_mode)
            if cached is not None:
                logger.info("Cache hit Overpass (%s) para '%s' (%d registros).", prospecting_mode, query, len(cached))
                extracted.extend(cached)
                continue

        city, state, tags = parse_query_location_and_tags(query)
        bbox = _resolve_city_bbox(city, state, session=session, timeout=min(timeout, 10))
        ql = _build_overpass_ql(
            city=city,
            tags=tags,
            limit=limit_per_query,
            bbox=bbox,
            prospecting_mode=prospecting_mode,
        )

        elements = _query_overpass_mirrors(ql=ql, session=session, timeout=timeout)
        if elements is None:
            continue

        seen_ids: set[str] = set()
        candidates: list[dict[str, Any]] = []
        for el in elements:
            if not isinstance(el, dict):
                continue
            record = _normalize_overpass_element(el, default_city=city, default_state=state)
            if record is None:
                continue
            pid = str(record.get("place_id") or "")
            if pid and pid in seen_ids:
                continue
            if pid:
                seen_ids.add(pid)
            candidates.append(record)

        # No modo local, prioriza leads que já possuem telefone/WhatsApp ou rede social/site antes de cortar no limit
        if is_local and len(candidates) > limit_per_query:
            candidates.sort(
                key=lambda r: (
                    0 if (r.get("phone") or r.get("osm_whatsapp")) else 1,
                    0 if (not r.get("raw_website")) else 1,
                    0 if (r.get("osm_instagram") or r.get("osm_facebook") or r.get("maps_email")) else 1,
                )
            )
        query_records = candidates[:limit_per_query]

        if cache is not None:
            cache.set_extraction(query, limit_per_query, query_records, source="overpass", mode=prospecting_mode)

        extracted.extend(query_records)

    df = pd.DataFrame(extracted)
    logger.info(
        "Extração via Overpass (OpenStreetMap | modo=%s) concluída: %d registros brutos.",
        prospecting_mode,
        len(df),
    )
    return df


def extract_leads(
    queries: list[str],
    limit_per_query: int,
    session: requests.Session,
    source: str = "auto",
    api_key: str | None = None,
    cache: PipelineCache | None = None,
    timeout: int = 60,
    prospecting_mode: str = "corporate",
) -> pd.DataFrame:
    """Extrai leads B2B reais da fonte configurada ('outscraper' ou 'overpass')."""
    if not queries:
        raise ValueError("A lista de queries não pode estar vazia.")

    effective_source = resolve_source(source, api_key)
    mode = (prospecting_mode or "corporate").strip().lower()
    logger.info("Iniciando extração (%s | modo=%s) para %d consulta(s)...", effective_source, mode, len(queries))

    if effective_source == "outscraper":
        assert api_key is not None
        return _extract_outscraper(
            queries=queries,
            limit_per_query=limit_per_query,
            session=session,
            api_key=api_key,
            cache=cache,
            timeout=timeout,
            prospecting_mode=mode,
        )

    return _extract_overpass(
        queries=queries,
        limit_per_query=limit_per_query,
        session=session,
        cache=cache,
        timeout=timeout,
        prospecting_mode=mode,
    )
