"""Dashboard visual interativo (Streamlit) para o Lead Scraper B2B v2 — Prospector Local + Copiloto + Mini-CRM."""

from __future__ import annotations

from html import escape as html_escape
from io import BytesIO
from pathlib import Path
import pandas as pd
import plotly.express as px
import streamlit as st

from main import configure_logging, run_pipeline
from src.config import APP_VERSION, BASE_DIR, PipelineConfig
from src.crm_store import CRM_STATUS_LABELS, CRM_STATUSES, CRMStore
from src.message_engine import (
    DEFAULT_OFFER_PITCH,
    build_whatsapp_link,
    generate_outreach_messages,
)
from src.safe_mode import WARMUP_PRESETS, SafeModeConfig, evaluate_safe_mode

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
            padding: 1.15rem 1.5rem;
            border-radius: 12px;
            background: linear-gradient(135deg, #0f172a 0%, #1e293b 55%, #0ea5e9 100%);
            color: #ffffff;
            margin-bottom: 1.25rem;
        }
        .main-header h1 {
            margin: 0;
            font-size: 1.85rem;
            font-weight: 700;
        }
        .main-header p {
            margin: 0.35rem 0 0 0;
            opacity: 0.92;
            font-size: 0.96rem;
        }
        .diag-box {
            padding: 0.9rem 1.1rem;
            border-radius: 10px;
            background-color: #0f172a;
            border: 1px solid #334155;
            color: #f8fafc;
            margin-bottom: 0.75rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown(
    f"""
    <div class="main-header">
        <h1>🎯 Prospector B2B Local &amp; Copiloto WhatsApp</h1>
        <p>Versão {APP_VERSION} • Diagnóstico Comercial • IA / Ollama / Spintax • Modo Seguro Anti-Ban • Mini-CRM SQLite</p>
    </div>
    """,
    unsafe_allow_html=True,
)


def _load_default_queries() -> str:
    example_file = BASE_DIR / "queries.example.txt"
    if example_file.exists():
        return example_file.read_text(encoding="utf-8").strip()
    return "Clínicas Odontológicas em Campinas, SP\nOficinas Mecânicas em São Paulo, SP"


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


def _resolve_copilot_wa_link(lead_row: dict, message: str, allow_landline: bool = False) -> tuple[str | None, str]:
    """Retorna (url_wa, motivo) bloqueando 0800/inválidos e diferenciando fixos de celulares/WhatsApp."""
    phone_type = str(lead_row.get("phone_type") or "").strip().lower()
    wa_saved = str(lead_row.get("whatsapp_url") or "").strip()
    phone_e164 = lead_row.get("phone_e164")

    if phone_type in ("toll_free", "invalid"):
        return None, "Telefone inválido ou 0800 (sem WhatsApp)"

    if phone_type in ("whatsapp_confirmed", "mobile_whatsapp_likely") or wa_saved:
        link = build_whatsapp_link(phone_e164, message)
        if link:
            return link, "ok"
        if wa_saved:
            return wa_saved, "ok"

    if phone_type == "landline":
        if allow_landline:
            return build_whatsapp_link(phone_e164, message), "landline_override"
        return None, "Telefone fixo (marque 'Permitir fixo' para tentar WhatsApp Business)"

    return None, "Sem WhatsApp válido"


config = PipelineConfig()
crm = CRMStore(config.crm_db_path)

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

if "offer_pitch" not in st.session_state:
    st.session_state["offer_pitch"] = DEFAULT_OFFER_PITCH

# --- SIDEBAR ---
with st.sidebar:
    st.header("⚙️ Configuração da Operação")

    prospecting_mode = st.radio(
        "Modo de Prospecção",
        options=["local", "corporate"],
        format_func=lambda m: "📍 Local (WhatsApp + Diagnóstico)" if m == "local" else "🏢 Corporativo (Apenas E-mail)",
        index=0,
    )

    campaign_name = st.text_input("Nome da Campanha (Mini-CRM)", value="campanha_local")

    queries_text = st.text_area(
        "Buscas (uma por linha)",
        value=_load_default_queries(),
        height=110,
        help="Formato recomendado: '<Nicho> em <Cidade>, <UF>'",
    )

    source = st.selectbox(
        "Fonte de Extração",
        options=["auto", "overpass", "outscraper"],
        index=0,
        help="'auto' usa Outscraper se OUTSCRAPER_API_KEY estiver no .env; senão Overpass (OpenStreetMap gratuito).",
    )

    limit_per_query = st.slider("Limite por busca", min_value=5, max_value=200, value=20, step=5)
    output_filename = st.text_input("Arquivo de saída", value="leads_b2b_qualificados.xlsx")
    auto_save_crm = st.checkbox("Importar automaticamente no Mini-CRM", value=True)

    with st.expander("Opções Avançadas de Extração", expanded=False):
        check_live_sites = st.checkbox("Verificar sites ativos e SSL", value=True)
        scrape_site_contacts = st.checkbox("Raspar contatos no HTML (e-mail, WhatsApp, redes, CNPJ)", value=True)
        enable_cnpj_enrichment = st.checkbox("Enriquecer CNPJ / QSA via BrasilAPI", value=True)
        allow_catch_all = st.checkbox("Aceitar e-mails catch_all", value=False)
        use_cache = st.checkbox("Usar cache SQLite local", value=True)
        cache_ttl_days = st.number_input("TTL do cache (dias)", min_value=0, max_value=365, value=30)

    run_clicked = st.button("🚀 Executar Extração", type="primary", use_container_width=True)

    st.divider()
    st.subheader("🛡️ Modo Seguro (Anti-Ban)")
    warmup_level = st.selectbox(
        "Nível de Aquecimento (Warm-up)",
        options=list(WARMUP_PRESETS.keys()),
        format_func=lambda k: str(WARMUP_PRESETS[k]["label"]),
        index=0,
    )
    followup_hours = st.selectbox("Prazo de silêncio para Follow-up", options=[48, 72, 24], format_func=lambda h: f"{h} horas", index=0)
    with st.expander("Janela Comercial & Cooldown", expanded=False):
        bh_start = st.number_input("Início horário comercial (h)", min_value=6, max_value=12, value=8)
        bh_end = st.number_input("Fim horário comercial (h)", min_value=15, max_value=22, value=18)
        allow_sat = st.checkbox("Permitir sábados (até 13h)", value=True)
        allow_sun = st.checkbox("Permitir domingos", value=False)
        min_delay_sec = st.number_input("Delay mínimo entre envios (s)", min_value=15, max_value=300, value=45)

    safe_cfg = SafeModeConfig(
        warmup_level=warmup_level,
        business_hours_start=int(bh_start),
        business_hours_end=int(bh_end),
        allow_saturday=allow_sat,
        allow_sunday=allow_sun,
        min_delay_seconds=int(min_delay_sec),
        max_delay_seconds=max(int(min_delay_sec) + 45, 120),
    )

    st.divider()
    st.subheader("📂 Planilhas Salvas")
    exported_files = _list_exported_files(config.output_dir)
    if exported_files:
        selected_file = st.selectbox(
            "Carregar arquivo existente",
            options=exported_files,
            format_func=lambda p: p.name,
        )
        c_load1, c_load2 = st.columns(2)
        if c_load1.button("📥 Carregar", use_container_width=True):
            st.session_state["leads_df"] = _read_exported_file(selected_file)
            st.session_state["active_file_label"] = selected_file.name
            st.success(f"Carregado: {selected_file.name}")
        if c_load2.button("➕ Pro CRM", use_container_width=True):
            loaded = _read_exported_file(selected_file)
            stats = crm.upsert_leads_from_df(loaded, campaign_name=selected_file.stem)
            st.success(f"CRM: +{stats['inserted']} novos ({stats['duplicates_blocked']} duplicados bloqueados).")
    else:
        st.caption("Nenhuma planilha exportada ainda em `output/`.")

# --- EXECUÇÃO DO PIPELINE ---
if run_clicked:
    parsed_queries = [
        line.strip()
        for line in queries_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not parsed_queries:
        st.error("Informe pelo menos uma busca na barra lateral.")
    else:
        with st.status("Executando pipeline B2B...", expanded=True) as status_box:
            st.write(
                f"🔎 Consultas: **{len(parsed_queries)}** | Modo: **{prospecting_mode}** | "
                f"Fonte: **{source}** | Limite: **{limit_per_query}**"
            )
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
                    mode=prospecting_mode,
                )
                st.session_state["leads_df"] = result_df
                st.session_state["active_file_label"] = output_filename.strip() or "leads_b2b_qualificados.xlsx"

                crm_msg = ""
                if auto_save_crm and not result_df.empty:
                    crm_stats = crm.upsert_leads_from_df(result_df, campaign_name=campaign_name)
                    crm_msg = (
                        f" | Mini-CRM: +{crm_stats['inserted']} novos, "
                        f"{crm_stats['duplicates_blocked']} duplicados bloqueados."
                    )

                status_box.update(
                    label=f"Concluído! {len(result_df)} lead(s) processado(s){crm_msg}",
                    state="complete",
                    expanded=False,
                )
            except Exception as exc:
                status_box.update(label="Erro na execução do pipeline", state="error", expanded=True)
                st.error(f"Falha ao executar pipeline: {exc}")

# --- ABAS PRINCIPAIS ---
due_followups_df = crm.get_leads_due_for_followup()
tab_extract, tab_copilot, tab_kanban, tab_followup, tab_metrics = st.tabs(
    [
        "🔎 Extração & Diagnóstico",
        "🤖 Copiloto WhatsApp",
        "📌 Mini-CRM (Kanban)",
        f"⏰ Retomar Hoje ({len(due_followups_df)})",
        "📊 Métricas por Nicho",
    ]
)

# ==============================================================================
# ABA 1: EXTRAÇÃO & DIAGNÓSTICO
# ==============================================================================
with tab_extract:
    df: pd.DataFrame = st.session_state.get("leads_df", pd.DataFrame())
    if df.empty:
        st.info("👈 Configure suas buscas na barra lateral e clique em **Executar Extração** para gerar leads.")
    else:
        if st.session_state.get("active_file_label"):
            st.caption(f"Base ativa da última extração: `{st.session_state['active_file_label']}`")

        total_leads = len(df)
        score_col = "opportunity_score" if "opportunity_score" in df.columns else "lead_score"
        avg_score = float(df[score_col].mean()) if score_col in df.columns else 0.0
        whatsapp_count = int(_has_value(df["whatsapp"]).sum()) if "whatsapp" in df.columns else 0
        no_site_count = (
            int(
                df["digital_status"]
                .isin(["sem_site", "apenas_agregador", "site_fora_do_ar", "site_irrelevante", "site_sem_ssl"])
                .sum()
            )
            if "digital_status" in df.columns
            else 0
        )
        cnpj_count = int(_has_value(df["cnpj"]).sum()) if "cnpj" in df.columns else 0

        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("Total Extraído", total_leads)
        k2.metric("Score Médio", f"{avg_score:.1f} / 100")
        k3.metric("Com WhatsApp", whatsapp_count)
        k4.metric("Com Dor Digital", no_site_count)
        k5.metric("Com CNPJ / QSA", cnpj_count)

        c1, c2, c3 = st.columns(3)
        with c1:
            if "digital_status" in df.columns:
                diag_counts = df["digital_status"].fillna("desconhecido").astype(str).value_counts().reset_index()
                diag_counts.columns = ["Status Digital", "Leads"]
                fig_diag = px.pie(
                    diag_counts,
                    names="Status Digital",
                    values="Leads",
                    hole=0.45,
                    title="Diagnóstico de Presença Digital",
                    color_discrete_sequence=px.colors.qualitative.Set2,
                )
                fig_diag.update_layout(height=300, margin=dict(l=10, r=10, t=40, b=10))
                st.plotly_chart(fig_diag, use_container_width=True)
        with c2:
            if score_col in df.columns:
                fig_score = px.histogram(
                    df,
                    x=score_col,
                    nbins=10,
                    title="Distribuição de Score de Oportunidade",
                    color_discrete_sequence=["#0ea5e9"],
                )
                fig_score.update_layout(height=300, margin=dict(l=10, r=10, t=40, b=10))
                st.plotly_chart(fig_score, use_container_width=True)
        with c3:
            if "city" in df.columns:
                city_counts = df["city"].fillna("Não informado").astype(str).value_counts().head(10).reset_index()
                city_counts.columns = ["Cidade", "Leads"]
                fig_city = px.bar(
                    city_counts,
                    x="Leads",
                    y="Cidade",
                    orientation="h",
                    title="Top Cidades",
                    color="Leads",
                    color_continuous_scale="Blues",
                )
                fig_city.update_layout(height=300, margin=dict(l=10, r=10, t=40, b=10), coloraxis_showscale=False)
                st.plotly_chart(fig_city, use_container_width=True)

        st.subheader("📋 Leads Extraídos & Diagnóstico")
        f1, f2, f3, f4 = st.columns([2, 1.5, 1, 1])
        search_term = f1.text_input("Buscar por empresa, diagnóstico, cidade ou CNPJ", key="extract_search")
        diag_options = sorted(df["digital_status"].dropna().astype(str).unique().tolist()) if "digital_status" in df.columns else []
        selected_diags = f2.multiselect("Filtrar por Diagnóstico", options=diag_options)
        min_score = f3.slider("Score mínimo", min_value=0, max_value=100, value=0, step=5)
        only_wa = f4.checkbox("Somente com WhatsApp", value=False)

        filtered = df.copy()
        if score_col in filtered.columns:
            filtered = filtered[filtered[score_col] >= min_score]
        if selected_diags and "digital_status" in filtered.columns:
            filtered = filtered[filtered["digital_status"].astype(str).isin(selected_diags)]
        if only_wa and "whatsapp" in filtered.columns:
            filtered = filtered[_has_value(filtered["whatsapp"])]
        if search_term.strip():
            term = search_term.strip().lower()
            mask = filtered.astype(str).apply(lambda col: col.str.lower().str.contains(term, na=False)).any(axis=1)
            filtered = filtered[mask]

        st.caption(f"Exibindo **{len(filtered)}** de **{len(df)}** leads.")
        st.dataframe(
            filtered,
            use_container_width=True,
            hide_index=True,
            column_config={
                "opportunity_score": st.column_config.ProgressColumn("Oportunidade", min_value=0, max_value=100, format="%d"),
                "lead_score": st.column_config.ProgressColumn("Lead Score", min_value=0, max_value=100, format="%d"),
                "whatsapp": st.column_config.LinkColumn("WhatsApp"),
                "social_url": st.column_config.LinkColumn("Rede Social"),
            },
        )

        d1, d2, d3 = st.columns([1, 1, 2])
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
        if d3.button("📥 Enviar Filtrados para o Mini-CRM", use_container_width=True):
            stats = crm.upsert_leads_from_df(filtered, campaign_name=campaign_name)
            st.success(
                f"Importação concluída: **{stats['inserted']}** novos leads inseridos "
                f"(**{stats['duplicates_blocked']}** duplicados bloqueados)."
            )
            st.rerun()

# ==============================================================================
# ABA 2: COPILOTO WHATSAPP (MODO SEGURO)
# ==============================================================================
with tab_copilot:
    daily_stats = crm.get_daily_send_stats()
    safe_status = evaluate_safe_mode(
        sent_today=daily_stats["sent_today"],
        last_sent_at=daily_stats["last_sent_at"],
        cfg=safe_cfg,
    )

    s1, s2, s3, s4 = st.columns(4)
    s1.metric("Envios Hoje (Warm-up)", f"{safe_status.sent_today} / {safe_status.daily_limit}")
    s2.metric("Restante Hoje", safe_status.remaining_today)
    s3.metric("Janela Comercial", "✅ Aberta" if safe_status.in_business_hours else "🔒 Fora do horário")
    s4.metric("Intervalo Sugerido", f"{safe_status.recommended_next_delay_sec}s")

    st.progress(min(1.0, safe_status.sent_today / max(1, safe_status.daily_limit)))

    if safe_status.warnings:
        for warn in safe_status.warnings:
            st.warning(f"🛡️ **Modo Seguro:** {warn}")

    st.divider()
    cfg_col1, cfg_col2, cfg_col3 = st.columns([2.5, 1, 1])
    offer_pitch = cfg_col1.text_input(
        "Sua Oferta / Pitch (usado nas mensagens)",
        value=st.session_state["offer_pitch"],
        key="copilot_offer_input",
    )
    st.session_state["offer_pitch"] = offer_pitch
    ai_provider = cfg_col2.selectbox(
        "Motor de Mensagens",
        options=["auto", "spintax", "ollama", "gemini", "groq"],
        format_func=lambda p: {
            "auto": "Auto (API → Ollama → Spintax)",
            "spintax": "Spintax Local (Grátis / Instantâneo)",
            "ollama": "Ollama Local",
            "gemini": "Gemini Flash",
            "groq": "Groq",
        }[p],
    )
    allow_override_safe = cfg_col3.checkbox(
        "Ignorar trava de horário",
        value=False,
        help="Permite envio fora do horário comercial mantendo limite diário e cooldown ativos.",
    )
    allow_landline_wa = cfg_col3.checkbox(
        "Permitir fixo (WhatsApp Business)",
        value=False,
        help="Libera link wa.me para telefones fixos; números 0800 e inválidos continuam bloqueados.",
    )

    queue_df = crm.get_next_copilot_leads(limit=50)
    if queue_df.empty:
        st.info("Nenhum lead na fila **Pronto para envio** do Mini-CRM. Rode uma extração na Aba 1 ou importe uma planilha.")
    else:
        lead_options = queue_df["id"].tolist()
        lead_labels = {
            int(row["id"]): f"[{int(row['opportunity_score'])} pts] {row['company_name']} — {row['city'] or 'Sem cidade'} ({row['digital_status']})"
            for _, row in queue_df.iterrows()
        }
        selected_lead_id = st.selectbox(
            "Próximo Lead na Fila Prioritária",
            options=lead_options,
            format_func=lambda lid: lead_labels[lid],
        )
        lead_row = queue_df[queue_df["id"] == selected_lead_id].iloc[0].to_dict()

        msg_state_key = f"copilot_msg_{selected_lead_id}"
        fu_state_key = f"copilot_fu_{selected_lead_id}"
        prov_state_key = f"copilot_prov_{selected_lead_id}"

        if msg_state_key not in st.session_state:
            if lead_row.get("opening_message"):
                st.session_state[msg_state_key] = lead_row["opening_message"]
                st.session_state[fu_state_key] = lead_row.get("followup_message") or ""
                st.session_state[prov_state_key] = "salvo"
            else:
                gen = generate_outreach_messages(
                    lead=lead_row,
                    offer_pitch=offer_pitch,
                    provider=ai_provider,
                    gemini_api_key=config.gemini_api_key,
                    gemini_model=config.gemini_model,
                    groq_api_key=config.groq_api_key,
                    groq_model=config.groq_model,
                    ollama_url=config.ollama_url,
                    ollama_model=config.ollama_model,
                )
                st.session_state[msg_state_key] = gen.opening_message
                st.session_state[fu_state_key] = gen.followup_message
                st.session_state[prov_state_key] = gen.provider_used
                st.session_state[f"ta_{selected_lead_id}"] = gen.opening_message

        left_col, right_col = st.columns([1.05, 1.35])

        with left_col:
            st.markdown("#### 🔍 Diagnóstico do Lead")
            esc_company = html_escape(str(lead_row.get("company_name") or "-"))
            esc_city = html_escape(str(lead_row.get("city") or "-"))
            esc_state = html_escape(str(lead_row.get("state") or "-"))
            esc_cat = html_escape(str(lead_row.get("category") or "Negócio local"))
            esc_status = html_escape(str(lead_row.get("digital_status") or "-"))
            esc_diag = html_escape(str(lead_row.get("commercial_diagnosis") or "-"))
            esc_details = html_escape(str(lead_row.get("site_details") or ""))
            esc_phone = html_escape(str(lead_row.get("phone") or "-"))
            esc_phone_type = html_escape(str(lead_row.get("phone_type") or "invalid"))
            esc_domain = html_escape(str(lead_row.get("domain") or "Nenhum"))
            esc_social = html_escape(str(lead_row.get("social_url") or lead_row.get("facebook_url") or "-"))
            esc_contact = html_escape(str(lead_row.get("contact_name") or ""))
            esc_address = html_escape(str(lead_row.get("full_address") or ""))
            contact_line = f"<br/><span>👤 <strong>Contato/Sócio:</strong> {esc_contact}</span>" if esc_contact else ""
            addr_line = f"<br/><span>🗺️ <strong>Endereço:</strong> {esc_address}</span>" if esc_address else ""
            details_line = f"<br/><span>🔎 <strong>Detalhe Web:</strong> {esc_details}</span>" if esc_details else ""

            st.markdown(
                f"""
                <div class="diag-box">
                    <strong>{esc_company}</strong><br/>
                    <span>📍 {esc_city} / {esc_state} • 🏷️ {esc_cat}</span>{contact_line}{addr_line}<br/><br/>
                    <span>🎯 <strong>Score de Oportunidade:</strong> {int(lead_row['opportunity_score'])} / 100</span><br/>
                    <span>🩺 <strong>Status Digital:</strong> <code>{esc_status}</code></span><br/>
                    <span>💡 <strong>Gancho:</strong> {esc_diag}</span>{details_line}<br/><br/>
                    <span>📱 <strong>Telefone:</strong> {esc_phone} (<code>{esc_phone_type}</code>)</span><br/>
                    <span>🌐 <strong>Domínio:</strong> {esc_domain} {'(HTTPS ✅)' if lead_row.get('has_ssl') else ''}</span><br/>
                    <span>🔗 <strong>Social:</strong> {esc_social}</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

            if st.button("🗑️ Descartar Lead", use_container_width=True):
                crm.update_lead_status(int(selected_lead_id), "descartado")
                st.rerun()

        with right_col:
            st.markdown(f"#### ✍️ Mensagem Pronta (`provedor: {st.session_state[prov_state_key]}`)")
            ta_key = f"ta_{selected_lead_id}"
            if ta_key not in st.session_state:
                st.session_state[ta_key] = st.session_state[msg_state_key]
            edited_msg = st.text_area(
                "Mensagem de 1º Contato (edite se quiser)",
                height=150,
                key=ta_key,
            )
            st.session_state[msg_state_key] = edited_msg

            b1, b2, b3 = st.columns(3)
            if b1.button("🔄 Gerar Nova Variação", use_container_width=True):
                gen = generate_outreach_messages(
                    lead=lead_row,
                    offer_pitch=offer_pitch,
                    provider=ai_provider,
                    gemini_api_key=config.gemini_api_key,
                    gemini_model=config.gemini_model,
                    groq_api_key=config.groq_api_key,
                    groq_model=config.groq_model,
                    ollama_url=config.ollama_url,
                    ollama_model=config.ollama_model,
                )
                st.session_state[msg_state_key] = gen.opening_message
                st.session_state[fu_state_key] = gen.followup_message
                st.session_state[prov_state_key] = gen.provider_used
                st.session_state[ta_key] = gen.opening_message
                crm.save_lead_messages(int(selected_lead_id), gen.opening_message, gen.followup_message)
                st.rerun()

            wa_link, wa_reason = _resolve_copilot_wa_link(
                lead_row, edited_msg, allow_landline=allow_landline_wa
            )
            # Override de horário comercial mantém limite diário e cooldown sempre ativos
            can_dispatch = safe_status.can_send or (
                allow_override_safe
                and safe_status.remaining_today > 0
                and safe_status.cooldown_remaining_sec == 0
            )

            if wa_link and can_dispatch:
                btn_label = "📲 Abrir no WhatsApp (Fixo)" if wa_reason == "landline_override" else "📲 Abrir no WhatsApp"
                b2.link_button(btn_label, wa_link, use_container_width=True, type="primary")
            elif not wa_link:
                b2.button(wa_reason[:34], disabled=True, use_container_width=True, help=wa_reason)
            else:
                b2.button("🔒 Bloqueado (Modo Seguro)", disabled=True, use_container_width=True)

            if b3.button("✅ Marcar Contatado", use_container_width=True):
                crm.mark_contacted(
                    lead_id=int(selected_lead_id),
                    message_text=edited_msg,
                    provider_used=st.session_state[prov_state_key],
                    followup_hours=int(followup_hours),
                    max_followups=config.default_max_followups,
                )
                st.success(f"'{lead_row['company_name']}' movido para Contatado! Follow-up agendado em {followup_hours}h.")
                st.rerun()

# ==============================================================================
# ABA 3: MINI-CRM (KANBAN)
# ==============================================================================
with tab_kanban:
    all_crm_df = crm.get_leads()
    if all_crm_df.empty:
        st.info("Seu Mini-CRM ainda está vazio. Execute uma extração na Aba 1 para popular o Kanban.")
    else:
        kb_search = st.text_input("Filtrar cards no Kanban", placeholder="Empresa, cidade, campanha...", key="kb_search")
        if kb_search.strip():
            all_crm_df = crm.get_leads(search=kb_search)

        cols = st.columns(len(CRM_STATUSES))
        for col, status_key in zip(cols, CRM_STATUSES):
            sub = all_crm_df[all_crm_df["status"] == status_key]
            with col:
                st.markdown(f"### {CRM_STATUS_LABELS[status_key]} ({len(sub)})")
                for _, card in sub.head(15).iterrows():
                    lid = int(card["id"])
                    with st.container(border=True):
                        st.markdown(f"**{card['company_name']}**")
                        st.caption(
                            f"🎯 {card['opportunity_score']} pts • {card.get('city') or '-'} • `{card['digital_status']}`"
                        )
                        if card.get("last_contacted_at"):
                            st.caption(f"🕒 Contatado: {str(card['last_contacted_at'])[:16]}")
                        new_status = st.selectbox(
                            "Mover para",
                            options=list(CRM_STATUSES),
                            index=CRM_STATUSES.index(status_key),
                            format_func=lambda s: CRM_STATUS_LABELS[s],
                            key=f"kb_move_{lid}",
                            label_visibility="collapsed",
                        )
                        if new_status != status_key:
                            crm.update_lead_status(lid, new_status)
                            st.rerun()

# ==============================================================================
# ABA 4: RETOMAR HOJE (FOLLOW-UP)
# ==============================================================================
with tab_followup:
    st.subheader("⏰ Fila de Follow-up Baseada em Silêncio")
    if due_followups_df.empty:
        st.success("Nenhum lead aguardando retomada no momento! Leads contatados aparecem aqui após o prazo de silêncio.")
    else:
        st.caption(f"**{len(due_followups_df)}** lead(s) sem resposta desde o último contato.")
        for _, frow in due_followups_df.iterrows():
            fid = int(frow["id"])
            with st.container(border=True):
                c_info, c_msg = st.columns([1, 1.5])
                with c_info:
                    st.markdown(f"**{frow['company_name']}** ({frow['opportunity_score']} pts)")
                    st.caption(
                        f"📍 {frow.get('city') or '-'} • `{frow['digital_status']}` • Último contato: `{str(frow['last_contacted_at'])[:16]}`"
                    )
                    if st.button("💬 Marcar como Em Conversa", key=f"fu_reply_{fid}", use_container_width=True):
                        crm.update_lead_status(fid, "em_conversa")
                        st.rerun()

                with c_msg:
                    default_fu = frow.get("followup_message") or generate_outreach_messages(
                        lead=frow.to_dict(),
                        offer_pitch=st.session_state["offer_pitch"],
                        provider="spintax",
                    ).followup_message
                    fu_text = st.text_area(
                        "2ª mensagem curta sugerida",
                        value=default_fu,
                        height=85,
                        key=f"fu_ta_{fid}",
                    )
                    fb1, fb2 = st.columns(2)
                    fu_wa, fu_reason = _resolve_copilot_wa_link(
                        frow.to_dict(), fu_text, allow_landline=allow_landline_wa
                    )
                    can_dispatch_fu = safe_status.can_send or (
                        allow_override_safe
                        and safe_status.remaining_today > 0
                        and safe_status.cooldown_remaining_sec == 0
                    )
                    if fu_wa and can_dispatch_fu:
                        fb1.link_button("📲 Enviar Follow-up no WhatsApp", fu_wa, use_container_width=True, type="primary")
                    elif not fu_wa:
                        fb1.button(fu_reason[:34], disabled=True, use_container_width=True, help=fu_reason)
                    else:
                        fb1.button("🔒 Bloqueado (Modo Seguro)", disabled=True, use_container_width=True)
                    if fb2.button("✅ Registrar Follow-up", key=f"fu_done_{fid}", use_container_width=True):
                        crm.mark_contacted(
                            lead_id=fid,
                            message_text=fu_text,
                            provider_used="followup",
                            followup_hours=int(followup_hours),
                            is_followup=True,
                            max_followups=config.default_max_followups,
                        )
                        st.rerun()

# ==============================================================================
# ABA 5: MÉTRICAS POR NICHO
# ==============================================================================
with tab_metrics:
    st.subheader("📊 Métricas de Conversão por Nicho e Cidade")
    metrics_df = crm.get_niche_metrics()
    if metrics_df.empty:
        st.info("Ainda não há dados no Mini-CRM para gerar métricas de conversão.")
    else:
        tot_ext = int(metrics_df["extracted"].sum())
        tot_wa = int(metrics_df["with_whatsapp"].sum())
        tot_sent = int(metrics_df["contacted"].sum())
        tot_rep = int(metrics_df["replied"].sum())
        tot_conv = int(metrics_df["converted"].sum())

        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Leads no CRM", tot_ext)
        m2.metric("Com WhatsApp", f"{tot_wa} ({round(tot_wa / max(1, tot_ext) * 100, 1)}%)")
        m3.metric("Contatados", f"{tot_sent} ({round(tot_sent / max(1, tot_ext) * 100, 1)}%)")
        m4.metric("Em Conversa / Resp.", f"{tot_rep} ({round(tot_rep / max(1, tot_sent) * 100, 1)}%)")
        m5.metric("Convertidos", tot_conv)

        mc1, mc2 = st.columns(2)
        with mc1:
            fig_niche = px.bar(
                metrics_df.head(12),
                x="category",
                y=["extracted", "with_whatsapp", "contacted", "replied"],
                barmode="group",
                title="Funil por Categoria",
            )
            fig_niche.update_layout(height=340, margin=dict(l=10, r=10, t=40, b=10))
            st.plotly_chart(fig_niche, use_container_width=True)
        with mc2:
            fig_reply = px.bar(
                metrics_df.head(12),
                x="reply_rate_pct",
                y="category",
                orientation="h",
                title="Taxa de Resposta (%) por Categoria",
                color="reply_rate_pct",
                color_continuous_scale="Teal",
            )
            fig_reply.update_layout(height=340, margin=dict(l=10, r=10, t=40, b=10), coloraxis_showscale=False)
            st.plotly_chart(fig_reply, use_container_width=True)

        st.dataframe(metrics_df, use_container_width=True, hide_index=True)
