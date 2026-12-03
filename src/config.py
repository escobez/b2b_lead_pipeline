"""Configurações centralizadas de produção do pipeline de geração de leads B2B."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

APP_VERSION = "1.0.0"
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class PipelineConfig:
    """Parâmetros de execução, credenciais e filtros de negócio para produção."""

    outscraper_api_key: str | None = os.getenv("OUTSCRAPER_API_KEY") or None
    apollo_api_key: str | None = os.getenv("APOLLO_API_KEY") or None
    millionverifier_api_key: str | None = os.getenv("MILLIONVERIFIER_API_KEY") or None

    cache_db_path: Path = BASE_DIR / "data" / "pipeline_cache.db"
    output_dir: Path = BASE_DIR / "output"

    default_source: str = "auto"  # 'auto', 'outscraper', 'overpass'
    max_workers_http: int = 20
    max_workers_api: int = 5
    api_rate_limit_per_sec: float = 4.0
    brasilapi_rate_limit_per_sec: float = 0.35
    http_timeout: int = 6
    api_timeout: int = 15
    cache_ttl_days: int = 30
    allow_catch_all: bool = False
    scrape_site_contacts: bool = True
    enable_cnpj_enrichment: bool = True

    ignored_domains: tuple[str, ...] = (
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

    target_seniorities: tuple[str, ...] = (
        "owner",
        "founder",
        "c_suite",
        "partner",
        "director",
    )
    target_titles: tuple[str, ...] = (
        "CEO",
        "Founder",
        "Co-Founder",
        "Owner",
        "Sócio",
        "Sócia",
        "Diretor",
        "Diretora",
        "Presidente",
    )
    export_columns: tuple[str, ...] = field(
        default=(
            "lead_score",
            "company_name",
            "razao_social",
            "cnae",
            "category",
            "city",
            "state",
            "domain",
            "phone",
            "whatsapp",
            "cnpj",
            "first_name",
            "last_name",
            "title",
            "seniority",
            "email",
            "email_status",
            "email_source",
            "scraped_emails",
            "linkedin_url",
            "social_url",
        )
    )
