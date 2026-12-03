"""Testes unitários automatizados do pipeline B2B (produção certificada via mocks isolados)."""

from pathlib import Path
from unittest.mock import MagicMock, patch
import pandas as pd
import requests

from main import compute_lead_score, run_pipeline
from src.cache import PipelineCache
from src.cleaner import clean_and_extract_domain, process_and_deduplicate
from src.config import PipelineConfig
from src.enricher import batch_enrich, enrich_cnpj_brasilapi, enrich_domain_apollo
from src.exporter import export_leads
from src.extractor import parse_query_location_and_tags, resolve_source
from src.site_scraper import extract_contacts_from_html, is_valid_cnpj
from src.verifier import is_valid_email_syntax, validate_emails, verify_email_millionverifier


def test_clean_and_extract_domain():
    assert clean_and_extract_domain("https://www.techcorpbrasil.com.br/contato?ref=1") == "techcorpbrasil.com.br"
    assert clean_and_extract_domain("http://sub.logisticaexpress.com.br") == "logisticaexpress.com.br"
    assert clean_and_extract_domain("inovaresaude.med.br/") == "inovaresaude.med.br"
    assert clean_and_extract_domain("https://www.instagram.com/empresa_x/") is None
    assert clean_and_extract_domain("https://linktr.ee/empresa_y") is None
    assert clean_and_extract_domain("https://wa.me/5511999999999") is None
    assert clean_and_extract_domain(None) is None
    assert clean_and_extract_domain("   ") is None


def test_ignored_social_domains_preserve_social_url():
    df = pd.DataFrame(
        [
            {"company_name": "Loja A", "raw_website": "https://instagram.com/lojaa"},
            {"company_name": "Loja B", "raw_website": "https://instagram.com/lojab"},
            {"company_name": "Empresa C", "raw_website": "https://empresac.com.br"},
        ]
    )
    cleaned = process_and_deduplicate(df, check_live_sites=False)
    assert len(cleaned) == 1
    assert cleaned.iloc[0]["domain"] == "empresac.com.br"


def test_cnpj_validation_and_html_extraction():
    assert is_valid_cnpj("11.222.333/0001-81") is True
    assert is_valid_cnpj("00.000.000/0000-00") is False
    assert is_valid_cnpj("12.345.678/0001-99") is False

    html = """
    <html>
      <body>
        <p>CNPJ inválido: 12.345.678/0001-99 | CNPJ válido: 11.222.333/0001-81</p>
        <p>Atendimento: contato@minhaempresa.com.br | Ignorar: user@sentry.io e logo@2x.png</p>
        <a href="mailto:diretoria@minhaempresa.com.br?subject=Oi">Email</a>
        <a href="https://wa.me/5511999998888">WhatsApp</a>
        <a href="https://www.linkedin.com/company/minhaempresa">LinkedIn</a>
        <a href="https://instagram.com/minhaempresa">Instagram</a>
        <a href="/contato">Fale Conosco</a>
      </body>
    </html>
    """
    result = extract_contacts_from_html(
        html, domain="minhaempresa.com.br", base_url="https://minhaempresa.com.br"
    )
    assert result["scraped_emails"] == [
        "contato@minhaempresa.com.br",
        "diretoria@minhaempresa.com.br",
    ]
    assert result["whatsapp"] == "https://wa.me/5511999998888"
    assert result["linkedin_url"] == "https://www.linkedin.com/company/minhaempresa"
    assert result["instagram_url"] == "https://instagram.com/minhaempresa"
    assert result["cnpj"] == "11.222.333/0001-81"
    assert result["contact_urls"] == ["https://minhaempresa.com.br/contato"]


def test_overpass_query_parsing_and_source_resolution():
    assert resolve_source("auto", None) == "overpass"
    assert resolve_source("auto", "key-123") == "outscraper"

    city, state, tags = parse_query_location_and_tags("Clínicas Odontológicas em Campinas, SP")
    assert city == "Campinas"
    assert state == "SP"
    assert ("amenity", "dentist") in tags


def test_cache_does_not_persist_transient_errors(tmp_path: Path):
    cache = PipelineCache(tmp_path / "err_cache.db")
    session = MagicMock(spec=requests.Session)

    # HTTP 500 no Apollo não deve ser cacheado
    mock_post_resp = MagicMock()
    mock_post_resp.status_code = 500
    session.post.return_value = mock_post_resp

    person = enrich_domain_apollo(
        domain="falhatemp.com.br",
        session=session,
        target_titles=("CEO",),
        target_seniorities=("c_suite",),
        api_key="fake-key",
        cache=cache,
    )
    assert person is None
    hit, _ = cache.get_apollo("falhatemp.com.br")
    assert hit is False

    # HTTP 429 na BrasilAPI não deve ser cacheado (e NaN float deve retornar None sem erro)
    assert enrich_cnpj_brasilapi(float("nan"), session=session, cache=cache) is None
    mock_cnpj_resp = MagicMock()
    mock_cnpj_resp.status_code = 429
    session.get.return_value = mock_cnpj_resp
    cnpj_res = enrich_cnpj_brasilapi("11.222.333/0001-81", session=session, cache=cache)
    assert cnpj_res is None
    cnpj_hit, _ = cache.get_cnpj("11222333000181")
    assert cnpj_hit is False

    # RequestException no MillionVerifier não deve ser cacheada
    session.get.side_effect = requests.RequestException("timeout")
    with patch("src.verifier.has_valid_mx", return_value=True):
        status = verify_email_millionverifier(
            email="ceo@falhatemp.com.br",
            session=session,
            api_key="fake-key",
            cache=cache,
        )
    assert status == "unknown"
    assert cache.get_email_status("ceo@falhatemp.com.br") is None


def test_mx_and_verifier_modes(tmp_path: Path):
    assert is_valid_email_syntax("contato@empresa.com.br") is True
    assert is_valid_email_syntax("invalido-sem-arroba") is False

    cache = PipelineCache(tmp_path / "mx_cache.db")
    cache.set_email_status("ok@empresa.com.br", "ok")
    cache.set_email_status("catch@empresa2.com.br", "catch_all")

    df = pd.DataFrame(
        [
            {"company_name": "Empresa 1", "email": "ok@empresa.com.br"},
            {"company_name": "Empresa 2", "email": "catch@empresa2.com.br"},
        ]
    )

    with patch("src.verifier.has_valid_mx", return_value=True):
        strict = validate_emails(df, session=None, api_key="fake", cache=cache, allow_catch_all=False)
        assert len(strict) == 1
        assert strict.iloc[0]["email"] == "ok@empresa.com.br"

        permissive = validate_emails(df, session=None, api_key="fake", cache=cache, allow_catch_all=True)
        assert len(permissive) == 2

        free_mx = validate_emails(df, session=None, api_key=None, cache=cache)
        assert len(free_mx) == 2
        assert all(free_mx["email_status"] == "mx_valid")


def test_lead_score_and_export_sorting(tmp_path: Path):
    df = pd.DataFrame(
        [
            {
                "company_name": "Básico Ltda",
                "city": "Campinas",
                "state": "SP",
                "domain": "basico.com.br",
                "email": "a@basico.com.br",
                "email_status": "catch_all",
                "email_source": "site_scrape",
                "title": "",
                "whatsapp": "",
                "phone": "",
                "cnpj": "",
                "reviews": 2,
                "rating": 3.5,
            },
            {
                "company_name": "Top Corp",
                "city": "São Paulo",
                "state": "SP",
                "domain": "topcorp.com.br",
                "email": "ceo@topcorp.com.br",
                "email_status": "ok",
                "email_source": "apollo",
                "title": "CEO",
                "whatsapp": "https://wa.me/5511999999999",
                "phone": "",
                "cnpj": "11.222.333/0001-81",
                "reviews": 50,
                "rating": 4.9,
            },
        ]
    )
    df["lead_score"] = compute_lead_score(df)
    assert df.loc[1, "lead_score"] == 100
    assert df.loc[0, "lead_score"] < df.loc[1, "lead_score"]

    out_csv = tmp_path / "sorted.csv"
    out_xlsx = tmp_path / "sorted.xlsx"
    export_leads(df, out_csv, ("lead_score", "company_name", "city", "state", "email"))
    export_leads(df, out_xlsx, ("lead_score", "company_name", "city", "state", "email"))

    loaded = pd.read_csv(out_csv)
    assert loaded.iloc[0]["company_name"] == "Top Corp"
    assert out_xlsx.exists()


def test_end_to_end_pipeline_with_mocked_extract_and_mx(tmp_path: Path):
    cfg = PipelineConfig(
        outscraper_api_key=None,
        apollo_api_key=None,
        millionverifier_api_key=None,
        cache_db_path=tmp_path / "prod_cache.db",
        output_dir=tmp_path / "out",
    )

    extracted_df = pd.DataFrame(
        [
            {
                "company_name": "Alfa Tecnologia",
                "raw_website": "https://alfatec.com.br",
                "category": "it",
                "city": "Campinas",
                "state": "SP",
                "phone": "+55 19 3333-1111",
                "full_address": "Av. Brasil, 100",
                "rating": None,
                "reviews": None,
                "place_id": "osm_node_1",
                "maps_email": "contato@alfatec.com.br",
            },
            {
                "company_name": "Sem Site Ltda",
                "raw_website": None,
                "category": "shop",
                "city": "Campinas",
                "state": "SP",
                "phone": None,
                "full_address": None,
                "rating": None,
                "reviews": None,
                "place_id": "osm_node_2",
                "maps_email": None,
            },
        ]
    )

    with (
        patch("main.extract_leads", return_value=extracted_df),
        patch("src.verifier.has_valid_mx", return_value=True),
    ):
        result = run_pipeline(
            queries=["Tecnologia em Campinas, SP"],
            limit_per_query=10,
            output_filename="leads_certificados.xlsx",
            skip_live_site_check=True,
            enable_cnpj_enrichment=False,
            config=cfg,
        )

    assert len(result) == 1
    assert result.iloc[0]["email"] == "contato@alfatec.com.br"
    assert result.iloc[0]["email_source"] == "maps"
    assert result.iloc[0]["email_status"] == "mx_valid"
    assert (tmp_path / "out" / "leads_certificados.xlsx").exists()
