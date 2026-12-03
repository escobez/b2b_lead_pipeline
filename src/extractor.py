"""Etapa 1: Extração de empresas via Outscraper (Google Maps) ou Overpass API (OpenStreetMap)."""

import logging
import re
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
    "User-Agent": "b2b_lead_pipeline/1.0",
    "Accept": "application/json, */*",
}

CATEGORY_TO_OSM_TAGS: dict[str, list[tuple[str, str]]] = {
    "odont": [("amenity", "dentist")],
    "dentist": [("amenity", "dentist")],
    "clínica": [("amenity", "clinic"), ("amenity", "doctors")],
    "clinica": [("amenity", "clinic"), ("amenity", "doctors")],
    "médic": [("amenity", "clinic"), ("amenity", "doctors")],
    "medic": [("amenity", "clinic"), ("amenity", "doctors")],
    "farmác": [("amenity", "pharmacy")],
    "farmac": [("amenity", "pharmacy")],
    "restauran": [("amenity", "restaurant")],
    "café": [("amenity", "cafe")],
    "cafe": [("amenity", "cafe")],
    "padaria": [("shop", "bakery")],
    "supermercado": [("shop", "supermarket")],
    "academia": [("leisure", "fitness_centre")],
    "escola": [("amenity", "school")],
    "hotel": [("tourism", "hotel")],
    "advoc": [("office", "lawyer")],
    "contab": [("office", "accountant")],
    "imobil": [("office", "estate_agent")],
    "tecnologia": [("office", "it"), ("office", "company")],
    "software": [("office", "it"), ("office", "company")],
    "marketing": [("office", "advertising_agency"), ("office", "company")],
    "agência": [("office", "advertising_agency"), ("office", "company")],
    "agencia": [("office", "advertising_agency"), ("office", "company")],
    "indústr": [("man_works", "yes"), ("office", "company"), ("industrial", "factory")],
    "industr": [("office", "company"), ("landuse", "industrial")],
    "metalúrg": [("craft", "metal_construction"), ("office", "company")],
    "metalurg": [("craft", "metal_construction"), ("office", "company")],
    "mecânic": [("shop", "car_repair")],
    "mecanic": [("shop", "car_repair")],
    "oficina": [("shop", "car_repair")],
}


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
    }


def parse_query_location_and_tags(query: str) -> tuple[str, str | None, list[tuple[str, str]]]:
    """Extrai (cidade, uf, tags_osm) de uma busca no formato '<nicho> em <cidade>, <UF>'."""
    match = re.search(r"\bem\s+([^,]+)(?:,\s*([A-Za-z]{2}))?$", query.strip(), re.IGNORECASE)
    if match:
        city = match.group(1).strip()
        state = match.group(2).strip().upper() if match.group(2) else None
        niche = query[: match.start()].strip().lower()
    else:
        city = query.strip()
        state = None
        niche = query.strip().lower()

    matched_tags: list[tuple[str, str]] = []
    for keyword, tags in CATEGORY_TO_OSM_TAGS.items():
        if keyword in niche:
            for tag in tags:
                if tag not in matched_tags:
                    matched_tags.append(tag)

    if not matched_tags:
        matched_tags = [("office", "company"), ("shop", "yes")]

    return city, state, matched_tags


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
) -> str:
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
        filter_lines.append(f'  {base}["website"]{loc};')
        filter_lines.append(f'  {base}["contact:website"]{loc};')

    filters = "\n".join(filter_lines)
    return f"""
[out:json][timeout:30];
{header_area}(
{filters}
);
out center {max(1, limit)};
""".strip()


def _normalize_overpass_element(
    el: dict[str, Any], default_city: str, default_state: str | None
) -> dict[str, Any] | None:
    tags = el.get("tags", {})
    name = tags.get("name")
    if not name:
        return None

    website = tags.get("website") or tags.get("contact:website")
    phone = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:mobile")
    email = tags.get("email") or tags.get("contact:email")
    category = (
        tags.get("amenity")
        or tags.get("office")
        or tags.get("shop")
        or tags.get("craft")
        or tags.get("leisure")
        or tags.get("tourism")
    )
    street = tags.get("addr:street") or ""
    number = tags.get("addr:housenumber") or ""
    full_address = f"{street}, {number}".strip(", ") if (street or number) else None

    return {
        "company_name": name,
        "raw_website": website,
        "category": category,
        "city": tags.get("addr:city") or default_city,
        "state": tags.get("addr:state") or default_state,
        "phone": phone,
        "full_address": full_address,
        "rating": None,
        "reviews": None,
        "place_id": f"osm_{el.get('type', 'node')}_{el.get('id')}",
        "maps_email": email,
    }


def _extract_outscraper(
    queries: list[str],
    limit_per_query: int,
    session: requests.Session,
    api_key: str,
    cache: PipelineCache | None,
    timeout: int,
) -> pd.DataFrame:
    url = "https://api.app.outscraper.com/maps/search-v3"
    headers = {"X-API-KEY": api_key}
    extracted: list[dict[str, Any]] = []

    for query in queries:
        if cache is not None:
            cached = cache.get_extraction(query, limit_per_query, source="outscraper")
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
            cache.set_extraction(query, limit_per_query, query_records, source="outscraper")

        extracted.extend(query_records)

    df = pd.DataFrame(extracted)
    logger.info("Extração via Outscraper concluída: %d registros brutos.", len(df))
    return df


def _extract_overpass(
    queries: list[str],
    limit_per_query: int,
    session: requests.Session,
    cache: PipelineCache | None,
    timeout: int,
) -> pd.DataFrame:
    extracted: list[dict[str, Any]] = []

    for query in queries:
        if cache is not None:
            cached = cache.get_extraction(query, limit_per_query, source="overpass")
            if cached is not None:
                logger.info("Cache hit Overpass para '%s' (%d registros).", query, len(cached))
                extracted.extend(cached)
                continue

        city, state, tags = parse_query_location_and_tags(query)
        bbox = _resolve_city_bbox(city, state, session=session, timeout=min(timeout, 10))
        ql = _build_overpass_ql(city, tags, limit_per_query, bbox=bbox)

        elements = None
        last_exc: Exception | None = None
        for overpass_url in OVERPASS_URLS:
            try:
                response = session.post(
                    overpass_url,
                    data={"data": ql},
                    headers=OSM_HEADERS,
                    timeout=timeout,
                )
                response.raise_for_status()
                elements = response.json().get("elements", [])
                break
            except requests.RequestException as exc:
                last_exc = exc
                logger.warning("Falha no endpoint Overpass (%s): %s", overpass_url, exc)

        if elements is None:
            logger.error("Falha ao extrair query '%s' no Overpass API: %s", query, last_exc)
            continue

        query_records: list[dict[str, Any]] = []
        for el in elements:
            if not isinstance(el, dict):
                continue
            record = _normalize_overpass_element(el, default_city=city, default_state=state)
            if record is not None:
                query_records.append(record)
            if len(query_records) >= limit_per_query:
                break

        if cache is not None:
            cache.set_extraction(query, limit_per_query, query_records, source="overpass")

        extracted.extend(query_records)

    df = pd.DataFrame(extracted)
    logger.info("Extração via Overpass (OpenStreetMap) concluída: %d registros brutos.", len(df))
    return df


def extract_leads(
    queries: list[str],
    limit_per_query: int,
    session: requests.Session,
    source: str = "auto",
    api_key: str | None = None,
    cache: PipelineCache | None = None,
    timeout: int = 60,
) -> pd.DataFrame:
    """Extrai leads B2B reais da fonte configurada ('outscraper' ou 'overpass')."""
    if not queries:
        raise ValueError("A lista de queries não pode estar vazia.")

    effective_source = resolve_source(source, api_key)
    logger.info("Iniciando extração (%s) para %d consulta(s)...", effective_source, len(queries))

    if effective_source == "outscraper":
        assert api_key is not None
        return _extract_outscraper(
            queries=queries,
            limit_per_query=limit_per_query,
            session=session,
            api_key=api_key,
            cache=cache,
            timeout=timeout,
        )

    return _extract_overpass(
        queries=queries,
        limit_per_query=limit_per_query,
        session=session,
        cache=cache,
        timeout=timeout,
    )
