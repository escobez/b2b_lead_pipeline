"""Etapa de Diagnóstico Comercial: classificação de presença digital e Score de Oportunidade."""

from __future__ import annotations

from typing import Any
import pandas as pd

DIGITAL_STATUS_LABELS: dict[str, str] = {
    "sem_site": "Sem website cadastrado — alta oportunidade para criar presença digital profissional.",
    "apenas_agregador": "Usa apenas rede social ou agregador (Instagram/Linktree) como site principal.",
    "site_fora_do_ar": "Domínio cadastrado está fora do ar ou inacessível no momento.",
    "site_irrelevante": "Domínio ativo, mas exibe página em construção, estacionada ou sem conteúdo real.",
    "site_sem_ssl": "Website ativo sem certificado HTTPS/SSL (exibe alerta de site não seguro).",
    "site_ok": "Website ativo com HTTPS/SSL.",
}


def _has_text(val: Any) -> bool:
    return pd.notna(val) and bool(str(val).strip()) and str(val).strip().lower() != "nan"


def classify_digital_presence(row: dict[str, Any] | pd.Series) -> tuple[str, str]:
    """Classifica o status digital da empresa e gera o gancho comercial correspondente."""
    raw_type = str(row.get("raw_website_type") or "").strip().lower()
    site_health = str(row.get("site_health") or "").strip().lower()
    domain = row.get("domain")
    has_domain = _has_text(domain)
    site_is_alive = bool(row.get("site_is_alive")) if pd.notna(row.get("site_is_alive")) else False
    has_ssl = bool(row.get("has_ssl")) if pd.notna(row.get("has_ssl")) else False

    if (
        site_health == "redirected_social"
        or raw_type == "aggregator_only"
        or (not has_domain and _has_text(row.get("social_url")))
    ):
        status = "apenas_agregador"
    elif not has_domain:
        status = "sem_site"
    elif not site_is_alive:
        status = "site_fora_do_ar"
    elif site_health == "irrelevant_content":
        status = "site_irrelevante"
    elif not has_ssl:
        status = "site_sem_ssl"
    else:
        status = "site_ok"

    return status, DIGITAL_STATUS_LABELS[status]


def compute_opportunity_score(df: pd.DataFrame) -> pd.Series:
    """Pontua leads locais (0–100) combinando alcançabilidade (WhatsApp/contato) + dor digital."""
    if df.empty:
        return pd.Series(dtype="int64")

    def _score_row(row: pd.Series) -> int:
        score = 0

        # 1. Alcançabilidade (até 45 pts)
        phone_type = str(row.get("phone_type") or "").strip().lower()
        if phone_type == "whatsapp_confirmed":
            score += 35
        elif phone_type == "mobile_whatsapp_likely" or bool(row.get("is_whatsapp_likely")):
            score += 30
        elif phone_type == "landline" or _has_text(row.get("phone")):
            score += 10

        email_status = str(row.get("email_status") or "").strip().lower()
        if email_status in ("ok", "mx_valid", "catch_all") or _has_text(row.get("email")):
            score += 10

        # 2. Dor digital detectada (até 35 pts)
        digital_status = str(row.get("digital_status") or "").strip().lower()
        if digital_status in ("sem_site", "site_fora_do_ar"):
            score += 35
        elif digital_status == "site_irrelevante":
            score += 32
        elif digital_status == "apenas_agregador":
            score += 30
        elif digital_status == "site_sem_ssl":
            score += 25
        elif digital_status == "site_ok":
            score += 10

        # 3. Sinais de negócio ativo (até 20 pts)
        reviews = row.get("reviews")
        rating = row.get("rating")
        try:
            has_good_reputation = (pd.notna(reviews) and float(reviews) >= 5) or (
                pd.notna(rating) and float(rating) >= 4.0
            )
        except (TypeError, ValueError):
            has_good_reputation = False

        if has_good_reputation:
            score += 10

        if _has_text(row.get("cnpj")) or _has_text(row.get("razao_social")):
            score += 5

        if _has_text(row.get("social_url")) or _has_text(row.get("facebook_url")):
            score += 5

        return min(score, 100)

    return df.apply(_score_row, axis=1).astype("int64")


def apply_commercial_diagnostics(df: pd.DataFrame) -> pd.DataFrame:
    """Adiciona `digital_status`, `commercial_diagnosis` e `opportunity_score` ao DataFrame."""
    if df.empty:
        return df.copy()

    diagnosed = df.copy()
    results = diagnosed.apply(classify_digital_presence, axis=1)
    diagnosed["digital_status"] = [r[0] for r in results]
    diagnosed["commercial_diagnosis"] = [r[1] for r in results]
    diagnosed["opportunity_score"] = compute_opportunity_score(diagnosed)
    return diagnosed
