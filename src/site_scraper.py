"""Scraper HTML leve para extração e validação de contatos públicos em websites."""

import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
import requests

from .models import SiteScrapeResult

logger = logging.getLogger("b2b_pipeline.site_scraper")

MAX_HTML_BYTES = 512 * 1024  # 512 KB

EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
CNPJ_REGEX = re.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b")
WHATSAPP_REGEX = re.compile(
    r"(?:https?://(?:wa\.me/|api\.whatsapp\.com/send\?[^\s\"'<>]*phone=|web\.whatsapp\.com/send\?[^\s\"'<>]*phone=)|whatsapp://send\?[^\s\"'<>]*phone=)(\+?\d[\d\s-]{8,18})?",
    re.IGNORECASE,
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
        elif not instagram_url and "instagram.com/" in lower_href:
            instagram_url = href
        elif not facebook_url and ("facebook.com/" in lower_href or "fb.com/" in lower_href):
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
) -> SiteScrapeResult:
    """Verifica se o domínio está ativo (HTTPS/HTTP), checa SSL e opcionalmente raspa contatos públicos."""
    for scheme in ("https", "http"):
        base_url = f"{scheme}://{domain}"
        try:
            resp = session.head(base_url, timeout=timeout, allow_redirects=True)
            status = resp.status_code
            final_url = str(resp.url or base_url)
            has_ssl = final_url.lower().startswith("https://")
            resp.close()

            if status < 400 and not scrape_contacts:
                return SiteScrapeResult(is_alive=True, has_ssl=has_ssl)

            if status < 400 or status in (403, 405, 406):
                resp_get = session.get(base_url, timeout=timeout, allow_redirects=True, stream=True)
                try:
                    if resp_get.status_code >= 400:
                        continue
                    final_get_url = str(resp_get.url or base_url)
                    has_ssl = final_get_url.lower().startswith("https://")
                    if not scrape_contacts:
                        return SiteScrapeResult(is_alive=True, has_ssl=has_ssl)
                    html = _read_limited_html(resp_get)
                    contacts = extract_contacts_from_html(html, domain=domain, base_url=final_get_url)
                finally:
                    resp_get.close()

                if (not contacts["scraped_emails"] or not contacts["whatsapp"]) and contacts["contact_urls"]:
                    try:
                        c_resp = session.get(
                            contacts["contact_urls"][0],
                            timeout=timeout,
                            allow_redirects=True,
                            stream=True,
                        )
                        try:
                            if c_resp.status_code < 400:
                                c_html = _read_limited_html(c_resp)
                                extra = extract_contacts_from_html(c_html, domain=domain, base_url=c_resp.url)
                                contacts = _merge_contacts(contacts, extra)
                        finally:
                            c_resp.close()
                    except requests.RequestException:
                        pass

                return SiteScrapeResult(
                    is_alive=True,
                    has_ssl=has_ssl,
                    scraped_emails=contacts["scraped_emails"],
                    whatsapp=contacts["whatsapp"],
                    linkedin_url=contacts["linkedin_url"],
                    instagram_url=contacts["instagram_url"],
                    facebook_url=contacts["facebook_url"],
                    cnpj=contacts["cnpj"],
                )
        except requests.RequestException:
            continue

    return SiteScrapeResult(is_alive=False, has_ssl=False)
