"""Orquestrador CLI de produção do pipeline automatizado de geração de leads B2B."""

import argparse
import logging
from pathlib import Path
import pandas as pd

from src.cache import PipelineCache
from src.cleaner import process_and_deduplicate
from src.config import APP_VERSION, PipelineConfig
from src.diagnostics import apply_commercial_diagnostics
from src.enricher import batch_enrich
from src.exporter import export_leads
from src.extractor import extract_leads, resolve_source
from src.http_client import create_resilient_session
from src.models import PipelineMetrics
from src.verifier import validate_emails

logger = logging.getLogger("b2b_pipeline.main")


def configure_logging(level_name: str = "INFO") -> None:
    """Configura o logger raiz do pipeline."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )


def load_queries(queries_file: Path | None, inline_queries: list[str] | None) -> list[str]:
    """Carrega palavras-chave + localizações via CLI ou arquivo texto."""
    if inline_queries:
        return [q.strip() for q in inline_queries if q.strip()]
    if queries_file and queries_file.exists():
        lines = queries_file.read_text(encoding="utf-8").splitlines()
        return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    return [
        "Empresas de Tecnologia em São Paulo, SP",
        "Indústrias Metalúrgicas em Campinas, SP",
    ]


def compute_lead_score(df: pd.DataFrame) -> pd.Series:
    """Calcula pontuação de qualificação (0 a 100) para priorização de leads B2B."""
    if df.empty:
        return pd.Series(dtype="int64")

    def _has_text(val: object) -> bool:
        return pd.notna(val) and bool(str(val).strip())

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
        if (pd.notna(reviews) and float(reviews) >= 10) or (pd.notna(rating) and float(rating) >= 4.0):
            score += 10

        return min(score, 100)

    return df.apply(_score_row, axis=1).astype("int64")


def run_pipeline(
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
) -> pd.DataFrame:
    """Executa o pipeline B2B nos modos 'corporate' (e-mail) ou 'local' (diagnóstico + WhatsApp)."""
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
        raw_df = extract_leads(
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
            return pd.DataFrame()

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
        metrics.live_sites_count = int(cleaned_df["site_is_alive"].sum()) if "site_is_alive" in cleaned_df.columns else len(cleaned_df)
        metrics.unique_domains_count = cleaned_df["domain"].dropna().nunique() if not cleaned_df.empty else 0
        if cleaned_df.empty:
            logger.warning("Nenhum registro restante após Etapa 2 (Limpeza).")
            return pd.DataFrame()

        if prospecting_mode == "local":
            # No modo local, enriquecemos e-mail/CNPJ quando possível mas NÃO descartamos leads com telefone/WhatsApp
            has_domain_mask = cleaned_df["domain"].notna() & (cleaned_df["domain"].astype(str).str.strip() != "")
            with_domain = cleaned_df[has_domain_mask].copy()
            without_domain = cleaned_df[~has_domain_mask].copy()

            if not with_domain.empty:
                enriched_part = batch_enrich(
                    df=with_domain,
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
                )
                if not enriched_part.empty:
                    validated_part = validate_emails(
                        df=enriched_part,
                        session=session,
                        api_key=cfg.millionverifier_api_key,
                        cache=cache,
                        timeout=cfg.api_timeout,
                        allow_catch_all=catch_all_flag,
                        max_workers=cfg.max_workers_api,
                        rate_limit_per_sec=cfg.api_rate_limit_per_sec,
                    )
                else:
                    validated_part = pd.DataFrame()

                # Preserva também empresas com domínio que não tiveram e-mail validado mas possuem telefone/WhatsApp
                matched_domains = set(validated_part["domain"].dropna().astype(str)) if not validated_part.empty else set()
                unmatched_with_domain = with_domain[~with_domain["domain"].astype(str).isin(matched_domains)].copy()
                combined_parts = [part for part in (validated_part, unmatched_with_domain, without_domain) if not part.empty]
                valid_df = pd.concat(combined_parts, ignore_index=True) if combined_parts else pd.DataFrame()
            else:
                valid_df = without_domain.copy()

            if valid_df.empty:
                logger.warning("Nenhum lead disponível no modo local.")
                return pd.DataFrame()

            valid_df = apply_commercial_diagnostics(valid_df)
            valid_df["lead_score"] = compute_lead_score(valid_df)
            metrics.enriched_count = int(valid_df["email"].notna().sum()) if "email" in valid_df.columns else 0
            metrics.verified_count = len(valid_df)
        else:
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
            )
            metrics.enriched_count = len(enriched_df)
            if enriched_df.empty:
                logger.warning("Nenhum contato com e-mail encontrado na Etapa 3 (Enriquecimento).")
                return pd.DataFrame()

            valid_df = validate_emails(
                df=enriched_df,
                session=session,
                api_key=cfg.millionverifier_api_key,
                cache=cache,
                timeout=cfg.api_timeout,
                allow_catch_all=catch_all_flag,
                max_workers=cfg.max_workers_api,
                rate_limit_per_sec=cfg.api_rate_limit_per_sec,
            )
            metrics.verified_count = len(valid_df)
            if valid_df.empty:
                logger.warning("Nenhum e-mail aprovado após Etapa 4 (Validação).")
                return pd.DataFrame()

            valid_df = apply_commercial_diagnostics(valid_df)
            valid_df["lead_score"] = compute_lead_score(valid_df)

        logger.info(metrics.format_summary(APP_VERSION))

        output_path = cfg.output_dir / output_filename
        export_leads(valid_df, output_path=output_path, export_columns=cfg.export_columns)
        return valid_df
    finally:
        session.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pipeline B2B de Geração e Enriquecimento de Leads")
    parser.add_argument("--version", action="version", version=f"b2b_lead_pipeline {APP_VERSION}")
    parser.add_argument(
        "--source",
        choices=("auto", "outscraper", "overpass"),
        default="auto",
        help="Fonte de extração ('auto' usa Outscraper se houver chave, senão Overpass/OSM)",
    )
    parser.add_argument(
        "--mode",
        choices=("local", "corporate"),
        default="local",
        help="Modo de prospecção: 'local' (preserva sem site/agregador + diagnóstico) ou 'corporate' (apenas e-mail corporativo)",
    )
    parser.add_argument("--queries-file", type=Path, help="Arquivo .txt com uma busca por linha")
    parser.add_argument("--query", action="append", help="Busca inline (pode ser repetida)")
    parser.add_argument("--limit", type=int, default=100, help="Limite de resultados por busca")
    parser.add_argument("--output", default="leads_b2b_qualificados.xlsx", help="Nome do arquivo de saída (.xlsx ou .csv)")
    parser.add_argument("--skip-live-check", action="store_true", help="Pula checagem HTTP de site ativo")
    parser.add_argument("--no-site-scrape", action="store_true", help="Desativa extração de contatos no HTML do site")
    parser.add_argument("--no-cnpj-enrich", action="store_true", help="Desativa consulta de CNPJ na BrasilAPI")
    parser.add_argument("--allow-catch-all", action="store_true", help="Inclui e-mails classificados como catch_all")
    parser.add_argument("--cache-ttl-days", type=int, default=30, help="Expiração do cache SQLite em dias (0 = sem expiração)")
    parser.add_argument("--no-cache", action="store_true", help="Desativa leitura/escrita no cache SQLite")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"), help="Nível de log")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    configure_logging(args.log_level)
    search_queries = load_queries(args.queries_file, args.query)
    result = run_pipeline(
        queries=search_queries,
        limit_per_query=args.limit,
        output_filename=args.output,
        source=args.source,
        skip_live_site_check=args.skip_live_check,
        use_cache=not args.no_cache,
        allow_catch_all=args.allow_catch_all,
        cache_ttl_days=args.cache_ttl_days,
        scrape_site_contacts=not args.no_site_scrape,
        enable_cnpj_enrichment=not args.no_cnpj_enrich,
        mode=args.mode,
    )
    print(f"\nTotal de leads válidos exportados: {len(result)}")
    if not result.empty:
        print(result.head().to_string(index=False))
