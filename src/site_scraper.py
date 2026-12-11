"""Scraper HTML leve para verificação de relevância, SSL, redirecionamento e contatos públicos."""

from html import unescape
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
import requests

from .models import SiteScrapeResult

logger = logging.getLogger("b2b_pipeline.site_scraper")

MAX_HTML_BYTES = 256 * 1024  # 256 KB

EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
CNPJ_REGEX = re.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b")
WHATSAPP_REGEX = re.compile(
    r"(?:https?://(?:wa\.me/|api\.whatsapp\.com/send\?[^\s\"'<>]*phone=|web\.whatsapp\.com/send\?[^\s\"'<>]*phone=)|whatsapp://send\?[^\s\"'<>]*phone=)(\+?\d[\d\s-]{8,18})?",
    re.IGNORECASE,
)

SOCIAL_AND_DIRECTORY_DOMAINS: tuple[str, ...] = (
    "instagram.com",
    "instagr.am",
    "facebook.com",
    "fb.com",
    "fb.me",
    "linkedin.com",
    "linktr.ee",
    "linktree.com",
    "wa.me",
    "api.whatsapp.com",
    "whatsapp.com",
    "bit.ly",
    "ifood.com.br",
    "rappi.com.br",
    "ubereats.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "t.me",
    "telegram.me",
    "goo.gl",
    "g.page",
    "beacons.ai",
    "bio.link",
    "carrd.co",
)

IRRELEVANT_CONTENT_MARKERS: tuple[str, ...] = (
    "domain for sale",
    "buy this domain",
    "this domain is for sale",
    "domínio à venda",
    "dominio a venda",
    "domínio registrado",
    "dominio registrado",
    "em construção",
    "em construcao",
    "site em construção",
    "site em construcao",
    "em manutenção",
    "em manutencao",
    "coming soon",
    "under construction",
    "apache2 ubuntu default page",
    "apache2 debian default page",
    "welcome to nginx",
    "iis windows server",
    "default web site page",
    "index of /",
    "sedoparking",
    "hugedomains",
    "afternic",
    "godaddy",
    "parked domain",
    "domain is parked",
    "account suspended",
    "conta suspensa",
    "temporariamente indisponível",
    "temporariamente indisponivel",
    "página não encontrada",
    "pagina nao encontrada",
    "page not found",
    "404 not found",
    "403 forbidden",
    "este site não está disponível",
    "este dominio esta estacionado",
    "hospedagem expirada",
)

NOISY_EMAIL_DOMAINS = (
    "sentry.io",
    "wixpress.com",
    "example.com",
    "wordpress.org",
    "schema.org",
    "w3.org",
    "googleapis.com",
)
NOISY_EMAIL_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
CONTACT_PATH_HINTS = ("contato", "fale-conosco", "contact", "sobre", "quem-somos")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def is_social_or_directory_url(
    url: str | None,
    ignored_domains: tuple[str, ...] = SOCIAL_AND_DIRECTORY_DOMAINS,
) -> bool:
    """Identifica se uma URL aponta para rede social, WhatsApp, agregador ou Google Maps."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False

    for dom in ignored_domains:
        d = dom.lower().lstrip(".")
        if host == d or host.endswith(f".{d}"):
            return True

    if host in {"google.com", "google.com.br"} and "/maps" in cleaned.lower():
        return True

    return False


def _extract_title_and_visible_text(html_text: str) -> tuple[str, str]:
    title_match = _TITLE_RE.search(html_text)
    title = ""
    if title_match:
        title = _WHITESPACE_RE.sub(" ", unescape(title_match.group(1))).strip()

    without_scripts = _SCRIPT_STYLE_RE.sub(" ", html_text)
    plain = _TAG_RE.sub(" ", without_scripts)
    plain = _WHITESPACE_RE.sub(" ", unescape(plain)).strip()
    return title[:120], plain


def analyze_html_relevance(html_text: str, status_code: int = 200) -> tuple[str, str]:
    """Classifica HTML em 'online_relevant' ou 'irrelevant_content' (parked/em construção/vazio)."""
    if not html_text or not html_text.strip():
        return "irrelevant_content", "Página sem conteúdo HTML visível"

    title, visible_text = _extract_title_and_visible_text(html_text)
    combined_lower = f"{title} {visible_text[:2500]}".lower()

    for marker in IRRELEVANT_CONTENT_MARKERS:
        if marker in combined_lower:
            reason = f"Conteúdo irrelevante/estacionado ({marker})"
            if title:
                reason = f"{reason} — {title}"
            return "irrelevant_content", reason[:180]

    if len(visible_text) < 80:
        reason = f"Conteúdo insuficiente ({len(visible_text)} chars visíveis)"
        if title:
            reason = f"{reason} — {title}"
        return "irrelevant_content", reason[:180]

    detail = f"Online ({status_code})"
    if title:
        detail = f"{detail} — {title}"
    return "online_relevant", detail[:180]


def is_valid_cnpj(cnpj: str) -> bool:
    """Valida dígitos verificadores de um CNPJ brasileiro (módulo 11)."""
    digits = re.sub(r"\D", "", cnpj or "")
    if len(digits) != 14 or digits == digits[0] * 14:
        return False

    def _calc_digit(base: str, weights: tuple[int, ...]) -> str:
        total = sum(int(d) * w for d, w in zip(base, weights))
        rem = total % 11
        return "0" if rem < 2 else str(11 - rem)

    w1 = (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    w2 = (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    d1 = _calc_digit(digits[:12], w1)
    d2 = _calc_digit(digits[:12] + d1, w2)
    return digits[-2:] == d1 + d2


def _clean_emails(candidates: list[str], domain: str) -> list[str]:
    seen: set[str] = set()
    same_domain: list[str] = []
    other_domain: list[str] = []

    for raw in candidates:
        email = raw.strip().lower().rstrip(".,;:")
        if not email or email in seen:
            continue
        if any(email.endswith(ext) for ext in NOISY_EMAIL_EXTENSIONS):
            continue
        email_domain = email.split("@", 1)[-1]
        if any(noisy in email_domain for noisy in NOISY_EMAIL_DOMAINS):
            continue
        seen.add(email)
        if email_domain == domain or email_domain.endswith(f".{domain}"):
            same_domain.append(email)
        else:
            other_domain.append(email)

    return same_domain + other_domain


def extract_contacts_from_html(html: str, domain: str, base_url: str = "") -> dict[str, Any]:
    """Extrai e-mails, WhatsApp, redes sociais, CNPJ validado e links de contato do HTML."""
    if not html:
        return {
            "scraped_emails": [],
            "whatsapp": None,
            "linkedin_url": None,
            "instagram_url": None,
            "facebook_url": None,
            "cnpj": None,
            "contact_urls": [],
        }

    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    email_candidates = EMAIL_REGEX.findall(text)
    whatsapp_url: str | None = None
    linkedin_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    contact_urls: list[str] = []

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        lower_href = href.lower()

        if lower_href.startswith("mailto:"):
            addr = href[7:].split("?")[0].strip()
            if addr:
                email_candidates.append(addr)
            continue

        if not whatsapp_url and (
            "wa.me/" in lower_href
            or "api.whatsapp.com" in lower_href
            or "web.whatsapp.com" in lower_href
            or lower_href.startswith("whatsapp://")
        ):
            whatsapp_url = href
        elif not linkedin_url and "linkedin.com/" in lower_href:
            linkedin_url = href
        elif not instagram_url and ("instagram.com/" in lower_href or "instagr.am/" in lower_href):
            instagram_url = href
        elif not facebook_url and ("facebook.com/" in lower_href or "fb.com/" in lower_href or "fb.me/" in lower_href):
            facebook_url = href

        if base_url and any(hint in lower_href for hint in CONTACT_PATH_HINTS):
            resolved = urljoin(base_url, href)
            parsed = urlparse(resolved)
            if domain in parsed.netloc.lower() and resolved not in contact_urls:
                contact_urls.append(resolved)

    if not whatsapp_url:
        wa_match = WHATSAPP_REGEX.search(html)
        if wa_match:
            whatsapp_url = wa_match.group(0)

    valid_cnpj: str | None = None
    for candidate_cnpj in CNPJ_REGEX.findall(text):
        if is_valid_cnpj(candidate_cnpj):
            valid_cnpj = candidate_cnpj
            break

    return {
        "scraped_emails": _clean_emails(email_candidates, domain),
        "whatsapp": whatsapp_url,
        "linkedin_url": linkedin_url,
        "instagram_url": instagram_url,
        "facebook_url": facebook_url,
        "cnpj": valid_cnpj,
        "contact_urls": contact_urls[:2],
    }


def _read_limited_html(response: requests.Response) -> str:
    content_type = (response.headers.get("Content-Type") or "").lower()
    if content_type and "text/html" not in content_type and "application/xhtml" not in content_type:
        return ""
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=16384):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= MAX_HTML_BYTES:
            break
    raw = b"".join(chunks)
    encoding = response.encoding or "utf-8"
    return raw.decode(encoding, errors="replace")


def _merge_contacts(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    merged_emails = list(dict.fromkeys(base.get("scraped_emails", []) + extra.get("scraped_emails", [])))
    return {
        "scraped_emails": merged_emails,
        "whatsapp": base.get("whatsapp") or extra.get("whatsapp"),
        "linkedin_url": base.get("linkedin_url") or extra.get("linkedin_url"),
        "instagram_url": base.get("instagram_url") or extra.get("instagram_url"),
        "facebook_url": base.get("facebook_url") or extra.get("facebook_url"),
        "cnpj": base.get("cnpj") or extra.get("cnpj"),
    }


def fetch_and_scrape_site(
    domain: str,
    session: requests.Session,
    timeout: int = 6,
    scrape_contacts: bool = True,
    ignored_domains: tuple[str, ...] = SOCIAL_AND_DIRECTORY_DOMAINS,
) -> SiteScrapeResult:
    """Verifica disponibilidade, SSL, redirect para rede social, relevância HTML e contatos públicos."""
    req_timeout: tuple[float, float] | int = (min(3.0, float(timeout)), float(timeout)) if timeout > 0 else timeout

    for scheme in ("https", "http"):
        base_url = f"{scheme}://{domain}"
        try:
            if not scrape_contacts:
                resp = session.head(base_url, timeout=req_timeout, allow_redirects=True)
                try:
                    status = resp.status_code
                    final_url = str(resp.url or base_url)
                finally:
                    resp.close()

                has_ssl = final_url.lower().startswith("https://")
                if is_social_or_directory_url(final_url, ignored_domains=ignored_domains):
                    return SiteScrapeResult(
                        is_alive=False,
                        has_ssl=has_ssl,
                        site_health="redirected_social",
                        site_details=f"Domínio redireciona para rede social/agregador ({final_url})",
                        redirected_social_url=final_url,
                    )
                if status < 400:
                    return SiteScrapeResult(
                        is_alive=True,
                        has_ssl=has_ssl,
                        site_health="online_relevant",
                        site_details=f"Online ({status})",
                    )
                if status not in (403, 405, 406):
                    continue

            # Quando scrape_contacts=True (ou HEAD bloqueado por WAF), faz GET direto em stream (metade das requisições)
            resp_get = session.get(base_url, timeout=req_timeout, allow_redirects=True, stream=True)
            try:
                status_get = resp_get.status_code
                final_get_url = str(resp_get.url or base_url)
                has_ssl = final_get_url.lower().startswith("https://")

                if is_social_or_directory_url(final_get_url, ignored_domains=ignored_domains):
                    return SiteScrapeResult(
                        is_alive=False,
                        has_ssl=has_ssl,
                        site_health="redirected_social",
                        site_details=f"Domínio redireciona para rede social/agregador ({final_get_url})",
                        redirected_social_url=final_get_url,
                    )

                if status_get >= 400:
                    continue

                if not scrape_contacts:
                    return SiteScrapeResult(
                        is_alive=True,
                        has_ssl=has_ssl,
                        site_health="online_relevant",
                        site_details=f"Online ({status_get})",
                    )

                html = _read_limited_html(resp_get)
                site_health, site_details = analyze_html_relevance(html, status_code=status_get)
                contacts = extract_contacts_from_html(html, domain=domain, base_url=final_get_url)
            finally:
                resp_get.close()

            if (not contacts["scraped_emails"] or not contacts["whatsapp"]) and contacts["contact_urls"]:
                try:
                    c_resp = session.get(
                        contacts["contact_urls"][0],
                        timeout=req_timeout,
                        allow_redirects=True,
                        stream=True,
                    )
                    try:
                        if c_resp.status_code < 400:
                            c_html = _read_limited_html(c_resp)
                            extra = extract_contacts_from_html(c_html, domain=domain, base_url=str(c_resp.url))
                            contacts = _merge_contacts(contacts, extra)
                    finally:
                        c_resp.close()
                except requests.RequestException:
                    pass

            return SiteScrapeResult(
                is_alive=True,
                has_ssl=has_ssl,
                site_health=site_health,
                site_details=site_details,
                scraped_emails=contacts["scraped_emails"],
                whatsapp=contacts["whatsapp"],
                linkedin_url=contacts["linkedin_url"],
                instagram_url=contacts["instagram_url"],
                facebook_url=contacts["facebook_url"],
                cnpj=contacts["cnpj"],
            )
        except requests.RequestException:
            continue

    return SiteScrapeResult(
        is_alive=False,
        has_ssl=False,
        site_health="offline",
        site_details="Domínio inacessível ou fora do ar",
    )
