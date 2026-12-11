"""Motor de mensagens B2B: Spintax determinístico + fallback de LLM (Gemini -> Groq -> Ollama -> Spintax)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import random
import re
from typing import Any
from urllib.parse import quote

import requests

from .extractor import humanize_osm_category

logger = logging.getLogger("b2b_pipeline.message_engine")

DEFAULT_OFFER_PITCH = (
    "ajudar negócios locais a atrair mais clientes com presença digital profissional e captação pelo WhatsApp"
)

SPINTAX_GREETINGS = (
    "Olá, pessoal da {company}!",
    "Oi, equipe da {company}, tudo bem?",
    "Olá! Tudo bem por aí na {company}?",
    "Oi! Vi a {company} aqui em {city} e resolvi mandar um oi rápido.",
)

SPINTAX_NAMED_GREETINGS = (
    "Olá, {contact_first_name}! Tudo bem? Vi a {company} aqui em {city}.",
    "Oi, {contact_first_name}, tudo certo por aí na {company}?",
    "{time_greeting}, {contact_first_name}! Encontrei a {company} em {city} e resolvi chamar rápido.",
)

SPINTAX_HOOKS: dict[str, tuple[str, ...]] = {
    "sem_site": (
        "Notei pesquisando {category} em {city} que vocês ainda não têm um site próprio cadastrado no mapa.",
        "Estava olhando referências de {category} em {city} e vi que a {company} ainda não possui website próprio.",
        "Encontrei a {company} buscando por {category} em {city} e reparei que vocês ainda não têm uma página própria na web.",
    ),
    "apenas_agregador": (
        "Vi que hoje o link principal da {company} vai direto para rede social/agregador, sem um site próprio para captar quem pesquisa no Google.",
        "Notei que vocês usam apenas rede social/agregador como endereço principal em {city}, o que acaba fazendo perder buscas diretas no Google.",
    ),
    "site_fora_do_ar": (
        "Tentei acessar o site cadastrado da {company} agora há pouco e ele apareceu fora do ar.",
        "Reparei que o domínio cadastrado da {company} em {city} não está abrindo no momento — isso costuma fazer clientes desistirem antes de chamar.",
    ),
    "site_irrelevante": (
        "Tentei abrir o site da {company} agora há pouco e ele apareceu como página em construção/estacionada, sem informações para o cliente.",
        "Reparei que o domínio da {company} em {city} já está registrado, mas hoje não exibe uma página profissional ativa para quem busca no Google.",
        "Vi o endereço web da {company} e notei que ele está abrindo uma página temporária/vazia — dá para transformar isso rápido em um canal de clientes.",
    ),
    "site_sem_ssl": (
        "Acessando o site da {company}, notei que ele está sem cadeado de segurança (HTTPS/SSL), o que faz o navegador exibir alerta de 'não seguro'.",
        "Vi o site da {company} em {city} e percebi que ele ainda abre sem certificado HTTPS/SSL, o que derruba a confiança de quem chega pelo Google.",
    ),
    "site_ok": (
        "Encontrei a {company} pesquisando por {category} em {city} e gostei bastante da presença de vocês.",
        "Vi o trabalho da {company} em {city} no segmento de {category} e quis compartilhar uma ideia rápida.",
    ),
}

SPINTAX_CTAS = (
    "Trabalho com {offer}. Posso te mandar 2 ideias rápidas e sem compromisso para a {company}?",
    "Eu ajudo empresas locais com {offer}. Faz sentido eu te enviar um diagnóstico bem curto por aqui mesmo?",
    "Nosso foco é {offer}. Se tiver 2 minutinhos esta semana, posso te mostrar o que dá para melhorar rápido?",
)

SPINTAX_FOLLOWUPS = (
    "Oi, equipe da {company}! Passando só para ver se conseguiram ver minha mensagem anterior. Se não for prioridade agora, sem problemas!",
    "Olá novamente! Só retomando meu recado sobre a presença digital da {company} em {city}. Faz sentido conversarmos rapidinho?",
    "Oi! Sei que a rotina aí na {company} é corrida. Quer que eu te mande um exemplo prático em 30 segundos?",
)


@dataclass(slots=True)
class GeneratedMessages:
    """Resultado gerado pelo motor de mensagens."""

    opening_message: str
    followup_message: str
    provider_used: str


def build_whatsapp_link(phone_e164: str | None, message: str) -> str | None:
    """Monta link wa.me pronto com a mensagem encodada para abertura em 1 clique."""
    if not phone_e164:
        return None
    digits = re.sub(r"\D", "", str(phone_e164))
    if len(digits) < 10 or digits.startswith(("0800", "0300", "4004", "3003")):
        return None
    encoded = quote((message or "").strip(), safe="")
    return f"https://wa.me/{digits}?text={encoded}" if encoded else f"https://wa.me/{digits}"


def _clean_field(val: Any, fallback: str) -> str:
    if val is None:
        return fallback
    text = str(val).strip()
    return text if text and text.lower() != "nan" else fallback


def _extract_contact_first_name(lead: dict[str, Any]) -> str:
    raw = lead.get("first_name") or lead.get("contact_name") or ""
    text = _clean_field(raw, "")
    if not text:
        return ""
    first = text.split()[0].strip(".,;:")
    return first.capitalize() if len(first) >= 2 else ""


def _time_aware_greeting(now: datetime | None = None) -> str:
    hour = (now or datetime.now()).hour
    if 5 <= hour < 12:
        return "Bom dia"
    if 12 <= hour < 18:
        return "Boa tarde"
    return "Olá"


def render_spintax_messages(
    lead: dict[str, Any],
    offer_pitch: str = DEFAULT_OFFER_PITCH,
    seed: int | None = None,
    now: datetime | None = None,
) -> GeneratedMessages:
    """Gera variações naturais de 1ª mensagem e follow-up 100% offline via Spintax."""
    rng = random.Random(seed)
    company = _clean_field(lead.get("company_name"), "sua empresa")
    raw_category = _clean_field(lead.get("category"), "negócios locais")
    category = humanize_osm_category(raw_category)
    city = _clean_field(lead.get("city"), "sua região")
    digital_status = _clean_field(lead.get("digital_status"), "site_ok").lower()
    offer = (offer_pitch or DEFAULT_OFFER_PITCH).strip()
    contact_first_name = _extract_contact_first_name(lead)
    time_greeting = _time_aware_greeting(now)

    ctx = {
        "company": company,
        "category": category,
        "city": city,
        "offer": offer,
        "contact_first_name": contact_first_name,
        "time_greeting": time_greeting,
    }

    if contact_first_name:
        greeting_choice = rng.choice(SPINTAX_NAMED_GREETINGS).format(**ctx)
    else:
        greeting_choice = rng.choice(SPINTAX_GREETINGS).format(**ctx)
        if rng.random() < 0.45:
            greeting_choice = f"{time_greeting}, equipe da {company}! Tudo bem?"

    hooks = SPINTAX_HOOKS.get(digital_status, SPINTAX_HOOKS["site_ok"])
    hook_choice = rng.choice(hooks).format(**ctx)
    cta_choice = rng.choice(SPINTAX_CTAS).format(**ctx)
    followup_choice = rng.choice(SPINTAX_FOLLOWUPS).format(**ctx)
    if contact_first_name:
        followup_choice = followup_choice.replace(f"equipe da {company}", contact_first_name)

    opening = f"{greeting_choice} {hook_choice} {cta_choice}"
    return GeneratedMessages(
        opening_message=opening.strip(),
        followup_message=followup_choice.strip(),
        provider_used="spintax",
    )


def _build_llm_prompt(lead: dict[str, Any], offer_pitch: str) -> str:
    company = _clean_field(lead.get("company_name"), "Empresa")
    category = humanize_osm_category(_clean_field(lead.get("category"), "comércio local"))
    city = _clean_field(lead.get("city"), "cidade local")
    address = _clean_field(lead.get("full_address"), "")
    contact_first_name = _extract_contact_first_name(lead)
    social_url = _clean_field(lead.get("social_url"), "")
    diagnosis = _clean_field(lead.get("commercial_diagnosis"), "Presença digital padrão.")
    digital_status = _clean_field(lead.get("digital_status"), "site_ok")
    offer = (offer_pitch or DEFAULT_OFFER_PITCH).strip()

    extra_lines = []
    if contact_first_name:
        extra_lines.append(f"- Contato / Sócio: {contact_first_name}")
    if address:
        extra_lines.append(f"- Endereço/Bairro: {address}")
    if social_url:
        extra_lines.append(f"- Rede social: {social_url}")
    extra_block = ("\n" + "\n".join(extra_lines)) if extra_lines else ""

    return (
        "Você é um SDR brasileiro experiente em prospecção consultiva pelo WhatsApp. "
        "Escreva mensagens curtas, humanas, respeitosas e sem cara de spam para o negócio local abaixo.\n\n"
        f"- Empresa: {company}\n"
        f"- Categoria: {category}\n"
        f"- Cidade: {city}{extra_block}\n"
        f"- Status digital: {digital_status}\n"
        f"- Diagnóstico: {diagnosis}\n"
        f"- Oferta: {offer}\n\n"
        "Regras:\n"
        "1. Responda APENAS em JSON válido com as chaves 'opening_message' e 'followup_message'.\n"
        "2. 'opening_message': máximo 3 frases curtas (até 320 caracteres), mencionando o diagnóstico de forma natural e terminando com pergunta leve.\n"
        "3. 'followup_message': mensagem curta de retomada após 48h de silêncio (máximo 2 frases, até 180 caracteres).\n"
        "4. Não use emojis em excesso, não use jargão robótico e escreva em português do Brasil natural."
    )


def _parse_llm_json(raw_text: str) -> tuple[str, str] | None:
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None

    opening = str(data.get("opening_message") or "").strip()
    followup = str(data.get("followup_message") or "").strip()
    if opening and followup:
        return opening, followup
    return None


def _call_gemini(
    prompt: str,
    api_key: str,
    model: str = "gemini-2.5-flash",
    timeout: int = 15,
) -> tuple[str, str] | None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.7,
            "responseMimeType": "application/json",
        },
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    candidates = resp.json().get("candidates") or []
    if not candidates:
        return None
    parts = candidates[0].get("content", {}).get("parts") or []
    text = parts[0].get("text", "") if parts else ""
    return _parse_llm_json(text)


def _call_groq(
    prompt: str,
    api_key: str,
    model: str = "llama-3.3-70b-versatile",
    timeout: int = 15,
) -> tuple[str, str] | None:
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "temperature": 0.7,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": prompt}],
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    choices = resp.json().get("choices") or []
    if not choices:
        return None
    text = choices[0].get("message", {}).get("content", "")
    return _parse_llm_json(text)


def _call_ollama(
    prompt: str,
    ollama_url: str = "http://localhost:11434",
    ollama_model: str = "llama3.2",
    timeout: int = 20,
) -> tuple[str, str] | None:
    url = f"{ollama_url.rstrip('/')}/api/chat"
    payload = {
        "model": ollama_model,
        "stream": False,
        "format": "json",
        "messages": [{"role": "user", "content": prompt}],
        "options": {"temperature": 0.7},
    }
    # Connect timeout curto (1.5s) para fallback instantâneo quando Ollama não estiver rodando localmente
    resp = requests.post(url, json=payload, timeout=(min(1.5, float(timeout)), float(timeout)))
    resp.raise_for_status()
    text = resp.json().get("message", {}).get("content", "")
    return _parse_llm_json(text)


def generate_outreach_messages(
    lead: dict[str, Any],
    offer_pitch: str = DEFAULT_OFFER_PITCH,
    provider: str = "auto",
    gemini_api_key: str | None = None,
    gemini_model: str = "gemini-2.5-flash",
    groq_api_key: str | None = None,
    groq_model: str = "llama-3.3-70b-versatile",
    ollama_url: str = "http://localhost:11434",
    ollama_model: str = "llama3.2",
    timeout: int = 15,
    seed: int | None = None,
) -> GeneratedMessages:
    """Gera mensagens de abordagem e follow-up com fallback automático entre provedores."""
    requested = (provider or "auto").strip().lower()
    if requested == "spintax":
        return render_spintax_messages(lead, offer_pitch=offer_pitch, seed=seed)

    prompt = _build_llm_prompt(lead, offer_pitch=offer_pitch)

    chain: list[str]
    if requested == "auto":
        chain = ["gemini", "groq", "ollama"]
    else:
        chain = [requested]

    for candidate in chain:
        try:
            parsed: tuple[str, str] | None = None
            if candidate == "gemini" and gemini_api_key:
                parsed = _call_gemini(prompt, api_key=gemini_api_key, model=gemini_model, timeout=timeout)
            elif candidate == "groq" and groq_api_key:
                parsed = _call_groq(prompt, api_key=groq_api_key, model=groq_model, timeout=timeout)
            elif candidate == "ollama" and ollama_url:
                parsed = _call_ollama(
                    prompt,
                    ollama_url=ollama_url,
                    ollama_model=ollama_model,
                    timeout=timeout,
                )
            else:
                continue

            if parsed:
                return GeneratedMessages(
                    opening_message=parsed[0],
                    followup_message=parsed[1],
                    provider_used=candidate,
                )
        except Exception as exc:
            logger.warning("Provedor '%s' indisponível (%s). Acionando fallback...", candidate, exc)

    return render_spintax_messages(lead, offer_pitch=offer_pitch, seed=seed)
