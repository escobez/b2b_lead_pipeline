"""Etapa 4: Validação de sintaxe, registro DNS MX e entregabilidade via MillionVerifier API."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
import dns.exception
import dns.resolver
import pandas as pd
import requests

from .cache import PipelineCache
from .http_client import RateLimiter, ThreadLocalSessionFactory

logger = logging.getLogger("b2b_pipeline.verifier")

EMAIL_SYNTAX_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")


def is_valid_email_syntax(email: str | None) -> bool:
    """Valida formato sintático básico de e-mail."""
    if not email or not isinstance(email, str):
        return False
    return bool(EMAIL_SYNTAX_REGEX.match(email.strip()))


def has_valid_mx(domain: str, cache: PipelineCache | None = None, timeout: float = 5.0) -> bool:
    """Verifica via DNS se o domínio possui registros MX configurados para receber e-mails."""
    normalized = domain.strip().lower()
    if cache is not None:
        cached = cache.get_mx_status(normalized)
        if cached is not None:
            return cached

    has_mx = False
    should_cache = False
    try:
        records = dns.resolver.resolve(normalized, "MX", lifetime=timeout)
        has_mx = len(records) > 0
        should_cache = True
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        has_mx = False
        should_cache = True
    except dns.exception.Timeout:
        logger.debug("Timeout DNS MX para %s (não cacheado)", normalized)
    except Exception as exc:
        logger.debug("Erro DNS MX para %s: %s", normalized, exc)

    if cache is not None and should_cache:
        cache.set_mx_status(normalized, has_mx)

    return has_mx


def verify_email_millionverifier(
    email: str,
    session: requests.Session,
    api_key: str | None = None,
    cache: PipelineCache | None = None,
    timeout: int = 15,
    rate_limiter: RateLimiter | None = None,
    check_mx: bool = True,
) -> str:
    """Valida sintaxe, DNS MX e (quando configurada) entregabilidade na MillionVerifier API."""
    if not is_valid_email_syntax(email):
        return "invalid"

    clean_email = email.strip().lower()
    domain = clean_email.split("@", 1)[1]

    if check_mx and not has_valid_mx(domain, cache=cache):
        return "no_mx"

    if not api_key:
        return "mx_valid"

    if cache is not None:
        cached_status = cache.get_email_status(clean_email)
        if cached_status is not None:
            return cached_status

    url = "https://api.millionverifier.com/api/v3/"
    params = {"api": api_key, "email": clean_email, "timeout": 10}
    status = "unknown"
    should_cache = False

    if rate_limiter is not None:
        rate_limiter.acquire()

    try:
        res = session.get(url, params=params, timeout=timeout)
        if res.status_code == 200:
            parsed = res.json().get("result")
            if parsed:
                status = parsed
                should_cache = True
        else:
            logger.warning("MillionVerifier retornou HTTP %s para %s (não cacheado)", res.status_code, clean_email)
    except requests.RequestException as exc:
        logger.error("Erro na validação do e-mail %s (não cacheado): %s", clean_email, exc)

    if cache is not None and should_cache:
        cache.set_email_status(clean_email, status)

    return status


def validate_emails(
    df: pd.DataFrame,
    session: requests.Session | None,
    api_key: str | None = None,
    cache: PipelineCache | None = None,
    timeout: int = 15,
    allow_catch_all: bool = False,
    max_workers: int = 5,
    rate_limit_per_sec: float = 4.0,
    check_mx: bool = True,
    keep_invalid: bool = False,
) -> pd.DataFrame:
    """Valida e-mails em paralelo via DNS MX e MillionVerifier API (se configurada)."""
    _ = session
    if df.empty:
        return df.copy()

    if not api_key:
        logger.info("MILLIONVERIFIER_API_KEY não configurada: validando sintaxe + DNS MX real.")

    validated = df.copy()
    if "email" not in validated.columns:
        validated["email"] = None

    unique_emails = {
        str(em).strip()
        for em in validated["email"].tolist()
        if pd.notna(em) and str(em).strip() and str(em).strip().lower() != "nan"
    }

    if not unique_emails:
        validated["email_status"] = "none"
        return validated if keep_invalid else validated.iloc[0:0].copy()

    logger.info("Validando entregabilidade de %d e-mail(s) único(s)...", len(unique_emails))
    rate_limiter = RateLimiter(calls_per_second=rate_limit_per_sec) if api_key else None
    statuses: dict[str, str] = {}

    with ThreadLocalSessionFactory(pool_maxsize=max(4, max_workers)) as session_factory:
        def _verify_one(em: str) -> tuple[str, str]:
            thread_session = session_factory.get_session()
            st = verify_email_millionverifier(
                email=em,
                session=thread_session,
                api_key=api_key,
                cache=cache,
                timeout=timeout,
                rate_limiter=rate_limiter,
                check_mx=check_mx,
            )
            return em, st

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            futures = {executor.submit(_verify_one, em): em for em in unique_emails}
            for future in as_completed(futures):
                em = futures[future]
                try:
                    _, st = future.result()
                except Exception:
                    st = "unknown"
                statuses[em] = st

    validated["email_status"] = validated["email"].map(
        lambda e: statuses.get(str(e).strip(), "none") if pd.notna(e) and str(e).strip() else "none"
    )
    if api_key:
        accepted_statuses = {"ok", "catch_all"} if allow_catch_all else {"ok"}
    else:
        accepted_statuses = {"mx_valid"}

    if keep_invalid:
        # No modo local preservamos leads sem e-mail válido, mas limpamos o campo email se foi reprovado
        invalid_mask = ~validated["email_status"].isin(accepted_statuses)
        validated.loc[invalid_mask, "email"] = None
        approved_cnt = int((~invalid_mask).sum())
        logger.info(
            "Validação (modo permissivo) concluída: %d e-mail(s) aprovados de %d lead(s).",
            approved_cnt,
            len(validated),
        )
        return validated.reset_index(drop=True)

    valid_df = validated[validated["email_status"].isin(accepted_statuses)].reset_index(drop=True)
    logger.info(
        "E-mails aprovados (%s): %d de %d.",
        "/".join(sorted(accepted_statuses)),
        len(valid_df),
        len(validated),
    )
    return valid_df
