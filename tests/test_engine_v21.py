"""Testes unitários da Engine v2.1 (coleta sem_site, relevância web, NFKD, merge CRM e pipeline_service)."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
import pandas as pd

from src.cache import PipelineCache
from src.cleaner import process_and_deduplicate
from src.config import PipelineConfig
from src.crm_store import CRMStore
from src.diagnostics import apply_commercial_diagnostics, classify_digital_presence
from src.extractor import (
    _build_overpass_ql,
    _normalize_overpass_element,
    _query_overpass_mirrors,
    humanize_osm_category,
    parse_query_location_and_tags,
    split_bbox,
)
from src.http_client import ThreadLocalSessionFactory
from src.message_engine import (
    _call_gemini,
    build_whatsapp_link,
    render_spintax_messages,
)
from src.models import SiteScrapeResult
from src.pipeline_service import execute_pipeline
from src.site_scraper import analyze_html_relevance, fetch_and_scrape_site, is_social_or_directory_url


def test_overpass_ql_local_mode_does_not_require_website():
    tags = [("amenity", "dentist")]
    bbox = ("-23.0", "-47.2", "-22.8", "-46.9")

    ql_local = _build_overpass_ql("Campinas", tags, limit=20, bbox=bbox, prospecting_mode="local")
    assert '["website"]' not in ql_local
    assert '["contact:website"]' not in ql_local
    assert 'nwr["amenity"="dentist"]["name"]' in ql_local

    ql_corp = _build_overpass_ql("Campinas", tags, limit=20, bbox=bbox, prospecting_mode="corporate")
    assert '["website"]' in ql_corp
    assert '["contact:website"]' in ql_corp


def test_extractor_accents_man_made_humanize_and_rich_osm_tags():
    _, _, tags_ind = parse_query_location_and_tags("Indústrias Metalúrgicas em Campinas, SP")
    assert ("man_made", "works") in tags_ind
    assert ("man_works", "yes") not in tags_ind

    _, _, tags_no_accent = parse_query_location_and_tags("Clinicas Odontologicas em Campinas, SP")
    assert ("amenity", "dentist") in tags_no_accent

    assert humanize_osm_category("car_repair") == "oficinas mecânicas"
    assert humanize_osm_category("dentist") == "clínicas odontológicas"
    assert humanize_osm_category("Clínica Personalizada") == "Clínica Personalizada"

    slices = split_bbox((-23.0, -47.2, -22.8, -46.9), parts=2)
    assert len(slices) == 2
    assert float(slices[0][0]) == -23.0
    assert float(slices[1][2]) == -22.8

    el = {
        "type": "way",
        "id": 998877,
        "center": {"lat": -22.905, "lon": -47.061},
        "tags": {
            "name": "Oficina Rápida",
            "shop": "car_repair",
            "contact:whatsapp": "+55 19 99888-7766",
            "contact:instagram": "@oficinarapida",
            "addr:street": "Av. Brasil",
            "addr:housenumber": "500",
            "addr:suburb": "Guanabara",
        },
    }
    rec = _normalize_overpass_element(el, default_city="Campinas", default_state="SP")
    assert rec is not None
    assert rec["category"] == "oficinas mecânicas"
    assert rec["osm_instagram"] == "https://instagram.com/oficinarapida"
    assert rec["osm_whatsapp"] == "+55 19 99888-7766"
    assert rec["full_address"] == "Av. Brasil, 500 - Guanabara"
    assert rec["lat"] == -22.905 and rec["lon"] == -47.061
    assert rec["place_id"] == "osm_way_998877"


def test_overpass_mirror_skips_remark_without_elements():
    mock_session = MagicMock()
    resp_timeout_remark = MagicMock()
    resp_timeout_remark.raise_for_status.return_value = None
    resp_timeout_remark.json.return_value = {"remark": "runtime error: Query timed out", "elements": []}

    resp_ok = MagicMock()
    resp_ok.raise_for_status.return_value = None
    resp_ok.json.return_value = {"elements": [{"type": "node", "id": 1, "tags": {"name": "Padaria Sol"}}]}

    mock_session.post.side_effect = [resp_timeout_remark, resp_ok]
    elements = _query_overpass_mirrors("[out:json];node;out;", session=mock_session, timeout=10)
    assert elements is not None and len(elements) == 1
    assert mock_session.post.call_count == 2


def test_site_scraper_redirect_to_social_and_irrelevant_content():
    assert is_social_or_directory_url("https://www.google.com.br/maps/place/Loja") is True
    assert is_social_or_directory_url("https://beacons.ai/marca") is True
    assert is_social_or_directory_url("https://clinicaexemplo.com.br") is False

    health_parked, _ = analyze_html_relevance(
        "<html><head><title>Em Construção</title></head><body><h1>Site em construção, volte em breve!</h1></body></html>"
    )
    assert health_parked == "irrelevant_content"

    health_real, details_real = analyze_html_relevance(
        "<html><head><title>Clínica Sorriso</title></head><body>"
        "<h1>Clínica Odontológica em Campinas</h1>"
        "<p>Oferecemos implantes, ortodontia, clareamento dental e atendimento humanizado há mais de 15 anos.</p>"
        "</body></html>"
    )
    assert health_real == "online_relevant"
    assert "Clínica Sorriso" in details_real

    # Domínio próprio redirecionando para Instagram
    mock_session = MagicMock()
    redirect_resp = MagicMock(status_code=200, url="https://www.instagram.com/clinicasorriso/")
    mock_session.get.return_value = redirect_resp
    res = fetch_and_scrape_site("clinicasorriso.com.br", session=mock_session, scrape_contacts=True)
    assert res.is_alive is False
    assert res.site_health == "redirected_social"
    assert res.redirected_social_url == "https://www.instagram.com/clinicasorriso/"


def test_cleaner_wa_in_raw_website_nfkd_dedup_and_redirect_reclassification():
    df = pd.DataFrame(
        [
            {
                "place_id": "osm_node_1",
                "company_name": "Clínica São José",
                "raw_website": "https://wa.me/5519999998888",
                "phone": None,
                "city": "São Paulo",
            },
            {
                # Mesmo nome/cidade sem acentos -> deve ser deduplicado via NFKD
                "place_id": "osm_node_2",
                "company_name": "Clinica Sao Jose",
                "raw_website": None,
                "phone": None,
                "city": "Sao Paulo",
            },
            {
                # Domínio que redireciona para Instagram -> deve virar apenas_agregador
                "place_id": "osm_node_3",
                "company_name": "Barbearia Estilo",
                "raw_website": "https://barbeariaestilo.com.br",
                "phone": "(11) 98888-7777",
                "city": "São Paulo",
            },
        ]
    )

    fake_site_map = {
        "barbeariaestilo.com.br": SiteScrapeResult(
            is_alive=False,
            has_ssl=True,
            site_health="redirected_social",
            site_details="Redireciona para Instagram",
            redirected_social_url="https://instagram.com/barbeariaestilo",
        )
    }

    with patch("src.cleaner._check_domains_parallel", return_value=fake_site_map):
        cleaned = process_and_deduplicate(df, check_live_sites=True, prospecting_mode="local")

    assert len(cleaned) == 2
    row_clinica = cleaned[cleaned["company_name"] == "Clínica São José"].iloc[0]
    assert row_clinica["phone_type"] == "whatsapp_confirmed"
    assert row_clinica["whatsapp"] == "https://wa.me/5519999998888"

    row_barber = cleaned[cleaned["company_name"] == "Barbearia Estilo"].iloc[0]
    assert row_barber["raw_website_type"] == "aggregator_only"
    assert row_barber["social_url"] == "https://instagram.com/barbeariaestilo"
    assert pd.isna(row_barber["domain"])

    diagnosed = apply_commercial_diagnostics(cleaned)
    st_barber = diagnosed[diagnosed["company_name"] == "Barbearia Estilo"].iloc[0]["digital_status"]
    assert st_barber == "apenas_agregador"


def test_cache_mode_isolation_and_site_meta_preserves_has_ssl(tmp_path: Path):
    cache = PipelineCache(tmp_path / "cache_v21.db")
    cache.set_extraction("Dentistas em Campinas, SP", 20, [{"company_name": "Com Site"}], source="overpass", mode="corporate")
    cache.set_extraction(
        "Dentistas em Campinas, SP", 20, [{"company_name": "Com Site"}, {"company_name": "Sem Site"}], source="overpass", mode="local"
    )

    corp = cache.get_extraction("Dentistas em Campinas, SP", 20, source="overpass", mode="corporate")
    loc = cache.get_extraction("Dentistas em Campinas, SP", 20, source="overpass", mode="local")
    assert corp is not None and len(corp) == 1
    assert loc is not None and len(loc) == 2

    cache.set_site_status(
        "seguro.com.br",
        is_alive=True,
        has_ssl=True,
        site_health="irrelevant_content",
        site_details="Site em construção",
    )
    meta = cache.get_site_meta("seguro.com.br")
    assert meta is not None
    assert meta["is_alive"] is True
    assert meta["has_ssl"] is True
    assert meta["site_health"] == "irrelevant_content"


def test_diagnostics_site_irrelevante_scoring():
    status, _ = classify_digital_presence(
        {
            "raw_website_type": "corporate_domain",
            "domain": "emconstrucao.com.br",
            "site_is_alive": True,
            "has_ssl": True,
            "site_health": "irrelevant_content",
        }
    )
    assert status == "site_irrelevante"

    df = pd.DataFrame(
        [
            {
                "company_name": "Estacionado",
                "raw_website_type": "corporate_domain",
                "domain": "estacionado.com.br",
                "site_is_alive": True,
                "has_ssl": True,
                "site_health": "irrelevant_content",
                "phone_type": "mobile_whatsapp_likely",
                "is_whatsapp_likely": True,
            },
            {
                "company_name": "Online Real",
                "raw_website_type": "corporate_domain",
                "domain": "onlinereal.com.br",
                "site_is_alive": True,
                "has_ssl": True,
                "site_health": "online_relevant",
                "phone_type": "mobile_whatsapp_likely",
                "is_whatsapp_likely": True,
            },
        ]
    )
    diag = apply_commercial_diagnostics(df)
    scores = dict(zip(diag["company_name"], diag["opportunity_score"]))
    assert scores["Estacionado"] > scores["Online Real"]


def test_local_mode_preserves_cnpj_without_email_and_saves_crm(tmp_path: Path):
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
                "place_id": "osm_node_42",
                "company_name": "Clínica Sem Email",
                "raw_website": "https://clinicasememail.com.br",
                "category": "clínicas odontológicas",
                "city": "Campinas",
                "state": "SP",
                "phone": "(19) 98888-1234",
                "full_address": "Rua das Flores, 10 - Cambuí",
                "maps_email": None,
            }
        ]
    )
    fake_site_map = {
        "clinicasememail.com.br": SiteScrapeResult(
            is_alive=True,
            has_ssl=False,
            site_health="online_relevant",
            site_details="Online (200)",
            cnpj="11.222.333/0001-81",
        )
    }
    fake_cnpj = {
        "razao_social": "CLINICA SEM EMAIL LTDA",
        "cnae": "Atividade odontológica",
        "partner_name": "João Carlos Silva",
        "partner_role": "Sócio-Administrador",
    }

    stages: list[str] = []
    with (
        patch("src.cleaner._check_domains_parallel", return_value=fake_site_map),
        patch("src.enricher.enrich_cnpj_brasilapi", return_value=fake_cnpj),
    ):
        res = execute_pipeline(
            queries=["Dentistas em Campinas, SP"],
            limit_per_query=5,
            output_filename="local_cnpj.xlsx",
            source="overpass",
            use_cache=False,
            config=cfg,
            mode="local",
            save_to_crm=True,
            campaign_name="odonto_campinas",
            progress_callback=lambda stage, _msg, _pct: stages.append(stage),
            extract_fn=lambda **_kwargs: mock_raw,
        )

    assert len(res.df) == 1
    row = res.df.iloc[0]
    assert row["razao_social"] == "CLINICA SEM EMAIL LTDA"
    assert row["first_name"] == "João"
    assert row["digital_status"] == "site_sem_ssl"
    assert res.crm_stats == {"inserted": 1, "duplicates_blocked": 0}
    assert "extract" in stages and "done" in stages

    crm = CRMStore(cfg.crm_db_path)
    saved = crm.get_leads()
    assert len(saved) == 1
    assert saved.iloc[0]["contact_name"] == "João Carlos Silva"
    assert saved.iloc[0]["razao_social"] == "CLINICA SEM EMAIL LTDA"
    assert saved.iloc[0]["place_id"] == "osm_node_42"


def test_message_engine_humanize_first_name_toll_free_and_gemini_header():
    assert build_whatsapp_link("08007771234", "Oi") is None
    assert build_whatsapp_link("5519999998888", "Oi") is not None

    msg = render_spintax_messages(
        {
            "company_name": "Auto Center Brasil",
            "category": "car_repair",
            "city": "Campinas",
            "digital_status": "site_irrelevante",
            "first_name": "Marcos",
        },
        seed=10,
    )
    assert "car_repair" not in msg.opening_message
    assert "Marcos" in msg.opening_message
    assert any(w in msg.opening_message.lower() for w in ("construção", "estacionada", "registrado", "temporária"))

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"text": '{"opening_message":"Oi!","followup_message":"Tudo bem?"}'}]}}
        ]
    }
    with patch("src.message_engine.requests.post", return_value=mock_resp) as mocked_post:
        parsed = _call_gemini("prompt teste", api_key="secret-test-key", model="gemini-2.5-flash")
        assert parsed == ("Oi!", "Tudo bem?")
        called_url = mocked_post.call_args.args[0]
        called_headers = mocked_post.call_args.kwargs["headers"]
        assert "secret-test-key" not in called_url
        assert called_headers["x-goog-api-key"] == "secret-test-key"


def test_crm_store_nfkd_merge_and_finite_followups(tmp_path: Path):
    crm = CRMStore(tmp_path / "crm_v21.db")
    df1 = pd.DataFrame(
        [
            {
                "company_name": "Clínica São José",
                "city": "Campinas",
                "state": "SP",
                "phone": "(19) 99999-1111",
                "phone_e164": "5519999991111",
                "phone_type": "mobile_whatsapp_likely",
                "whatsapp": "https://wa.me/5519999991111",
                "digital_status": "sem_site",
                "opportunity_score": 65,
            }
        ]
    )
    assert crm.upsert_leads_from_df(df1, campaign_name="c1") == {"inserted": 1, "duplicates_blocked": 0}
    lead_id = int(crm.get_leads().iloc[0]["id"])
    crm.update_lead_status(lead_id, "contatado", notes="Interessado")

    # Segunda importação com nome sem acento + novos campos (CNPJ, razão social, sócio) -> bloqueia duplicata e faz merge
    df2 = pd.DataFrame(
        [
            {
                "company_name": "Clinica Sao Jose",
                "city": "Campinas",
                "state": "SP",
                "cnpj": "11.222.333/0001-81",
                "razao_social": "CLINICA SAO JOSE LTDA",
                "first_name": "Ana",
                "last_name": "Paula",
                "opportunity_score": 80,
            }
        ]
    )
    assert crm.upsert_leads_from_df(df2, campaign_name="c2") == {"inserted": 0, "duplicates_blocked": 1}

    merged = crm.get_lead_by_id(lead_id)
    assert merged is not None
    assert merged["status"] == "contatado"  # status preservado
    assert merged["notes"] == "Interessado"  # notas preservadas
    assert merged["razao_social"] == "CLINICA SAO JOSE LTDA"  # enriquecido!
    assert merged["contact_name"] == "Ana Paula"  # enriquecido!
    assert merged["opportunity_score"] == 80  # atualizado para score maior!

    # Cadência finita: max_followups=2 encerra followup_due_at na 2ª retomada
    past = datetime.now() - timedelta(hours=72)
    crm.mark_contacted(lead_id, "Follow-up 1", is_followup=True, followup_hours=48, max_followups=2, now=past)
    assert len(crm.get_leads_due_for_followup()) == 1

    crm.mark_contacted(lead_id, "Follow-up 2 (final)", is_followup=True, followup_hours=48, max_followups=2, now=past)
    final_lead = crm.get_lead_by_id(lead_id)
    assert final_lead is not None
    assert final_lead["followup_count"] == 2
    assert final_lead["followup_due_at"] is None
    assert len(crm.get_leads_due_for_followup()) == 0
    assert len(crm.get_lead_events(lead_id)) == 2


def test_thread_local_session_factory_close_all():
    with ThreadLocalSessionFactory(retries=0) as factory:
        s = factory.get_session()
        assert s is not None
        assert len(factory._sessions) == 1
    assert len(factory._sessions) == 0
