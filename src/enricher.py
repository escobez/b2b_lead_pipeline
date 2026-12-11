"""Etapa 3: Enriquecimento paralelo de decisores (Apollo.io), CNPJ (BrasilAPI) e fallback de site."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import pandas as pd
import requests

from .cache import PipelineCache
from .http_client import RateLimiter, ThreadLocalSessionFactory

logger = logging.getLogger("b2b_pipeline.enricher")


def _select_best_person(people: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not people:
        return None
    for candidate in people:
        if candidate.get("email"):
            lead = candidate
            break
    else:
        lead = people[0]

    return {
        "first_name": lead.get("first_name"),
        "last_name": lead.get("last_name"),
        "title": lead.get("title"),
        "email": lead.get("email"),
        "linkedin_url": lead.get("linkedin_url"),
        "seniority": lead.get("seniority"),
    }


def enrich_domain_apollo(
    domain: str,
    session: requests.Session,
    target_titles: tuple[str, ...],
    target_seniorities: tuple[str, ...],
    api_key: str | None = None,
    cache: PipelineCache | None = None,
    timeout: int = 15,
    rate_limiter: RateLimiter | None = None,
) -> dict[str, Any] | None:
    """Busca o decisor principal (C-Level/Founder/Diretor) no Apollo.io para o domínio."""
    if not api_key or not domain or not isinstance(domain, str) or not domain.strip():
        return None

    if cache is not None:
        hit, cached_payload = cache.get_apollo(domain)
        if hit:
            return cached_payload

    url = "https://api.apollo.io/v1/mixed_people/search"
    headers = {
        "Cache-Control": "no-cache",
        "Content-Type": "application/json",
        "X-Api-Key": api_key,
    }
    payload = {
        "q_organization_domains": domain,
        "person_titles": list(target_titles),
        "person_seniorities": list(target_seniorities),
        "page": 1,
        "per_page": 5,
    }

    person_data: dict[str, Any] | None = None
    should_cache = False

    if rate_limiter is not None:
        rate_limiter.acquire()

    try:
        res = session.post(url, json=payload, headers=headers, timeout=timeout)
        if res.status_code == 200:
            people = res.json().get("people", [])
            person_data = _select_best_person(people)
            should_cache = True
        elif res.status_code in (404, 422):
            should_cache = True
        else:
            logger.warning("Apollo API retornou HTTP %s para %s (não cacheado)", res.status_code, domain)
    except requests.RequestException as exc:
        logger.error("Erro na requisição Apollo para %s (não cacheado): %s", domain, exc)

    if cache is not None and should_cache:
        cache.set_apollo(domain, person_data)

    return person_data


def enrich_cnpj_brasilapi(
    cnpj: Any,
    session: requests.Session,
    cache: PipelineCache | None = None,
    timeout: int = 10,
    rate_limiter: RateLimiter | None = None,
) -> dict[str, Any] | None:
    """Consulta dados cadastrais e QSA (sócios) na BrasilAPI para um CNPJ válido."""
    if not cnpj or not isinstance(cnpj, str):
        return None
    digits = re.sub(r"\D", "", cnpj)
    if len(digits) != 14:
        return None

    if cache is not None:
        hit, cached = cache.get_cnpj(digits)
        if hit:
            return cached

    if rate_limiter is not None:
        rate_limiter.acquire()

    url = f"https://brasilapi.com.br/api/cnpj/v1/{digits}"
    cnpj_data: dict[str, Any] | None = None
    should_cache = False

    try:
        res = session.get(url, timeout=timeout)
        if res.status_code == 200:
            raw = res.json()
            qsa = raw.get("qsa") or []
            partner_name = ""
            partner_role = ""
            if qsa and isinstance(qsa[0], dict):
                partner_name = (qsa[0].get("nome_socio") or "").strip().title()
                partner_role = (qsa[0].get("qualificacao_socio") or "").strip()

            cnpj_data = {
                "razao_social": raw.get("razao_social"),
                "cnae": raw.get("cnae_fiscal_descricao"),
                "partner_name": partner_name or None,
                "partner_role": partner_role or None,
            }
            should_cache = True
        elif res.status_code == 404:
            should_cache = True
        else:
            logger.warning("BrasilAPI retornou HTTP %s para CNPJ %s (não cacheado)", res.status_code, digits)
    except requests.RequestException as exc:
        logger.warning("Erro na consulta BrasilAPI para CNPJ %s: %s", digits, exc)

    if cache is not None and should_cache:
        cache.set_cnpj(digits, cnpj_data)

    return cnpj_data


def _extract_fallback_email(row: dict[str, Any]) -> tuple[str | None, str | None]:
    scraped = row.get("scraped_emails") or ""
    if isinstance(scraped, str) and scraped.strip():
        first_scraped = scraped.split(",")[0].strip()
        if first_scraped:
            return first_scraped, "site_scrape"

    maps_email = row.get("maps_email")
    if isinstance(maps_email, str) and maps_email.strip():
        return maps_email.strip().lower(), "maps"

    return None, None


def batch_enrich(
    df: pd.DataFrame,
    session: requests.Session | None,
    target_titles: tuple[str, ...],
    target_seniorities: tuple[str, ...],
    api_key: str | None = None,
    cache: PipelineCache | None = None,
    timeout: int = 15,
    max_workers: int = 5,
    rate_limit_per_sec: float = 4.0,
    enable_cnpj_enrichment: bool = True,
    brasilapi_rate_limit_per_sec: float = 0.35,
    require_email: bool = True,
) -> pd.DataFrame:
    """Enriquece leads via Apollo + BrasilAPI CNPJ + fallback de e-mails raspados."""
    _ = session
    if df.empty:
        return df.copy()

    if not api_key:
        logger.info("APOLLO_API_KEY não configurada: usando contatos reais raspados do site/Maps e CNPJ.")

    logger.info("Iniciando enriquecimento para %d registro(s) (require_email=%s)...", len(df), require_email)
    rows = df.to_dict(orient="records")
    apollo_limiter = RateLimiter(calls_per_second=rate_limit_per_sec) if api_key else None
    brasilapi_limiter = RateLimiter(calls_per_second=brasilapi_rate_limit_per_sec)
    enriched_rows: list[dict[str, Any]] = []

    with ThreadLocalSessionFactory(pool_maxsize=max(4, max_workers)) as session_factory:
        def _enrich_row(row_dict: dict[str, Any]) -> dict[str, Any] | None:
            raw_domain = row_dict.get("domain")
            domain = str(raw_domain).strip() if pd.notna(raw_domain) and raw_domain else ""
            thread_session = session_factory.get_session()

            person = (
                enrich_domain_apollo(
                    domain=domain,
                    session=thread_session,
                    target_titles=target_titles,
                    target_seniorities=target_seniorities,
                    api_key=api_key,
                    cache=cache,
                    timeout=timeout,
                    rate_limiter=apollo_limiter,
                )
                if domain
                else None
            )

            cnpj_info = (
                enrich_cnpj_brasilapi(
                    cnpj=row_dict.get("cnpj"),
                    session=thread_session,
                    cache=cache,
                    timeout=min(timeout, 10),
                    rate_limiter=brasilapi_limiter,
                )
                if enable_cnpj_enrichment
                else None
            )

            merged = dict(row_dict)
            if cnpj_info:
                merged["razao_social"] = cnpj_info.get("razao_social")
                merged["cnae"] = cnpj_info.get("cnae")

            if person and person.get("email"):
                merged.update(person)
                merged["email_source"] = "apollo"
            else:
                fallback_email, fallback_source = _extract_fallback_email(row_dict)
                if person:
                    merged.update({k: v for k, v in person.items() if v is not None})
                if fallback_email:
                    merged["email"] = fallback_email
                    merged["email_source"] = fallback_source
                elif require_email:
                    return None
                else:
                    merged.setdefault("email", None)
                    merged.setdefault("email_source", None)

            if not merged.get("first_name") and cnpj_info and cnpj_info.get("partner_name"):
                parts = cnpj_info["partner_name"].split()
                merged["first_name"] = parts[0]
                merged["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
                if not merged.get("title") and cnpj_info.get("partner_role"):
                    merged["title"] = cnpj_info["partner_role"]

            scraped_li = merged.get("scraped_linkedin_url")
            if not merged.get("linkedin_url") and isinstance(scraped_li, str) and scraped_li.strip():
                merged["linkedin_url"] = scraped_li.strip()

            return merged

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            futures = [executor.submit(_enrich_row, r) for r in rows]
            for future in as_completed(futures):
                try:
                    result_row = future.result()
                    if result_row is not None:
                        enriched_rows.append(result_row)
                except Exception as exc:
                    logger.error("Erro inesperado no enriquecimento paralelo: %s", exc)

    result_df = pd.DataFrame(enriched_rows)
    with_email_cnt = int(result_df["email"].notna().sum()) if not result_df.empty and "email" in result_df.columns else 0
    logger.info("Enriquecimento concluído: %d lead(s) retornado(s) (%d com e-mail).", len(result_df), with_email_cnt)
    return result_df
