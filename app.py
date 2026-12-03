"""Dashboard visual interativo (Streamlit) para o Lead Scraper B2B."""

from io import BytesIO
from pathlib import Path
import pandas as pd
import plotly.express as px
import streamlit as st

from main import configure_logging, run_pipeline
from src.config import APP_VERSION, BASE_DIR, PipelineConfig

configure_logging("INFO")

st.set_page_config(
    page_title=f"Lead Scraper B2B v{APP_VERSION}",
    page_icon="🎯",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
        .main-header {
            padding: 1.2rem 1.5rem;
            border-radius: 12px;
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 60%, #0ea5e9 100%);
            color: #ffffff;
            margin-bottom: 1.5rem;
        }
        .main-header h1 {
            margin: 0;
            font-size: 1.9rem;
            font-weight: 700;
        }
        .main-header p {
            margin: 0.35rem 0 0 0;
            opacity: 0.9;
            font-size: 0.98rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown(
    f"""
    <div class="main-header">
        <h1>🎯 Lead Scraper B2B — Dashboard Interativo</h1>
        <p>Versão {APP_VERSION} • Extração (Outscraper / Overpass OSM) • Scraping HTML • BrasilAPI CNPJ/QSA • Validação DNS MX & MillionVerifier</p>
    </div>
    """,
    unsafe_allow_html=True,
)


def _load_default_queries() -> str:
    example_file = BASE_DIR / "queries.example.txt"
    if example_file.exists():
        return example_file.read_text(encoding="utf-8").strip()
    return "Empresas de Tecnologia em São Paulo, SP\nClínicas Odontológicas em Campinas, SP"


def _list_exported_files(output_dir: Path) -> list[Path]:
    if not output_dir.exists():
        return []
    files = list(output_dir.glob("*.xlsx")) + list(output_dir.glob("*.csv"))
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def _read_exported_file(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path)
    return pd.read_excel(path)


def _to_excel_bytes(df: pd.DataFrame) -> bytes:
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Leads_B2B")
    return buffer.getvalue()


def _has_value(series: pd.Series) -> pd.Series:
    return series.notna() & (series.astype(str).str.strip() != "") & (series.astype(str).str.lower() != "nan")


config = PipelineConfig()

if "leads_df" not in st.session_state:
    existing_files = _list_exported_files(config.output_dir)
    if existing_files:
        try:
            st.session_state["leads_df"] = _read_exported_file(existing_files[0])
            st.session_state["active_file_label"] = existing_files[0].name
        except Exception:
            st.session_state["leads_df"] = pd.DataFrame()
            st.session_state["active_file_label"] = ""
    else:
        st.session_state["leads_df"] = pd.DataFrame()
        st.session_state["active_file_label"] = ""

# --- SIDEBAR ---
with st.sidebar:
    st.header("⚙️ Configuração do Scraper")

    queries_text = st.text_area(
        "Buscas (uma por linha)",
        value=_load_default_queries(),
        height=120,
        help="Formato recomendado: '<Nicho> em <Cidade>, <UF>'",
    )

    source = st.selectbox(
        "Fonte de Extração",
        options=["auto", "overpass", "outscraper"],
        index=0,
        help="'auto' usa Outscraper se OUTSCRAPER_API_KEY estiver no .env; caso contrário usa Overpass (OpenStreetMap).",
    )

    limit_per_query = st.slider("Limite por busca", min_value=5, max_value=200, value=20, step=5)
    output_filename = st.text_input("Arquivo de saída", value="leads_b2b_qualificados.xlsx")

    with st.expander("Opções Avançadas", expanded=False):
        check_live_sites = st.checkbox("Verificar sites ativos (HTTP)", value=True)
        scrape_site_contacts = st.checkbox("Raspar contatos no HTML (e-mail, WhatsApp, CNPJ)", value=True)
        enable_cnpj_enrichment = st.checkbox("Enriquecer CNPJ / QSA via BrasilAPI", value=True)
        allow_catch_all = st.checkbox("Aceitar e-mails catch_all", value=False)
        use_cache = st.checkbox("Usar cache SQLite local", value=True)
        cache_ttl_days = st.number_input("TTL do cache (dias)", min_value=0, max_value=365, value=30)

    run_clicked = st.button("🚀 Executar Pipeline", type="primary", use_container_width=True)

    st.divider()
    st.subheader("📂 Planilhas Salvas")
    exported_files = _list_exported_files(config.output_dir)
    if exported_files:
        selected_file = st.selectbox(
            "Carregar arquivo existente",
            options=exported_files,
            format_func=lambda p: p.name,
        )
        if st.button("📥 Carregar Planilha", use_container_width=True):
            st.session_state["leads_df"] = _read_exported_file(selected_file)
            st.session_state["active_file_label"] = selected_file.name
            st.success(f"Carregado: {selected_file.name}")
    else:
        st.caption("Nenhuma planilha exportada ainda em `output/`.")

# --- EXECUÇÃO DO PIPELINE ---
if run_clicked:
    parsed_queries = [line.strip() for line in queries_text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not parsed_queries:
        st.error("Informe pelo menos uma busca na barra lateral.")
    else:
        with st.status("Executando pipeline B2B em produção...", expanded=True) as status_box:
            st.write(f"🔎 Consultas: **{len(parsed_queries)}** | Fonte: **{source}** | Limite: **{limit_per_query}**")
            try:
                result_df = run_pipeline(
                    queries=parsed_queries,
                    limit_per_query=int(limit_per_query),
                    output_filename=output_filename.strip() or "leads_b2b_qualificados.xlsx",
                    source=source,
                    skip_live_site_check=not check_live_sites,
                    use_cache=use_cache,
                    allow_catch_all=allow_catch_all,
                    cache_ttl_days=int(cache_ttl_days),
                    scrape_site_contacts=scrape_site_contacts,
                    enable_cnpj_enrichment=enable_cnpj_enrichment,
                )
                st.session_state["leads_df"] = result_df
                st.session_state["active_file_label"] = output_filename.strip() or "leads_b2b_qualificados.xlsx"
                status_box.update(
                    label=f"Pipeline concluído! {len(result_df)} lead(s) qualificado(s).",
                    state="complete",
                    expanded=False,
                )
            except Exception as exc:
                status_box.update(label="Erro na execução do pipeline", state="error", expanded=True)
                st.error(f"Falha ao executar pipeline: {exc}")

# --- VISUALIZAÇÃO DOS RESULTADOS ---
df: pd.DataFrame = st.session_state.get("leads_df", pd.DataFrame())

if df.empty:
    st.info("👈 Configure suas buscas na barra lateral e clique em **Executar Pipeline** para gerar leads qualificados.")
    st.stop()

if st.session_state.get("active_file_label"):
    st.caption(f"Base ativa: `{st.session_state['active_file_label']}`")

# --- KPIs ---
total_leads = len(df)
avg_score = float(df["lead_score"].mean()) if "lead_score" in df.columns else 0.0
whatsapp_count = int(_has_value(df["whatsapp"]).sum()) if "whatsapp" in df.columns else 0
cnpj_count = int(_has_value(df["cnpj"]).sum()) if "cnpj" in df.columns else 0
linkedin_count = int(_has_value(df["linkedin_url"]).sum()) if "linkedin_url" in df.columns else 0

k1, k2, k3, k4, k5 = st.columns(5)
k1.metric("Total de Leads", total_leads)
k2.metric("Score Médio", f"{avg_score:.1f} / 100")
k3.metric("Com WhatsApp", whatsapp_count)
k4.metric("Com CNPJ / QSA", cnpj_count)
k5.metric("Com LinkedIn", linkedin_count)

# --- GRÁFICOS INTERATIVOS ---
c1, c2, c3 = st.columns(3)

with c1:
    if "city" in df.columns:
        city_counts = (
            df["city"].fillna("Não informado").astype(str).value_counts().head(10).reset_index()
        )
        city_counts.columns = ["Cidade", "Leads"]
        fig_city = px.bar(
            city_counts,
            x="Leads",
            y="Cidade",
            orientation="h",
            title="Top Cidades por Leads",
            color="Leads",
            color_continuous_scale="Blues",
        )
        fig_city.update_layout(height=320, margin=dict(l=10, r=10, t=40, b=10), coloraxis_showscale=False)
        st.plotly_chart(fig_city, use_container_width=True)

with c2:
    if "lead_score" in df.columns:
        fig_score = px.histogram(
            df,
            x="lead_score",
            nbins=10,
            title="Distribuição de Lead Score",
            color_discrete_sequence=["#0ea5e9"],
        )
        fig_score.update_layout(
            height=320,
            margin=dict(l=10, r=10, t=40, b=10),
            xaxis_title="Lead Score",
            yaxis_title="Quantidade",
        )
        st.plotly_chart(fig_score, use_container_width=True)

with c3:
    if "email_source" in df.columns:
        src_counts = df["email_source"].fillna("desconhecido").astype(str).value_counts().reset_index()
        src_counts.columns = ["Origem", "Leads"]
        fig_src = px.pie(
            src_counts,
            names="Origem",
            values="Leads",
            hole=0.45,
            title="Origem dos E-mails",
            color_discrete_sequence=px.colors.qualitative.Set2,
        )
        fig_src.update_layout(height=320, margin=dict(l=10, r=10, t=40, b=10))
        st.plotly_chart(fig_src, use_container_width=True)

# --- FILTROS DA TABELA ---
st.subheader("📋 Base de Leads Qualificados")
f1, f2, f3, f4 = st.columns([2, 1.5, 1, 1])

search_term = f1.text_input("Buscar por empresa, e-mail, sócio ou CNAE", placeholder="Ex.: tecnologia, ltda, @...")
states_available = sorted(df["state"].dropna().astype(str).unique().tolist()) if "state" in df.columns else []
selected_states = f2.multiselect("Filtrar por UF", options=states_available)
min_score = f3.slider("Score mínimo", min_value=0, max_value=100, value=0, step=5)
only_whatsapp = f4.checkbox("Somente com WhatsApp", value=False)
only_cnpj = f4.checkbox("Somente com CNPJ", value=False)

filtered = df.copy()
if "lead_score" in filtered.columns:
    filtered = filtered[filtered["lead_score"] >= min_score]
if selected_states and "state" in filtered.columns:
    filtered = filtered[filtered["state"].astype(str).isin(selected_states)]
if only_whatsapp and "whatsapp" in filtered.columns:
    filtered = filtered[_has_value(filtered["whatsapp"])]
if only_cnpj and "cnpj" in filtered.columns:
    filtered = filtered[_has_value(filtered["cnpj"])]
if search_term.strip():
    term = search_term.strip().lower()
    mask = filtered.astype(str).apply(lambda col: col.str.lower().str.contains(term, na=False)).any(axis=1)
    filtered = filtered[mask]

st.caption(f"Exibindo **{len(filtered)}** de **{len(df)}** leads.")

column_config = {
    "lead_score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%d"),
    "whatsapp": st.column_config.LinkColumn("WhatsApp"),
    "linkedin_url": st.column_config.LinkColumn("LinkedIn"),
    "social_url": st.column_config.LinkColumn("Rede Social"),
}

st.dataframe(
    filtered,
    use_container_width=True,
    hide_index=True,
    column_config=column_config,
)

# --- DOWNLOADS ---
d1, d2, _ = st.columns([1, 1, 3])
d1.download_button(
    label="⬇️ Baixar Excel (.xlsx)",
    data=_to_excel_bytes(filtered),
    file_name="leads_filtrados.xlsx",
    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    use_container_width=True,
)
d2.download_button(
    label="⬇️ Baixar CSV (.csv)",
    data=filtered.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig"),
    file_name="leads_filtrados.csv",
    mime="text/csv",
    use_container_width=True,
)
