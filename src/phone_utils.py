"""Utilitários de normalização e classificação de telefones brasileiros (Fixo vs. Celular/WhatsApp)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat, PhoneNumberType

WA_PHONE_REGEX = re.compile(
    r"(?:wa\.me/|phone=)(\+?\d[\d\s\-().]{7,20})",
    re.IGNORECASE,
)


def extract_phone_from_whatsapp_url(url: str | None) -> str | None:
    """Extrai o número de telefone (apenas dígitos) de uma URL de WhatsApp."""
    if not url or not isinstance(url, str):
        return None
    text = url.strip()
    if not text:
        return None

    try:
        parsed = urlparse(text)
        query_params = parse_qs(parsed.query)
        if "phone" in query_params and query_params["phone"]:
            digits = re.sub(r"\D", "", query_params["phone"][0])
            if len(digits) >= 10:
                return digits
    except Exception:
        pass

    match = WA_PHONE_REGEX.search(text)
    if match:
        digits = re.sub(r"\D", "", match.group(1))
        if len(digits) >= 10:
            return digits
    return None


def normalize_br_phone(raw_phone: Any) -> dict[str, Any]:
    """Normaliza telefone brasileiro para E.164 (sem '+') e classifica Fixo vs. Celular/WhatsApp."""
    empty = {
        "phone_e164": None,
        "phone_type": "invalid",
        "is_whatsapp_likely": False,
        "whatsapp_url": None,
    }
    if not raw_phone or not isinstance(raw_phone, str):
        return empty

    cleaned = raw_phone.strip()
    if not cleaned:
        return empty

    # Se vier uma URL de WhatsApp no campo, extrai os dígitos primeiro
    if "wa.me" in cleaned.lower() or "whatsapp" in cleaned.lower():
        extracted = extract_phone_from_whatsapp_url(cleaned)
        if extracted:
            cleaned = extracted

    digits_only = re.sub(r"\D", "", cleaned)
    if len(digits_only) < 8:
        return empty

    # Trata números 0800 / 0300 explicitamente
    if digits_only.startswith(("0800", "0300", "4004", "3003")):
        return {
            "phone_e164": digits_only,
            "phone_type": "toll_free",
            "is_whatsapp_likely": False,
            "whatsapp_url": None,
        }

    # Normaliza formato para parse do Google phonenumbers
    candidate = cleaned
    if digits_only.startswith("55") and len(digits_only) in (12, 13) and not candidate.startswith("+"):
        candidate = f"+{digits_only}"

    try:
        parsed = phonenumbers.parse(candidate, "BR")
    except NumberParseException:
        return empty

    if not phonenumbers.is_valid_number(parsed):
        # Tentativa de recuperação: número celular BR legado sem o 9º dígito (55 + DDD + 8 dígitos começando com 6-9)
        if len(digits_only) == 10 and digits_only[2] in "6789":
            try:
                parsed = phonenumbers.parse(f"+55{digits_only[:2]}9{digits_only[2:]}", "BR")
            except NumberParseException:
                return empty
        elif len(digits_only) == 12 and digits_only.startswith("55") and digits_only[4] in "6789":
            try:
                parsed = phonenumbers.parse(f"+55{digits_only[2:4]}9{digits_only[4:]}", "BR")
            except NumberParseException:
                return empty
        if not phonenumbers.is_valid_number(parsed):
            return empty

    e164 = phonenumbers.format_number(parsed, PhoneNumberFormat.E164).lstrip("+")
    num_type = phonenumbers.number_type(parsed)

    if num_type in (PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE):
        return {
            "phone_e164": e164,
            "phone_type": "mobile_whatsapp_likely",
            "is_whatsapp_likely": True,
            "whatsapp_url": f"https://wa.me/{e164}",
        }
    if num_type == PhoneNumberType.FIXED_LINE:
        return {
            "phone_e164": e164,
            "phone_type": "landline",
            "is_whatsapp_likely": False,
            "whatsapp_url": None,
        }
    if num_type in (PhoneNumberType.TOLL_FREE, PhoneNumberType.SHARED_COST):
        return {
            "phone_e164": e164,
            "phone_type": "toll_free",
            "is_whatsapp_likely": False,
            "whatsapp_url": None,
        }

    return {
        "phone_e164": e164,
        "phone_type": "other",
        "is_whatsapp_likely": False,
        "whatsapp_url": None,
    }


def resolve_best_whatsapp(
    scraped_wa: Any,
    raw_phone: Any,
) -> dict[str, Any]:
    """Combina WhatsApp raspado do site + telefone do mapa para obter o melhor canal de contato."""
    phone_info = normalize_br_phone(raw_phone)

    if isinstance(scraped_wa, str) and scraped_wa.strip():
        wa_digits = extract_phone_from_whatsapp_url(scraped_wa)
        wa_info = normalize_br_phone(wa_digits or scraped_wa)
        if wa_info["phone_e164"]:
            return {
                "phone_e164": wa_info["phone_e164"],
                "phone_type": "whatsapp_confirmed",
                "is_whatsapp_likely": True,
                "whatsapp_url": f"https://wa.me/{wa_info['phone_e164']}",
            }
        # Link wa.me válido mesmo sem parse E.164 (ex.: número internacional)
        return {
            "phone_e164": phone_info["phone_e164"],
            "phone_type": "whatsapp_confirmed",
            "is_whatsapp_likely": True,
            "whatsapp_url": scraped_wa.strip(),
        }

    return phone_info
