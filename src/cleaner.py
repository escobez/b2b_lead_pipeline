"""Etapa 2: Sanitização de URLs, blacklist social, deduplicação e checagem/scraping de sites."""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import pandas as pd
import requests
import tldextract

from .cache import PipelineCache
from .http_client import ThreadLocalSessionFactory
from .models import SiteScrapeResult
from .site_scraper import fetch_and_scrape_site

logger = logging.getLogger("b2b_pipeline.cleaner")

DEFAULT_IGNORED_DOMAINS: tuple[str, ...] = (
    "instagram.com",
    "facebook.com",
    "fb.com",
    "linkedin.com",
    "linktr.ee",
    "wa.me",
    "api.whatsapp.com",
    "whatsapp.com",
    "bit.ly",
    "ifood.com.br",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "twitter.com",
    "x.com",
)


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


def clean_and_extract_domain(
    url: str | None,
    ignored_domains: tuple[str, ...] = DEFAULT_IGNORED_DOMAINS,
) -> str | None:
    """Extrai o domínio raiz normalizado ignorando redes sociais e agregadores."""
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
) -> dict[str, SiteScrapeResult]:
    results: dict[str, SiteScrapeResult] = {}
    to_check: list[str] = []

    for domain in domains:
        if cache is not None:
            cached_alive = cache.get_site_status(domain)
            if cached_alive is not None:
                cached_contacts = (
                    cache.get_site_contacts(domain) if (cached_alive and scrape_site_contacts) else None
                )
                if not cached_alive or not scrape_site_contacts or cached_contacts is not None:
                    c = cached_contacts or {}
                    results[domain] = SiteScrapeResult(
                        is_alive=cached_alive,
                        scraped_emails=c.get("scraped_emails", []),
                        whatsapp=c.get("whatsapp"),
                        linkedin_url=c.get("linkedin_url"),
                        instagram_url=c.get("instagram_url"),
                        cnpj=c.get("cnpj"),
                    )
                    continue
        to_check.append(domain)

    if not to_check:
        return results

    session_factory = ThreadLocalSessionFactory(pool_maxsize=max(4, min(max_workers, 10)))

    def _worker(dom: str) -> SiteScrapeResult:
        return fetch_and_scrape_site(
            domain=dom,
            session=session_factory.get_session(),
            timeout=timeout,
            scrape_contacts=scrape_site_contacts,
        )

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(_worker, domain): domain for domain in to_check}
        for future in as_completed(future_map):
            domain = future_map[future]
            try:
                site_info = future.result()
            except Exception:
                site_info = SiteScrapeResult(is_alive=False)
            results[domain] = site_info
            if cache is not None:
                cache.set_site_status(domain, site_info.is_alive)
                if site_info.is_alive and scrape_site_contacts:
                    cache.set_site_contacts(domain, site_info.to_dict())

    return results


def process_and_deduplicate(
    df: pd.DataFrame,
    session: requests.Session | None = None,
    cache: PipelineCache | None = None,
    check_live_sites: bool = True,
    max_workers: int = 20,
    timeout: int = 6,
    ignored_domains: tuple[str, ...] = DEFAULT_IGNORED_DOMAINS,
    scrape_site_contacts: bool = True,
) -> pd.DataFrame:
    """Limpa URLs, filtra redes sociais, deduplica por domínio raiz e raspa contatos públicos."""
    _ = session
    if df.empty:
        return df.copy()

    logger.info("Iniciando limpeza e deduplicação de %d registros...", len(df))
    cleaned = df.copy()

    def _extract_social_if_ignored(raw_url: Any) -> str | None:
        root = _extract_root_domain(raw_url)
        if root and root in ignored_domains and isinstance(raw_url, str):
            return raw_url.strip()
        return None

    cleaned["social_url"] = cleaned["raw_website"].apply(_extract_social_if_ignored)
    cleaned["domain"] = cleaned["raw_website"].apply(
        lambda u: clean_and_extract_domain(u, ignored_domains=ignored_domains)
    )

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
    ):
        if col not in cleaned.columns:
            cleaned[col] = default_val

    if check_live_sites and not cleaned.empty:
        logger.info("Verificando sites ativos e raspando contatos públicos (paralelo)...")
        site_map = _check_domains_parallel(
            cleaned["domain"].tolist(),
            cache=cache,
            max_workers=max_workers,
            timeout=timeout,
            scrape_site_contacts=scrape_site_contacts,
        )
        cleaned = cleaned[cleaned["domain"].map(lambda d: site_map[d].is_alive)].reset_index(drop=True)
        cleaned["whatsapp"] = cleaned["domain"].map(lambda d: site_map[d].whatsapp)
        cleaned["scraped_emails"] = cleaned["domain"].map(
            lambda d: ", ".join(site_map[d].scraped_emails)
        )
        cleaned["cnpj"] = cleaned["domain"].map(lambda d: site_map[d].cnpj)
        cleaned["scraped_linkedin_url"] = cleaned["domain"].map(lambda d: site_map[d].linkedin_url)
        cleaned["social_url"] = cleaned.apply(
            lambda row: row["social_url"] or site_map[row["domain"]].instagram_url,
            axis=1,
        )
        logger.info("Empresas com website ativo: %d", len(cleaned))

    return cleaned
