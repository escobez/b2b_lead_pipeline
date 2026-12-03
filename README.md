# Lead Scraper B2B (`v1.0.0`)

Sistema modular em Python para prospecção B2B em produção, com **Dashboard Web Interativo (Streamlit + Plotly)** e **CLI automatizada**.

O pipeline realiza:
1. **Extração de empresas:** via **Outscraper (Google Maps)** quando `OUTSCRAPER_API_KEY` está configurada, ou automaticamente via **Overpass API (OpenStreetMap + Nominatim)** de forma 100% gratuita.
2. **Higienização & Scraping HTML:** filtro de redes sociais/agregadores (`instagram.com`, `linktr.ee`, `wa.me`, etc.), deduplicação por domínio raiz, checagem paralela HTTP thread-safe e raspagem de e-mails corporativos, WhatsApp, LinkedIn, Instagram e **CNPJ validado (módulo 11)**.
3. **Enriquecimento:** busca paralela com *rate limiter* no **Apollo.io** (`per_page=5`), consulta cadastral/QSA (sócios) na **BrasilAPI** quando há CNPJ válido, e fallback automático para e-mails raspados do site/Maps.
4. **Validação de E-mails:** checagem de sintaxe + verificação real de registros **DNS MX (`dnspython`)** e validação na **MillionVerifier API** (quando configurada).
5. **Lead Scoring & Exportação:** pontuação automática (`0–100`), ordenação dos leads, exportação formatada em `.xlsx` / `.csv` e visualização no Dashboard interativo.

---

## Estrutura do Projeto

```text
b2b_lead_pipeline/
├── src/
│   ├── models.py        # Modelos tipados (SiteScrapeResult, PipelineMetrics)
│   ├── config.py        # Configurações de produção, filtros e colunas
│   ├── http_client.py   # Sessão HTTP thread-safe, retry e RateLimiter
│   ├── cache.py         # Cache local SQLite (WAL + TTL)
│   ├── extractor.py     # Etapa 1: Outscraper (Maps) e Overpass (OSM)
│   ├── site_scraper.py  # Etapa 2a: Checagem HTTP e scraping HTML + CNPJ
│   ├── cleaner.py       # Etapa 2b: Blacklist social, domínio raiz e deduplicação
│   ├── enricher.py      # Etapa 3: Apollo.io + BrasilAPI CNPJ/QSA + fallback
│   ├── verifier.py      # Etapa 4: Sintaxe + DNS MX + MillionVerifier API
│   └── exporter.py      # Etapa 5: Ordenação e exportação CSV/XLSX
├── tests/
│   └── test_pipeline.py # Suíte de testes unitários automatizados
├── app.py               # Dashboard Visual Interativo (Streamlit + Plotly)
├── main.py              # CLI orquestradora de produção
├── queries.example.txt  # Exemplo de lista de buscas
├── .env.example         # Template de chaves de API
└── requirements.txt
```

---

## Instalação

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

*(Opcional)* Para ativar APIs pagas (Outscraper, Apollo.io e MillionVerifier), copie o template e preencha suas chaves:
```powershell
copy .env.example .env
```
> **Sem chaves no `.env`**, o sistema opera normalmente em modo gratuito com dados reais (**Overpass/OSM + Site Scraper HTML + BrasilAPI CNPJ + DNS MX**).

---

## Como Usar

### 1. Dashboard Visual Interativo (Recomendado)
```powershell
.\.venv\Scripts\streamlit.exe run app.py
```
Acesse no navegador: **http://localhost:8501**

No Dashboard você pode:
- Inserir buscas por nicho e cidade (ex.: `Clínicas Odontológicas em Campinas, SP`);
- Escolher a fonte (`auto`, `overpass` ou `outscraper`), limite por busca e opções de cache/scraping/CNPJ;
- Acompanhar KPIs (Total de Leads, Score Médio, WhatsApp, CNPJ/QSA, LinkedIn) e gráficos interativos;
- Filtrar leads por UF, score mínimo, WhatsApp, CNPJ ou busca textual;
- Carregar planilhas já exportadas em `output/` e baixar os resultados filtrados em `.xlsx` ou `.csv`.

### 2. Execução via Terminal (CLI)

**Usando arquivo de buscas:**
```powershell
.\.venv\Scripts\python.exe main.py --queries-file queries.example.txt --limit 20 --output leads_b2b_qualificados.xlsx
```

**Busca única inline:**
```powershell
.\.venv\Scripts\python.exe main.py --query "Empresas de Tecnologia em São Paulo, SP" --limit 30 --output tech_sp.xlsx
```

**Principais flags da CLI:**
- `--source {auto,outscraper,overpass}`: força a fonte de extração.
- `--limit N`: máximo de resultados por busca.
- `--allow-catch-all`: mantém e-mails `catch_all` (quando usando MillionVerifier).
- `--no-site-scrape`: desativa raspagem HTML dos sites.
- `--no-cnpj-enrich`: desativa consulta de CNPJ/QSA na BrasilAPI.
- `--cache-ttl-days 30`: define validade do cache SQLite (`0` desativa expiração).
- `--no-cache`: ignora o cache local.
- `--version`: exibe a versão instalada.

### 3. Testes Automatizados
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
