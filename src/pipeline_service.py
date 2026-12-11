"""Serviço desacoplado de orquestração do pipeline (compartilhado por CLI, Streamlit e futura API FastAPI)."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Callable
import pandas as pd

from .cache import PipelineCache
from .cleaner import process_and_deduplicate
from .config import APP_VERSION, PipelineConfig
from .crm_store import CRMStore
from .diagnostics import apply_commercial_diagnostics
from .enricher import batch_enrich
from .exporter import export_leads
from .extractor import extract_leads, resolve_source
from .http_client import create_resilient_session
from .models import PipelineMetrics
from .verifier import validate_emails

logger = logging.getLogger("b2b_pipeline.service")

ProgressCallback = Callable[[str, str, int], None]


@dataclass(slots=True)
class PipelineRunResult:
    """Resultado estruturado de uma execução completa da engine (pronto para consumo via API)."""

    df: pd.DataFrame
    metrics: PipelineMetrics
    output_path: Path | None = None
    crm_stats: dict[str, int] | None = None


def compute_lead_score(df: pd.DataFrame) -> pd.Series:
    """Calcula pontuação de qualificação (0 a 100) para priorização de leads B2B."""
    if df.empty:
        return pd.Series(dtype="int64")

    def _has_text(val: object) -> bool:
        return pd.notna(val) and bool(str(val).strip()) and str(val).strip().lower() != "nan"

    def _score_row(row: pd.Series) -> int:
        score = 0
        email_status = row.get("email_status")
        if email_status == "ok":
            score += 30
        elif email_status == "mx_valid":
            score += 20
        elif email_status == "catch_all":
            score += 15

        email_source = row.get("email_source")
        if email_source == "apollo":
            score += 20
        elif email_source in ("site_scrape", "maps"):
            score += 10

        if _has_text(row.get("title")):
            score += 15

        if _has_text(row.get("whatsapp")) or _has_text(row.get("phone")):
            score += 15

        if _has_text(row.get("cnpj")) or _has_text(row.get("razao_social")):
            score += 10

        reviews = row.get("reviews")
        rating = row.get("rating")
        try:
            has_rep = (pd.notna(reviews) and float(reviews) >= 10) or (
                pd.notna(rating) and float(rating) >= 4.0
            )
        except (TypeError, ValueError):
            has_rep = False
        if has_rep:
            score += 10

        return min(score, 100)

    return df.apply(_score_row, axis=1).astype("int64")


def _notify(callback: ProgressCallback | None, stage: str, message: str, pct: int) -> None:
    if callback is not None:
        try:
            callback(stage, message, pct)
        except Exception:
            pass


def execute_pipeline(
    queries: list[str],
    limit_per_query: int = 100,
    output_filename: str = "leads_b2b_qualificados.xlsx",
    source: str | None = None,
    skip_live_site_check: bool = False,
    use_cache: bool = True,
    allow_catch_all: bool | None = None,
    cache_ttl_days: int | None = None,
    scrape_site_contacts: bool | None = None,
    enable_cnpj_enrichment: bool | None = None,
    config: PipelineConfig | None = None,
    mode: str = "corporate",
    save_to_crm: bool = False,
    campaign_name: str = "geral",
    export_output: bool = True,
    progress_callback: ProgressCallback | None = None,
    extract_fn=extract_leads,
) -> PipelineRunResult:
    """Executa o pipeline B2B nos modos 'local' ou 'corporate' retornando resultado estruturado."""
    cfg = config or PipelineConfig()
    ttl = cfg.cache_ttl_days if cache_ttl_days is None else cache_ttl_days
    catch_all_flag = cfg.allow_catch_all if allow_catch_all is None else allow_catch_all
    scrape_flag = cfg.scrape_site_contacts if scrape_site_contacts is None else scrape_site_contacts
    cnpj_flag = cfg.enable_cnpj_enrichment if enable_cnpj_enrichment is None else enable_cnpj_enrichment
    requested_source = source or cfg.default_source
    prospecting_mode = (mode or "corporate").strip().lower()

    effective_source = resolve_source(requested_source, cfg.outscraper_api_key)
    metrics = PipelineMetrics(source_used=effective_source)

    session = create_resilient_session(pool_maxsize=cfg.max_workers_http)
    cache = PipelineCache(cfg.cache_db_path, ttl_days=ttl) if use_cache else None

    try:
        _notify(progress_callback, "extract", f"Extraindo leads ({effective_source} | modo={prospecting_mode})...", 15)
        try:
            raw_df = extract_fn(
                queries=queries,
                limit_per_query=limit_per_query,
                session=session,
                source=effective_source,
                api_key=cfg.outscraper_api_key,
                cache=cache,
                prospecting_mode=prospecting_mode,
            )
        except TypeError:
            # Retrocompatibilidade com stubs/mocks de teste que não declaram prospecting_mode
            raw_df = extract_fn(
                queries=queries,
                limit_per_query=limit_per_query,
                session=session,
                source=effective_source,
                api_key=cfg.outscraper_api_key,
                cache=cache,
            )

        metrics.extracted_count = len(raw_df)
        if raw_df.empty:
            logger.warning("Nenhum registro retornado na Etapa 1 (Extração).")
            return PipelineRunResult(df=pd.DataFrame(), metrics=metrics)

        _notify(progress_callback, "clean", f"Verificando sites, SSL, relevância e telefones ({len(raw_df)} brutos)...", 40)
        cleaned_df = process_and_deduplicate(
            df=raw_df,
            session=session,
            cache=cache,
            check_live_sites=not skip_live_site_check,
            max_workers=cfg.max_workers_http,
            timeout=cfg.http_timeout,
            ignored_domains=cfg.ignored_domains,
            scrape_site_contacts=scrape_flag,
            prospecting_mode=prospecting_mode,
        )
        metrics.live_sites_count = (
            int(cleaned_df["site_is_alive"].sum()) if "site_is_alive" in cleaned_df.columns else len(cleaned_df)
        )
        metrics.unique_domains_count = cleaned_df["domain"].dropna().nunique() if not cleaned_df.empty else 0
        if cleaned_df.empty:
            logger.warning("Nenhum registro restante após Etapa 2 (Limpeza).")
            return PipelineRunResult(df=pd.DataFrame(), metrics=metrics)

        if prospecting_mode == "local":
            _notify(progress_callback, "enrich", f"Enriquecendo CNPJ/QSA e contatos locais ({len(cleaned_df)} leads)...", 65)
            # No modo local enriquecemos CNPJ/QSA e contatos SEM descartar empresas sem e-mail!
            enriched_df = batch_enrich(
                df=cleaned_df,
                session=session,
                target_titles=cfg.target_titles,
                target_seniorities=cfg.target_seniorities,
                api_key=cfg.apollo_api_key,
                cache=cache,
                timeout=cfg.api_timeout,
                max_workers=cfg.max_workers_api,
                rate_limit_per_sec=cfg.api_rate_limit_per_sec,
                enable_cnpj_enrichment=cnpj_flag,
                brasilapi_rate_limit_per_sec=cfg.brasilapi_rate_limit_per_sec,
                require_email=False,
            )

            _notify(progress_callback, "verify", "Validando e-mails encontrados e calculando diagnóstico comercial...", 80)
            valid_df = validate_emails(
                df=enriched_df,
                session=session,
                api_key=cfg.millionverifier_api_key,
                cache=cache,
                timeout=cfg.api_timeout,
                allow_catch_all=catch_all_flag,
                max_workers=cfg.max_workers_api,
                rate_limit_per_sec=cfg.api_rate_limit_per_sec,
                keep_invalid=True,
            )
            if valid_df.empty:
                logger.warning("Nenhum lead disponível no modo local.")
                return PipelineRunResult(df=pd.DataFrame(), metrics=metrics)

            valid_df = apply_commercial_diagnostics(valid_df)
            valid_df["lead_score"] = compute_lead_score(valid_df)
            metrics.enriched_count = int(valid_df["email"].notna().sum()) if "email" in valid_df.columns else 0
            metrics.verified_count = len(valid_df)
        else:
            _notify(progress_callback, "enrich", f"Enriquecendo decisores e CNPJ ({len(cleaned_df)} domínios)...", 65)
            enriched_df = batch_enrich(
                df=cleaned_df,
                session=session,
                target_titles=cfg.target_titles,
                target_seniorities=cfg.target_seniorities,
                api_key=cfg.apollo_api_key,
                cache=cache,
                timeout=cfg.api_timeout,
                max_workers=cfg.max_workers_api,
                rate_limit_per_sec=cfg.api_rate_limit_per_sec,
                enable_cnpj_enrichment=cnpj_flag,
                brasilapi_rate_limit_per_sec=cfg.brasilapi_rate_limit_per_sec,
                require_email=True,
            )
            metrics.enriched_count = len(enriched_df)
            if enriched_df.empty:
                logger.warning("Nenhum contato com e-mail encontrado na Etapa 3 (Enriquecimento).")
                return PipelineRunResult(df=pd.DataFrame(), metrics=metrics)

            _notify(progress_callback, "verify", f"Validando entregabilidade de {len(enriched_df)} e-mail(s)...", 80)
            valid_df = validate_emails(
                df=enriched_df,
                session=session,
                api_key=cfg.millionverifier_api_key,
                cache=cache,
                timeout=cfg.api_timeout,
                allow_catch_all=catch_all_flag,
                max_workers=cfg.max_workers_api,
                rate_limit_per_sec=cfg.api_rate_limit_per_sec,
                keep_invalid=False,
            )
            metrics.verified_count = len(valid_df)
            if valid_df.empty:
                logger.warning("Nenhum e-mail aprovado após Etapa 4 (Validação).")
                return PipelineRunResult(df=pd.DataFrame(), metrics=metrics)

            valid_df = apply_commercial_diagnostics(valid_df)
            valid_df["lead_score"] = compute_lead_score(valid_df)

        logger.info(metrics.format_summary(APP_VERSION))

        exported_path: Path | None = None
        if export_output:
            _notify(progress_callback, "export", "Exportando planilha formatada...", 92)
            target_path = cfg.output_dir / output_filename
            exported_path = export_leads(valid_df, output_path=target_path, export_columns=cfg.export_columns)

        crm_stats: dict[str, int] | None = None
        if save_to_crm and not valid_df.empty:
            _notify(progress_callback, "crm", "Sincronizando leads no Mini-CRM SQLite...", 97)
            crm = CRMStore(cfg.crm_db_path)
            crm_stats = crm.upsert_leads_from_df(valid_df, campaign_name=campaign_name)

        _notify(progress_callback, "done", f"Concluído com {len(valid_df)} lead(s).", 100)
        return PipelineRunResult(
            df=valid_df,
            metrics=metrics,
            output_path=exported_path,
            crm_stats=crm_stats,
        )
    finally:
        session.close()
