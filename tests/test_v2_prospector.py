"""Testes unitários automatizados para os recursos v2 (Prospector Local, Copiloto, Modo Seguro e Mini-CRM)."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
import pandas as pd
import requests

from main import run_pipeline
from src.cleaner import process_and_deduplicate
from src.config import PipelineConfig
from src.crm_store import CRMStore
from src.diagnostics import apply_commercial_diagnostics, classify_digital_presence
from src.message_engine import build_whatsapp_link, generate_outreach_messages, render_spintax_messages
from src.phone_utils import extract_phone_from_whatsapp_url, normalize_br_phone, resolve_best_whatsapp
from src.safe_mode import SafeModeConfig, evaluate_safe_mode
from src.site_scraper import extract_contacts_from_html, fetch_and_scrape_site


def test_phone_utils_mobile_landline_and_wa():
    mobile = normalize_br_phone("(11) 98765-4321")
    assert mobile["phone_e164"] == "5511987654321"
    assert mobile["phone_type"] == "mobile_whatsapp_likely"
    assert mobile["is_whatsapp_likely"] is True
    assert mobile["whatsapp_url"] == "https://wa.me/5511987654321"

    landline = normalize_br_phone("(19) 3234-5678")
    assert landline["phone_e164"] == "551932345678"
    assert landline["phone_type"] == "landline"
    assert landline["is_whatsapp_likely"] is False
    assert landline["whatsapp_url"] is None

    toll_free = normalize_br_phone("0800 777 1234")
    assert toll_free["phone_type"] == "toll_free"
    assert toll_free["is_whatsapp_likely"] is False

    invalid = normalize_br_phone("123")
    assert invalid["phone_type"] == "invalid"

    assert extract_phone_from_whatsapp_url("https://api.whatsapp.com/send?phone=5511999998888&text=Oi") == "5511999998888"

    resolved = resolve_best_whatsapp("https://wa.me/5511999998888", "(11) 3333-4444")
    assert resolved["phone_type"] == "whatsapp_confirmed"
    assert resolved["phone_e164"] == "5511999998888"


def test_site_scraper_facebook_and_ssl():
    html = """
    <html><body>
      <a href="https://facebook.com/clinicasorriso">Facebook</a>
      <a href="whatsapp://send?phone=5519998887777">Zap</a>
    </body></html>
    """
    extracted = extract_contacts_from_html(html, domain="clinicasorriso.com.br")
    assert extracted["facebook_url"] == "https://facebook.com/clinicasorriso"
    assert extracted["whatsapp"] == "whatsapp://send?phone=5519998887777"

    # Simula site que falha HTTPS e responde apenas em HTTP (sem SSL)
    mock_session = MagicMock()
    head_http = MagicMock(status_code=200, url="http://semssl.com.br")
    get_http = MagicMock(status_code=200, url="http://semssl.com.br", headers={"Content-Type": "text/html"}, encoding="utf-8")
    get_http.iter_content.return_value = [b"<html><body>Oi</body></html>"]

    mock_session.head.side_effect = [requests.ConnectionError("SSL fail"), head_http]
    mock_session.get.return_value = get_http

    res = fetch_and_scrape_site("semssl.com.br", session=mock_session, scrape_contacts=True)
    assert res.is_alive is True
    assert res.has_ssl is False


def test_cleaner_local_mode_preserves_and_deduplicates_multikey():
    df = pd.DataFrame(
        [
            {"company_name": "Clínica A", "raw_website": None, "phone": "(11) 98888-1111", "city": "São Paulo"},
            {"company_name": "Clínica A Filial", "raw_website": None, "phone": "+55 11 98888-1111", "city": "São Paulo"},
            {"company_name": "Loja Insta", "raw_website": "https://instagram.com/lojainsta", "phone": "(19) 97777-2222", "city": "Campinas"},
            {"company_name": "Oficina Ok", "raw_website": "https://oficinaok.com.br", "phone": "(11) 3222-3333", "city": "São Paulo"},
        ]
    )
    cleaned = process_and_deduplicate(df, check_live_sites=False, prospecting_mode="local")
    # Clínica A Filial é deduplicada pelo mesmo phone_e164
    assert len(cleaned) == 3
    assert set(cleaned["company_name"]) == {"Clínica A", "Loja Insta", "Oficina Ok"}
    assert set(cleaned["raw_website_type"]) == {"none", "aggregator_only", "corporate_domain"}


def test_commercial_diagnostics_and_opportunity_score():
    df = pd.DataFrame(
        [
            {
                "company_name": "Sem Site Zap",
                "raw_website_type": "none",
                "domain": None,
                "site_is_alive": False,
                "has_ssl": False,
                "phone_type": "mobile_whatsapp_likely",
                "is_whatsapp_likely": True,
                "reviews": 25,
                "rating": 4.8,
            },
            {
                "company_name": "Site Ok Fixo",
                "raw_website_type": "corporate_domain",
                "domain": "siteok.com.br",
                "site_is_alive": True,
                "has_ssl": True,
                "phone_type": "landline",
                "is_whatsapp_likely": False,
                "reviews": 0,
                "rating": None,
            },
            {
                "company_name": "Site Sem SSL",
                "raw_website_type": "corporate_domain",
                "domain": "semssl.com.br",
                "site_is_alive": True,
                "has_ssl": False,
                "phone_type": "whatsapp_confirmed",
                "is_whatsapp_likely": True,
                "reviews": 10,
                "rating": 4.5,
            },
        ]
    )
    diag = apply_commercial_diagnostics(df)
    statuses = dict(zip(diag["company_name"], diag["digital_status"]))
    scores = dict(zip(diag["company_name"], diag["opportunity_score"]))

    assert statuses["Sem Site Zap"] == "sem_site"
    assert statuses["Site Ok Fixo"] == "site_ok"
    assert statuses["Site Sem SSL"] == "site_sem_ssl"
    assert scores["Sem Site Zap"] > scores["Site Ok Fixo"]
    assert scores["Site Sem SSL"] > scores["Site Ok Fixo"]

    st_off, _ = classify_digital_presence(
        {"raw_website_type": "corporate_domain", "domain": "morto.com.br", "site_is_alive": False, "has_ssl": False}
    )
    assert st_off == "site_fora_do_ar"


def test_message_engine_spintax_and_fallback():
    lead = {
        "company_name": "Clínica Sorriso",
        "category": "Clínica Odontológica",
        "city": "Campinas",
        "digital_status": "sem_site",
        "commercial_diagnosis": "Sem website cadastrado.",
    }
    msg = render_spintax_messages(lead, seed=42)
    assert "Clínica Sorriso" in msg.opening_message
    assert msg.provider_used == "spintax"
    assert len(msg.followup_message) > 15

    wa_url = build_whatsapp_link("5519999998888", msg.opening_message)
    assert wa_url is not None and wa_url.startswith("https://wa.me/5519999998888?text=")

    # Fallback automático quando Ollama e APIs falham
    with patch("src.message_engine.requests.post", side_effect=requests.ConnectionError("offline")):
        fallback = generate_outreach_messages(
            lead=lead,
            provider="auto",
            gemini_api_key="fake",
            groq_api_key="fake",
            ollama_url="http://localhost:11434",
            seed=7,
        )
        assert fallback.provider_used == "spintax"
        assert "Clínica Sorriso" in fallback.opening_message


def test_safe_mode_warmup_business_hours_and_cooldown():
    cfg = SafeModeConfig(warmup_level="iniciante_10", business_hours_start=8, business_hours_end=18, min_delay_seconds=60)

    # Terça-feira 10h, 0 envios -> liberado
    tuesday_10h = datetime(2026, 12, 8, 10, 0, 0)
    ok = evaluate_safe_mode(sent_today=0, last_sent_at=None, cfg=cfg, now=tuesday_10h, seed=1)
    assert ok.can_send is True
    assert ok.remaining_today == 10

    # Terça-feira 22h -> bloqueado fora do horário comercial
    tuesday_22h = datetime(2026, 12, 8, 22, 0, 0)
    night = evaluate_safe_mode(sent_today=2, last_sent_at=None, cfg=cfg, now=tuesday_22h, seed=1)
    assert night.can_send is False
    assert night.in_business_hours is False

    # Domingo 11h -> bloqueado
    sunday_11h = datetime(2026, 12, 6, 11, 0, 0)
    sun = evaluate_safe_mode(sent_today=0, last_sent_at=None, cfg=cfg, now=sunday_11h, seed=1)
    assert sun.can_send is False

    # Limite diário atingido (10/10) -> bloqueado
    capped = evaluate_safe_mode(sent_today=10, last_sent_at=None, cfg=cfg, now=tuesday_10h, seed=1)
    assert capped.can_send is False
    assert capped.remaining_today == 0

    # Cooldown ativo (último envio há 20s, mínimo 60s) -> bloqueado com 40s restantes
    cool = evaluate_safe_mode(
        sent_today=1,
        last_sent_at=tuesday_10h - timedelta(seconds=20),
        cfg=cfg,
        now=tuesday_10h,
        seed=1,
    )
    assert cool.can_send is False
    assert cool.cooldown_remaining_sec == 40


def test_crm_store_dedup_kanban_followup_and_metrics(tmp_path: Path):
    crm = CRMStore(tmp_path / "crm.db")
    df_camp1 = pd.DataFrame(
        [
            {
                "company_name": "Padaria Central",
                "category": "Padaria",
                "city": "Campinas",
                "state": "SP",
                "phone": "(19) 99999-0001",
                "phone_e164": "5519999990001",
                "phone_type": "mobile_whatsapp_likely",
                "whatsapp": "https://wa.me/5519999990001",
                "digital_status": "sem_site",
                "commercial_diagnosis": "Sem site.",
                "opportunity_score": 85,
            }
        ]
    )
    res1 = crm.upsert_leads_from_df(df_camp1, campaign_name="camp1")
    assert res1 == {"inserted": 1, "duplicates_blocked": 0}

    # Segunda campanha com mesmo telefone deve ser bloqueada
    res2 = crm.upsert_leads_from_df(df_camp1, campaign_name="camp2")
    assert res2 == {"inserted": 0, "duplicates_blocked": 1}

    leads = crm.get_next_copilot_leads()
    assert len(leads) == 1
    lead_id = int(leads.iloc[0]["id"])

    # Marca como contatado há 50 horas -> deve aparecer na aba "Retomar Hoje" (prazo 48h)
    past = datetime.now() - timedelta(hours=50)
    crm.mark_contacted(lead_id, message_text="Oi!", provider_used="spintax", followup_hours=48, now=past)

    due = crm.get_leads_due_for_followup()
    assert len(due) == 1
    assert int(due.iloc[0]["id"]) == lead_id

    # Move para em_conversa e checa métricas por nicho
    crm.update_lead_status(lead_id, "em_conversa", notes="Respondeu interessado")
    metrics = crm.get_niche_metrics()
    assert len(metrics) == 1
    assert int(metrics.iloc[0]["extracted"]) == 1
    assert int(metrics.iloc[0]["contacted"]) == 1
    assert int(metrics.iloc[0]["replied"]) == 1
    assert float(metrics.iloc[0]["reply_rate_pct"]) == 100.0


def test_run_pipeline_local_mode_end_to_end(tmp_path: Path):
    cfg = PipelineConfig(
        outscraper_api_key=None,
        apollo_api_key=None,
        millionverifier_api_key=None,
        cache_db_path=tmp_path / "cache.db",
        crm_db_path=tmp_path / "crm.db",
        output_dir=tmp_path / "out",
    )
    mock_raw = pd.DataFrame(
        [
            {
                "company_name": "Clínica Sem Site",
                "raw_website": None,
                "category": "Clínica",
                "city": "Campinas",
                "state": "SP",
                "phone": "(19) 98888-7777",
                "rating": 4.9,
                "reviews": 40,
            }
        ]
    )
    with patch("main.extract_leads", return_value=mock_raw):
        result = run_pipeline(
            queries=["Clínicas em Campinas, SP"],
            limit_per_query=5,
            output_filename="local_test.xlsx",
            source="overpass",
            skip_live_site_check=True,
            use_cache=False,
            config=cfg,
            mode="local",
        )
    assert len(result) == 1
    assert result.iloc[0]["digital_status"] == "sem_site"
    assert int(result.iloc[0]["opportunity_score"]) >= 65
    assert (tmp_path / "out" / "local_test.xlsx").exists()
