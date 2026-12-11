# Prospector B2B Local & Lead Pipeline (`v2.1.0-beta`)

Engine modular em Python para prospecção B2B local e corporativa com custo operacional próximo de zero, **Diagnóstico Comercial de Presença Digital**, **Copiloto WhatsApp em Modo Seguro (Anti-Ban)**, **Mini-CRM SQLite (WAL)**, **Dashboard Interativo (Streamlit)** e **CLI automatizada**.

---

## O que a Engine faz

1. **Extração Multi-Modo (`src/extractor.py`):**
   - **Modo `local` (padrão):** consulta **Overpass/OSM** (100% gratuito) ou **Outscraper** capturando negócios **com e sem site** (`sem_site`), com catálogo expandido para nichos locais brasileiros, tradução natural PT-BR das categorias, extração de coordenadas (`lat`/`lon`), bairro, tags sociais (`instagram`, `facebook`, `whatsapp`) e proteção contra `remark`/timeouts silenciosos da Overpass.
   - **Modo `corporate`:** foca em empresas com domínio próprio e e-mail corporativo validado.
2. **Verificação Web, Relevância & Deduplicação (`src/site_scraper.py`, `src/cleaner.py`, `src/phone_utils.py`):**
   - Checagem paralela em `GET` streaming (sem requisição dupla `HEAD+GET`, sem retries travando em sites mortos), checagem de SSL/HTTPS, **detecção de redirecionamento de domínio para rede social/agregador** e **detecção de páginas estacionadas/em construção (`irrelevant_content`)**.
   - Raspagem de e-mails corporativos, WhatsApp, LinkedIn, Instagram, Facebook e **CNPJ validado (módulo 11)**.
   - Normalização de telefones brasileiros em E.164 (`phonenumbers`), separando `whatsapp_confirmed`, `mobile_whatsapp_likely`, `landline`, `toll_free` (`0800`) e `invalid`.
   - Deduplicação multi-chave com normalização de acentos (Unicode NFKD) por `place_id`/`osm_id`, telefone E.164, domínio, CNPJ e `empresa::cidade`.
3. **Diagnóstico Comercial & Scoring (`src/diagnostics.py`):**
   - Classifica leads em `sem_site`, `site_fora_do_ar`, `site_irrelevante`, `apenas_agregador`, `site_sem_ssl` ou `site_ok` e calcula `opportunity_score` (`0–100`).
4. **Enriquecimento & Validação (`src/enricher.py`, `src/verifier.py`):**
   - Consulta **BrasilAPI CNPJ/QSA** (razão social, CNAE e sócio-administrador — preservada no modo `local` mesmo sem e-mail), **Apollo.io** opcional e validação de sintaxe + **DNS MX (`dnspython`)** / **MillionVerifier**.
5. **Copiloto WhatsApp, Modo Seguro & Mini-CRM (`src/message_engine.py`, `src/safe_mode.py`, `src/crm_store.py`):**
   - Mensagens hiperpersonalizadas em PT-BR com fallback automático (`Gemini → Groq → Ollama → Spintax`), aproveitando nome do sócio e diagnóstico real.
   - Travas anti-ban (warm-up diário, janela comercial e cooldown/pausa de bloco) aplicadas a 1º contato e follow-up.
   - Mini-CRM persistente em SQLite (`data/crm.db`) com migração automática de schema, merge não-destrutivo em duplicatas, Kanban, fila **Retomar Hoje** com cadência finita e métricas por nicho.

---

## Estrutura do Projeto

```text
b2b_lead_pipeline/
├── src/
│   ├── config.py           # Configurações centralizadas + PipelineConfig.from_env()
│   ├── models.py           # Modelos tipados (SiteScrapeResult, PipelineMetrics)
│   ├── http_client.py      # Sessões HTTP thread-safe (com close_all), retry e RateLimiter
│   ├── cache.py            # Cache SQLite (WAL + TTL) segregado por modo e metadados de site
│   ├── extractor.py        # Etapa 1: Outscraper e Overpass/OSM (local sem_site + corporate)
│   ├── site_scraper.py     # Etapa 2a: Relevância HTML, SSL, redirect social e scraping + CNPJ
│   ├── cleaner.py          # Etapa 2b: Blacklist social/agregadores, NFKD e deduplicação multi-chave
│   ├── phone_utils.py      # Normalização E.164 BR e classificação WhatsApp vs Fixo vs 0800
│   ├── diagnostics.py      # Diagnóstico digital (6 status) e Opportunity Score (0–100)
│   ├── enricher.py         # Etapa 3: Apollo.io + BrasilAPI CNPJ/QSA (com modo require_email=False)
│   ├── verifier.py         # Etapa 4: Sintaxe + DNS MX + MillionVerifier API
│   ├── exporter.py         # Etapa 5: Ordenação e exportação formatada CSV/XLSX
│   ├── message_engine.py   # Spintax PT-BR + fallback LLM (Gemini/Groq/Ollama)
│   ├── safe_mode.py        # Modo Seguro Anti-Ban (warm-up, horário comercial, cooldown)
│   ├── crm_store.py        # Mini-CRM SQLite WAL (Kanban, follow-up finito, merge e métricas)
│   └── pipeline_service.py # Orquestração pura pronta para CLI, Streamlit e futura API FastAPI
├── data/                   # Bancos SQLite locais (crm.db e pipeline_cache.db — ignorados no Git)
├── output/                 # Planilhas exportadas (.xlsx / .csv — ignoradas no Git)
├── tests/
│   ├── test_pipeline.py       # Suíte base v1
│   ├── test_v2_prospector.py  # Suíte v2 (prospector local, copiloto, CRM)
│   └── test_engine_v21.py     # Suíte engine v2.1 (sem_site, relevância, NFKD, merge, service)
├── app.py                  # Dashboard Interativo + Copiloto + Mini-CRM (Streamlit)
├── main.py                 # CLI de produção
├── queries.example.txt     # Exemplo de lista de buscas
├── .env.example            # Template de chaves opcionais
└── requirements.txt
```

---

## Instalação

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

*(Opcional)* Para ativar APIs externas (Outscraper, Apollo, MillionVerifier, Gemini ou Groq):
```powershell
copy .env.example .env
```
> **Sem `.env`**, o sistema roda 100% gratuito com dados reais (**Overpass/OSM + Site Scraper + BrasilAPI CNPJ + DNS MX + Spintax PT-BR**).

---

## Como Usar (Compatível com Windows Device Guard)

> No Windows 11 com Controle Inteligente de Aplicativos / Device Guard, execute ferramentas Python sempre via `.\.venv\Scripts\python.exe -m <modulo>` (evite chamar `.exe` sem assinatura dentro de `.venv\Scripts\`).

### 1. Dashboard Visual + Copiloto + Mini-CRM
```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```
Acesse no navegador: **http://localhost:8501**

### 2. Execução via Terminal (CLI)
```powershell
# Modo local (padrão — inclui empresas sem site + diagnóstico + salva no Mini-CRM)
.\.venv\Scripts\python.exe main.py --mode local --query "Clínicas Odontológicas em Campinas, SP" --limit 25 --save-crm --campaign odonto_campinas

# Modo corporativo (foco em e-mail corporativo validado)
.\.venv\Scripts\python.exe main.py --mode corporate --queries-file queries.example.txt --limit 20 --output leads_b2b_qualificados.xlsx
```

### 3. Testes Automatizados
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
