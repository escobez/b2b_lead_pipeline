"""Modelos de dados tipados para o pipeline de geração de leads B2B."""

from dataclasses import dataclass, field


@dataclass(slots=True)
class SiteScrapeResult:
    """Resultado da verificação de disponibilidade, relevância e raspagem HTML de um domínio."""

    is_alive: bool = False
    has_ssl: bool = False
    site_health: str = "offline"  # 'online_relevant' | 'irrelevant_content' | 'redirected_social' | 'offline'
    site_details: str = ""
    redirected_social_url: str | None = None
    scraped_emails: list[str] = field(default_factory=list)
    whatsapp: str | None = None
    linkedin_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    cnpj: str | None = None

    def to_dict(self) -> dict:
        return {
            "is_alive": self.is_alive,
            "has_ssl": self.has_ssl,
            "site_health": self.site_health,
            "site_details": self.site_details,
            "redirected_social_url": self.redirected_social_url,
            "scraped_emails": self.scraped_emails,
            "whatsapp": self.whatsapp,
            "linkedin_url": self.linkedin_url,
            "instagram_url": self.instagram_url,
            "facebook_url": self.facebook_url,
            "cnpj": self.cnpj,
        }


@dataclass(slots=True)
class PipelineMetrics:
    """Métricas consolidadas do funil de extração, qualificação e exportação."""

    extracted_count: int = 0
    unique_domains_count: int = 0
    live_sites_count: int = 0
    enriched_count: int = 0
    verified_count: int = 0
    source_used: str = "auto"

    def format_summary(self, version: str) -> str:
        return (
            f"Resumo do Funil (v{version} | fonte={self.source_used}) | "
            f"Extraídos: {self.extracted_count} -> "
            f"Domínios Únicos: {self.unique_domains_count} -> "
            f"Sites Ativos: {self.live_sites_count} -> "
            f"Com E-mail: {self.enriched_count} -> "
            f"Aprovados: {self.verified_count}"
        )
