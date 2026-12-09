"""Configurações centralizadas de produção do pipeline de geração de leads B2B."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

APP_VERSION = "2.0.0-beta"
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class PipelineConfig:
    """Parâmetros de execução, credenciais e filtros de negócio para produção."""

    outscraper_api_key: str | None = os.getenv("OUTSCRAPER_API_KEY") or None
    apollo_api_key: str | None = os.getenv("APOLLO_API_KEY") or None
    millionverifier_api_key: str | None = os.getenv("MILLIONVERIFIER_API_KEY") or None

    # Provedores opcionais para motor de mensagens (todos opcionais; Spintax local sempre disponível)
    gemini_api_key: str | None = os.getenv("GEMINI_API_KEY") or None
    groq_api_key: str | None = os.getenv("GROQ_API_KEY") or None
    ollama_url: str = os.getenv("OLLAMA_URL") or "http://localhost:11434"
    ollama_model: str = os.getenv("OLLAMA_MODEL") or "llama3.2"

    cache_db_path: Path = BASE_DIR / "data" / "pipeline_cache.db"
    crm_db_path: Path = BASE_DIR / "data" / "crm.db"
    output_dir: Path = BASE_DIR / "output"

    default_source: str = "auto"  # 'auto', 'outscraper', 'overpass'
    default_prospecting_mode: str = "local"  # 'local' ou 'corporate'
    default_followup_hours: int = 48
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
            "opportunity_score",
            "lead_score",
            "digital_status",
            "commercial_diagnosis",
            "company_name",
            "razao_social",
            "cnae",
            "category",
            "city",
            "state",
            "domain",
            "has_ssl",
            "phone",
            "phone_e164",
            "phone_type",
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
            "facebook_url",
        )
    )
