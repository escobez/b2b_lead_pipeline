"""Orquestrador CLI de produção do pipeline automatizado de geração de leads B2B."""

import argparse
import logging
from pathlib import Path
import pandas as pd

from src.config import APP_VERSION, PipelineConfig
from src.extractor import extract_leads
from src.pipeline_service import compute_lead_score, execute_pipeline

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
    save_to_crm: bool = False,
    campaign_name: str = "geral",
) -> pd.DataFrame:
    """Executa o pipeline B2B nos modos 'corporate' (e-mail) ou 'local' (diagnóstico + WhatsApp)."""
    result = execute_pipeline(
        queries=queries,
        limit_per_query=limit_per_query,
        output_filename=output_filename,
        source=source,
        skip_live_site_check=skip_live_site_check,
        use_cache=use_cache,
        allow_catch_all=allow_catch_all,
        cache_ttl_days=cache_ttl_days,
        scrape_site_contacts=scrape_site_contacts,
        enable_cnpj_enrichment=enable_cnpj_enrichment,
        config=config,
        mode=mode,
        save_to_crm=save_to_crm,
        campaign_name=campaign_name,
        extract_fn=extract_leads,
    )
    return result.df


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
    parser.add_argument("--save-crm", action="store_true", help="Salva leads diretamente no Mini-CRM SQLite")
    parser.add_argument("--campaign", default="geral", help="Nome da campanha ao salvar no Mini-CRM")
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
        save_to_crm=args.save_crm,
        campaign_name=args.campaign,
    )
    print(f"\nTotal de leads válidos exportados: {len(result)}")
    if not result.empty:
        print(result.head().to_string(index=False))
