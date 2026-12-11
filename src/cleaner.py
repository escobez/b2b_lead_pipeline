"""Etapa 2: Sanitização de URLs, blacklist social, deduplicação e checagem/scraping de sites."""

import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import pandas as pd
import requests
import tldextract

from .cache import PipelineCache
from .http_client import ThreadLocalSessionFactory
from .models import SiteScrapeResult
from .phone_utils import resolve_best_whatsapp
from .site_scraper import (
    SOCIAL_AND_DIRECTORY_DOMAINS,
    fetch_and_scrape_site,
    is_social_or_directory_url,
)

logger = logging.getLogger("b2b_pipeline.cleaner")

DEFAULT_IGNORED_DOMAINS: tuple[str, ...] = SOCIAL_AND_DIRECTORY_DOMAINS


def _extract_root_domain(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip().lower()
    if not cleaned:
        return None
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"http://{cleaned}"

    extracted = tldextract.extract(cleaned)
    if extracted.domain and extracted.suffix:
        return f"{extracted.domain}.{extracted.suffix}"
    return None


def _is_whatsapp_url(url: Any) -> bool:
    if not url or not isinstance(url, str):
        return False
    lowered = url.strip().lower()
    return (
        "wa.me/" in lowered
        or "api.whatsapp.com" in lowered
        or "web.whatsapp.com" in lowered
        or "whatsapp.com" in lowered
        or lowered.startswith("whatsapp://")
    )


def clean_and_extract_domain(
    url: str | None,
    ignored_domains: tuple[str, ...] = DEFAULT_IGNORED_DOMAINS,
) -> str | None:
    """Extrai o domínio raiz normalizado ignorando redes sociais e agregadores."""
    if is_social_or_directory_url(url, ignored_domains=ignored_domains):
        return None
    root_domain = _extract_root_domain(url)
    if not root_domain or root_domain in ignored_domains:
        return None
    return root_domain


def is_website_alive(
    domain: str,
    session: requests.Session,
    timeout: int = 6,
) -> bool:
    """Verifica se o domínio responde com HTTP < 400 em HTTPS ou HTTP."""
    return fetch_and_scrape_site(
        domain=domain,
        session=session,
        timeout=timeout,
        scrape_contacts=False,
    ).is_alive


def _check_domains_parallel(
    domains: list[str],
    cache: PipelineCache | None,
    max_workers: int,
    timeout: int,
    scrape_site_contacts: bool,
    ignored_domains: tuple[str, ...] = DEFAULT_IGNORED_DOMAINS,
) -> dict[str, SiteScrapeResult]:
    results: dict[str, SiteScrapeResult] = {}
    to_check: list[str] = []

    for domain in domains:
        if cache is not None:
            cached_meta = cache.get_site_meta(domain)
            if cached_meta is not None:
                cached_alive = bool(cached_meta["is_alive"])
                cached_contacts = (
                    cache.get_site_contacts(domain) if (cached_alive and scrape_site_contacts) else None
                )
                if not cached_alive or not scrape_site_contacts or cached_contacts is not None:
                    c = cached_contacts or {}
                    results[domain] = SiteScrapeResult(
                        is_alive=cached_alive,
                        has_ssl=bool(c.get("has_ssl", cached_meta.get("has_ssl", False))),
                        site_health=str(c.get("site_health") or cached_meta.get("site_health") or ("online_relevant" if cached_alive else "offline")),
                        site_details=str(c.get("site_details") or cached_meta.get("site_details") or ""),
                        redirected_social_url=c.get("redirected_social_url") or cached_meta.get("redirected_social_url"),
                        scraped_emails=c.get("scraped_emails", []),
                        whatsapp=c.get("whatsapp"),
                        linkedin_url=c.get("linkedin_url"),
                        instagram_url=c.get("instagram_url"),
                        facebook_url=c.get("facebook_url"),
                        cnpj=c.get("cnpj"),
                    )
                    continue
        to_check.append(domain)

    if not to_check:
        return results

    # retries=0 para domínios de terceiros evita travar workers por dezenas de segundos em sites mortos
    with ThreadLocalSessionFactory(retries=0, pool_maxsize=max(4, min(max_workers, 10))) as session_factory:
        def _worker(dom: str) -> SiteScrapeResult:
            return fetch_and_scrape_site(
                domain=dom,
                session=session_factory.get_session(),
                timeout=timeout,
                scrape_contacts=scrape_site_contacts,
                ignored_domains=ignored_domains,
            )

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {executor.submit(_worker, domain): domain for domain in to_check}
            for future in as_completed(future_map):
                domain = future_map[future]
                try:
                    site_info = future.result()
                except Exception:
                    site_info = SiteScrapeResult(is_alive=False, site_health="offline")
                results[domain] = site_info
                if cache is not None:
                    cache.set_site_status(
                        domain,
                        is_alive=site_info.is_alive,
                        has_ssl=site_info.has_ssl,
                        site_health=site_info.site_health,
                        site_details=site_info.site_details,
                        redirected_social_url=site_info.redirected_social_url,
                    )
                    if site_info.is_alive and scrape_site_contacts:
                        cache.set_site_contacts(domain, site_info.to_dict())

    return results


def _normalize_text_key(val: Any) -> str:
    """Normaliza texto removendo acentos (NFKD) e pontuação para deduplicação consistente em PT-BR."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    decomposed = unicodedata.normalize("NFKD", str(val).strip().lower())
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", ascii_text)


def _clean_str(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)) or pd.isna(val):
        return ""
    text = str(val).strip()
    return "" if text.lower() in ("nan", "none") else text


def deduplicate_leads_df(df: pd.DataFrame) -> pd.DataFrame:
    """Deduplicação inteligente multi-chave por place_id/osm_id, telefone E.164, domínio, CNPJ e empresa+cidade."""
    if df.empty:
        return df.copy()

    seen_place_ids: set[str] = set()
    seen_phones: set[str] = set()
    seen_domains: set[str] = set()
    seen_cnpjs: set[str] = set()
    seen_name_city: set[str] = set()
    keep_indices: list[int] = []

    for idx, row in df.iterrows():
        place_id = _clean_str(row.get("place_id"))
        phone_e164 = _clean_str(row.get("phone_e164"))
        domain = _clean_str(row.get("domain")).lower()
        cnpj = re.sub(r"\D", "", _clean_str(row.get("cnpj")))
        name_key = _normalize_text_key(row.get("company_name"))
        city_key = _normalize_text_key(row.get("city"))
        name_city_key = f"{name_key}::{city_key}" if name_key else ""

        if place_id and place_id in seen_place_ids:
            continue
        if phone_e164 and phone_e164 in seen_phones:
            continue
        if domain and domain in seen_domains:
            continue
        if len(cnpj) == 14 and cnpj in seen_cnpjs:
            continue
        if name_city_key and name_city_key in seen_name_city:
            continue

        if place_id:
            seen_place_ids.add(place_id)
        if phone_e164:
            seen_phones.add(phone_e164)
        if domain:
            seen_domains.add(domain)
        if len(cnpj) == 14:
            seen_cnpjs.add(cnpj)
        if name_city_key:
            seen_name_city.add(name_city_key)

        keep_indices.append(idx)

    return df.loc[keep_indices].reset_index(drop=True)


def process_and_deduplicate(
    df: pd.DataFrame,
    session: requests.Session | None = None,
    cache: PipelineCache | None = None,
    check_live_sites: bool = True,
    max_workers: int = 20,
    timeout: int = 6,
    ignored_domains: tuple[str, ...] = DEFAULT_IGNORED_DOMAINS,
    scrape_site_contacts: bool = True,
    prospecting_mode: str = "corporate",
) -> pd.DataFrame:
    """Limpa URLs, classifica presença web, deduplica multi-chave, normaliza telefones e raspa sites."""
    _ = session
    if df.empty:
        return df.copy()

    is_local_mode = (prospecting_mode or "corporate").strip().lower() == "local"
    logger.info(
        "Iniciando limpeza e deduplicação de %d registros (modo=%s)...",
        len(df),
        "local" if is_local_mode else "corporate",
    )
    cleaned = df.copy()

    def _extract_social_if_ignored(raw_url: Any) -> str | None:
        if isinstance(raw_url, str) and is_social_or_directory_url(raw_url, ignored_domains=ignored_domains):
            return raw_url.strip()
        return None

    def _classify_raw_website(raw_url: Any) -> str:
        if not raw_url or not isinstance(raw_url, str) or not raw_url.strip():
            return "none"
        if is_social_or_directory_url(raw_url, ignored_domains=ignored_domains):
            return "aggregator_only"
        root = _extract_root_domain(raw_url)
        if not root:
            return "none"
        return "corporate_domain"

    raw_website_col = cleaned["raw_website"] if "raw_website" in cleaned.columns else pd.Series([None] * len(cleaned))
    cleaned["raw_website_type"] = raw_website_col.apply(_classify_raw_website)
    cleaned["social_url"] = raw_website_col.apply(_extract_social_if_ignored)
    cleaned["domain"] = raw_website_col.apply(
        lambda u: clean_and_extract_domain(u, ignored_domains=ignored_domains)
    )

    if not is_local_mode:
        before_drop = len(cleaned)
        cleaned = cleaned.dropna(subset=["domain"])
        logger.info("Removidos %d registros sem domínio corporativo válido.", before_drop - len(cleaned))
        cleaned = cleaned.drop_duplicates(subset=["domain"], keep="first").reset_index(drop=True)
        logger.info("Registros únicos por domínio raiz: %d", len(cleaned))

    for col, default_val in (
        ("whatsapp", None),
        ("scraped_emails", ""),
        ("cnpj", None),
        ("scraped_linkedin_url", None),
        ("facebook_url", None),
        ("site_is_alive", False),
        ("has_ssl", False),
        ("site_health", "no_website"),
        ("site_details", ""),
    ):
        if col not in cleaned.columns:
            cleaned[col] = default_val

    # Aproveita redes sociais vindas das tags do OSM antes mesmo do scraping HTML
    if "osm_instagram" in cleaned.columns:
        cleaned["social_url"] = cleaned.apply(
            lambda r: r["social_url"] or (_clean_str(r.get("osm_instagram")) or None),
            axis=1,
        )
    if "osm_facebook" in cleaned.columns:
        cleaned["facebook_url"] = cleaned.apply(
            lambda r: r["facebook_url"] or (_clean_str(r.get("osm_facebook")) or None),
            axis=1,
        )

    domains_to_check = cleaned["domain"].dropna().astype(str).unique().tolist()
    if check_live_sites and domains_to_check:
        logger.info("Verificando %d sites ativos, SSL, redirecionamento e relevância (paralelo)...", len(domains_to_check))
        site_map = _check_domains_parallel(
            domains_to_check,
            cache=cache,
            max_workers=max_workers,
            timeout=timeout,
            scrape_site_contacts=scrape_site_contacts,
            ignored_domains=ignored_domains,
        )

        def _site_attr(domain_val: Any, attr: str, default: Any = None) -> Any:
            if pd.isna(domain_val) or not domain_val:
                return default
            info = site_map.get(str(domain_val))
            return getattr(info, attr, default) if info is not None else default

        cleaned["site_is_alive"] = cleaned["domain"].map(lambda d: _site_attr(d, "is_alive", False))
        cleaned["has_ssl"] = cleaned["domain"].map(lambda d: _site_attr(d, "has_ssl", False))
        cleaned["site_health"] = cleaned["domain"].map(
            lambda d: _site_attr(d, "site_health", "no_website") if pd.notna(d) and d else "no_website"
        )
        cleaned["site_details"] = cleaned["domain"].map(lambda d: _site_attr(d, "site_details", ""))
        redirected_socials = cleaned["domain"].map(lambda d: _site_attr(d, "redirected_social_url", None))

        # Domínios que redirecionam para Instagram/Linktree/WhatsApp são reclassificados como agregadores
        redirect_mask = cleaned["site_health"] == "redirected_social"
        if redirect_mask.any():
            cleaned.loc[redirect_mask, "raw_website_type"] = "aggregator_only"
            cleaned.loc[redirect_mask, "social_url"] = cleaned.loc[redirect_mask].apply(
                lambda r: redirected_socials.loc[r.name] or r["social_url"],
                axis=1,
            )
            cleaned.loc[redirect_mask, "domain"] = None

        if not is_local_mode:
            cleaned = cleaned[cleaned["site_is_alive"]].reset_index(drop=True)

        cleaned["whatsapp"] = cleaned["domain"].map(lambda d: _site_attr(d, "whatsapp", None))
        cleaned["scraped_emails"] = cleaned["domain"].map(
            lambda d: ", ".join(_site_attr(d, "scraped_emails", []) or [])
        )
        cleaned["cnpj"] = cleaned["domain"].map(lambda d: _site_attr(d, "cnpj", None))
        cleaned["scraped_linkedin_url"] = cleaned["domain"].map(lambda d: _site_attr(d, "linkedin_url", None))
        cleaned["facebook_url"] = cleaned.apply(
            lambda row: row["facebook_url"] or _site_attr(row["domain"], "facebook_url", None),
            axis=1,
        )
        cleaned["social_url"] = cleaned.apply(
            lambda row: row["social_url"] or _site_attr(row["domain"], "instagram_url", None),
            axis=1,
        )
        logger.info("Empresas com website ativo: %d / %d", int(cleaned["site_is_alive"].sum()), len(cleaned))
    elif not check_live_sites:
        cleaned["site_is_alive"] = cleaned["domain"].notna()
        cleaned["site_health"] = cleaned["domain"].map(
            lambda d: "online_relevant" if pd.notna(d) and d else "no_website"
        )

    # Normalização de telefone e classificação Fixo vs. Celular/WhatsApp
    # Também aproveita links wa.me/whatsapp cadastrados no campo raw_website/social_url ou osm_whatsapp
    phone_series = cleaned["phone"] if "phone" in cleaned.columns else pd.Series([None] * len(cleaned))
    osm_wa_series = cleaned["osm_whatsapp"] if "osm_whatsapp" in cleaned.columns else pd.Series([None] * len(cleaned))
    resolved_phones = []
    for scraped_wa, social_u, osm_wa, ph in zip(
        cleaned["whatsapp"], cleaned["social_url"], osm_wa_series, phone_series
    ):
        candidate_wa = scraped_wa
        if not candidate_wa and _is_whatsapp_url(social_u):
            candidate_wa = social_u
        if not candidate_wa and isinstance(osm_wa, str) and osm_wa.strip():
            candidate_wa = osm_wa.strip()
        resolved_phones.append(resolve_best_whatsapp(scraped_wa=candidate_wa, raw_phone=ph))

    cleaned["phone_e164"] = [item["phone_e164"] for item in resolved_phones]
    cleaned["phone_type"] = [item["phone_type"] for item in resolved_phones]
    cleaned["is_whatsapp_likely"] = [item["is_whatsapp_likely"] for item in resolved_phones]
    cleaned["whatsapp"] = [item["whatsapp_url"] for item in resolved_phones]

    if is_local_mode:
        before_dedup = len(cleaned)
        cleaned = deduplicate_leads_df(cleaned)
        logger.info(
            "Deduplicação multi-chave (modo local): %d -> %d registros únicos.",
            before_dedup,
            len(cleaned),
        )

    return cleaned
