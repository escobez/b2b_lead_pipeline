"""Mini-CRM persistente em SQLite (WAL) com deduplicação cross-campanha, Kanban, Follow-up e Métricas."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
import unicodedata
from typing import Any
import pandas as pd

CRM_STATUSES: tuple[str, ...] = (
    "pronto",
    "contatado",
    "em_conversa",
    "convertido",
    "descartado",
)

CRM_STATUS_LABELS: dict[str, str] = {
    "pronto": "Pronto para envio",
    "contatado": "Contatado",
    "em_conversa": "Em conversa",
    "convertido": "Convertido",
    "descartado": "Descartado",
}

_MERGEABLE_TEXT_FIELDS: tuple[str, ...] = (
    "place_id",
    "category",
    "city",
    "state",
    "full_address",
    "domain",
    "raw_website",
    "phone",
    "phone_e164",
    "whatsapp_url",
    "email",
    "cnpj",
    "razao_social",
    "cnae",
    "contact_name",
    "contact_title",
    "social_url",
    "facebook_url",
    "site_health",
    "site_details",
)


def _norm_key(val: Any) -> str:
    """Normaliza chaves de deduplicação removendo acentos (NFKD) e pontuação."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    decomposed = unicodedata.normalize("NFKD", str(val).strip().lower())
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", ascii_text)


def _safe_str(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    text = str(val).strip()
    return "" if text.lower() in ("nan", "none") else text


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any) -> float | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _compose_contact_name(row: Any) -> str:
    existing = _safe_str(row.get("contact_name"))
    if existing:
        return existing
    first = _safe_str(row.get("first_name"))
    last = _safe_str(row.get("last_name"))
    return f"{first} {last}".strip()


class CRMStore:
    """Camada de persistência do Mini-CRM, histórico de disparos e métricas por nicho."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    place_id TEXT DEFAULT '',
                    dedup_key TEXT,
                    company_name TEXT NOT NULL,
                    category TEXT DEFAULT '',
                    city TEXT DEFAULT '',
                    state TEXT DEFAULT '',
                    full_address TEXT DEFAULT '',
                    domain TEXT DEFAULT '',
                    raw_website TEXT DEFAULT '',
                    phone TEXT DEFAULT '',
                    phone_e164 TEXT DEFAULT '',
                    phone_type TEXT DEFAULT 'invalid',
                    whatsapp_url TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    cnpj TEXT DEFAULT '',
                    razao_social TEXT DEFAULT '',
                    cnae TEXT DEFAULT '',
                    contact_name TEXT DEFAULT '',
                    contact_title TEXT DEFAULT '',
                    social_url TEXT DEFAULT '',
                    facebook_url TEXT DEFAULT '',
                    has_ssl INTEGER DEFAULT 0,
                    site_health TEXT DEFAULT '',
                    site_details TEXT DEFAULT '',
                    digital_status TEXT DEFAULT 'sem_site',
                    commercial_diagnosis TEXT DEFAULT '',
                    opportunity_score INTEGER DEFAULT 0,
                    lead_score INTEGER DEFAULT 0,
                    rating REAL,
                    reviews INTEGER,
                    lat REAL,
                    lon REAL,
                    status TEXT DEFAULT 'pronto',
                    campaign_name TEXT DEFAULT 'geral',
                    opening_message TEXT DEFAULT '',
                    followup_message TEXT DEFAULT '',
                    followup_count INTEGER DEFAULT 0,
                    last_contacted_at TEXT,
                    followup_due_at TEXT,
                    notes TEXT DEFAULT '',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._ensure_columns(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_place_id ON leads(place_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_phone_e164 ON leads(phone_e164);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_domain ON leads(domain);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_cnpj ON leads(cnpj);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_dedup_key ON leads(dedup_key);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outreach_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lead_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    channel TEXT DEFAULT 'whatsapp',
                    message_text TEXT DEFAULT '',
                    provider_used TEXT DEFAULT 'spintax',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (lead_id) REFERENCES leads(id)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_created_at ON outreach_events(created_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_lead_id ON outreach_events(lead_id);")

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection) -> None:
        """Migração segura automática de bancos crm.db criados em versões anteriores."""
        existing = {row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()}
        migrations = (
            ("place_id", "TEXT DEFAULT ''"),
            ("full_address", "TEXT DEFAULT ''"),
            ("razao_social", "TEXT DEFAULT ''"),
            ("cnae", "TEXT DEFAULT ''"),
            ("contact_name", "TEXT DEFAULT ''"),
            ("contact_title", "TEXT DEFAULT ''"),
            ("site_health", "TEXT DEFAULT ''"),
            ("site_details", "TEXT DEFAULT ''"),
            ("rating", "REAL"),
            ("reviews", "INTEGER"),
            ("lat", "REAL"),
            ("lon", "REAL"),
            ("followup_count", "INTEGER DEFAULT 0"),
        )
        for col_name, col_def in migrations:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE leads ADD COLUMN {col_name} {col_def};")

    def _find_duplicate_id(
        self,
        conn: sqlite3.Connection,
        place_id: str,
        phone_e164: str,
        domain: str,
        cnpj_digits: str,
        dedup_key: str,
    ) -> int | None:
        if place_id:
            row = conn.execute("SELECT id FROM leads WHERE place_id = ? LIMIT 1", (place_id,)).fetchone()
            if row:
                return int(row["id"])
        if phone_e164:
            row = conn.execute("SELECT id FROM leads WHERE phone_e164 = ? LIMIT 1", (phone_e164,)).fetchone()
            if row:
                return int(row["id"])
        if domain:
            row = conn.execute("SELECT id FROM leads WHERE domain = ? LIMIT 1", (domain,)).fetchone()
            if row:
                return int(row["id"])
        if len(cnpj_digits) == 14:
            row = conn.execute("SELECT id FROM leads WHERE cnpj = ? LIMIT 1", (cnpj_digits,)).fetchone()
            if row:
                return int(row["id"])
        if dedup_key:
            row = conn.execute("SELECT id FROM leads WHERE dedup_key = ? LIMIT 1", (dedup_key,)).fetchone()
            if row:
                return int(row["id"])
        return None

    def _merge_missing_fields(
        self,
        conn: sqlite3.Connection,
        lead_id: int,
        incoming: dict[str, Any],
        now_iso: str,
    ) -> None:
        """Enriquece campos vazios de um lead já existente sem alterar status, notas ou histórico."""
        current = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not current:
            return

        updates: dict[str, Any] = {}
        for field_name in _MERGEABLE_TEXT_FIELDS:
            cur_val = _safe_str(current[field_name])
            new_val = _safe_str(incoming.get(field_name))
            if not cur_val and new_val:
                updates[field_name] = new_val

        # Atualiza phone_type se antes era invalid/landline e agora veio whatsapp_confirmed/mobile
        if incoming.get("whatsapp_url") and not _safe_str(current["whatsapp_url"]):
            updates["phone_type"] = incoming.get("phone_type") or "whatsapp_confirmed"

        # Atualiza scores se a nova coleta trouxe dados mais completos
        for score_col in ("opportunity_score", "lead_score"):
            new_score = _safe_int(incoming.get(score_col), 0)
            if new_score > _safe_int(current[score_col], 0):
                updates[score_col] = new_score

        if not updates:
            return

        updates["updated_at"] = now_iso
        assignments = ", ".join(f"{col} = ?" for col in updates)
        values = list(updates.values()) + [lead_id]
        conn.execute(f"UPDATE leads SET {assignments} WHERE id = ?", values)

    def upsert_leads_from_df(self, df: pd.DataFrame, campaign_name: str = "geral") -> dict[str, int]:
        """Insere novos leads no Mini-CRM bloqueando duplicados e enriquecendo lacunas sem perda."""
        if df.empty:
            return {"inserted": 0, "duplicates_blocked": 0}

        inserted = 0
        duplicates_blocked = 0
        now_iso = datetime.now().isoformat(timespec="seconds")

        with self._connect() as conn:
            for _, row in df.iterrows():
                company_name = _safe_str(row.get("company_name")) or "Sem nome"
                city = _safe_str(row.get("city"))
                dedup_key = f"{_norm_key(company_name)}::{_norm_key(city)}" if _norm_key(company_name) else ""
                place_id = _safe_str(row.get("place_id"))
                phone_e164 = _safe_str(row.get("phone_e164"))
                domain = _safe_str(row.get("domain")).lower()
                cnpj_digits = re.sub(r"\D", "", _safe_str(row.get("cnpj")))

                incoming_payload = {
                    "place_id": place_id,
                    "category": _safe_str(row.get("category")),
                    "city": city,
                    "state": _safe_str(row.get("state")),
                    "full_address": _safe_str(row.get("full_address")),
                    "domain": domain,
                    "raw_website": _safe_str(row.get("raw_website")),
                    "phone": _safe_str(row.get("phone")),
                    "phone_e164": phone_e164,
                    "phone_type": _safe_str(row.get("phone_type")) or "invalid",
                    "whatsapp_url": _safe_str(row.get("whatsapp")),
                    "email": _safe_str(row.get("email")),
                    "cnpj": cnpj_digits,
                    "razao_social": _safe_str(row.get("razao_social")),
                    "cnae": _safe_str(row.get("cnae")),
                    "contact_name": _compose_contact_name(row),
                    "contact_title": _safe_str(row.get("title") or row.get("contact_title")),
                    "social_url": _safe_str(row.get("social_url")),
                    "facebook_url": _safe_str(row.get("facebook_url")),
                    "site_health": _safe_str(row.get("site_health")),
                    "site_details": _safe_str(row.get("site_details")),
                    "opportunity_score": _safe_int(row.get("opportunity_score"), 0),
                    "lead_score": _safe_int(row.get("lead_score"), 0),
                }

                existing_id = self._find_duplicate_id(
                    conn, place_id, phone_e164, domain, cnpj_digits, dedup_key
                )
                if existing_id is not None:
                    self._merge_missing_fields(conn, existing_id, incoming_payload, now_iso)
                    duplicates_blocked += 1
                    continue

                reviews_raw = _safe_float(row.get("reviews"))
                reviews_int = int(reviews_raw) if reviews_raw is not None else None

                conn.execute(
                    """
                    INSERT INTO leads (
                        place_id, dedup_key, company_name, category, city, state, full_address,
                        domain, raw_website, phone, phone_e164, phone_type, whatsapp_url, email,
                        cnpj, razao_social, cnae, contact_name, contact_title,
                        social_url, facebook_url, has_ssl, site_health, site_details,
                        digital_status, commercial_diagnosis, opportunity_score, lead_score,
                        rating, reviews, lat, lon, status, campaign_name, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, 'pronto', ?, ?, ?
                    )
                    """,
                    (
                        place_id,
                        dedup_key,
                        company_name,
                        incoming_payload["category"],
                        city,
                        incoming_payload["state"],
                        incoming_payload["full_address"],
                        domain,
                        incoming_payload["raw_website"],
                        incoming_payload["phone"],
                        phone_e164,
                        incoming_payload["phone_type"],
                        incoming_payload["whatsapp_url"],
                        incoming_payload["email"],
                        cnpj_digits,
                        incoming_payload["razao_social"],
                        incoming_payload["cnae"],
                        incoming_payload["contact_name"],
                        incoming_payload["contact_title"],
                        incoming_payload["social_url"],
                        incoming_payload["facebook_url"],
                        int(bool(row.get("has_ssl"))) if pd.notna(row.get("has_ssl")) else 0,
                        incoming_payload["site_health"],
                        incoming_payload["site_details"],
                        _safe_str(row.get("digital_status")) or "sem_site",
                        _safe_str(row.get("commercial_diagnosis")),
                        incoming_payload["opportunity_score"],
                        incoming_payload["lead_score"],
                        _safe_float(row.get("rating")),
                        reviews_int,
                        _safe_float(row.get("lat")),
                        _safe_float(row.get("lon")),
                        campaign_name.strip() or "geral",
                        now_iso,
                        now_iso,
                    ),
                )
                inserted += 1

        return {"inserted": inserted, "duplicates_blocked": duplicates_blocked}

    def get_lead_by_id(self, lead_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            return dict(row) if row else None

    def get_lead_events(self, lead_id: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM outreach_events WHERE lead_id = ? ORDER BY created_at DESC",
                (lead_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_leads(
        self,
        status: str | None = None,
        search: str | None = None,
        only_whatsapp: bool = False,
    ) -> pd.DataFrame:
        """Retorna os leads do Mini-CRM ordenados por Score de Oportunidade."""
        clauses: list[str] = []
        params: list[Any] = []

        if status:
            clauses.append("status = ?")
            params.append(status)
        if only_whatsapp:
            clauses.append("(whatsapp_url != '' AND whatsapp_url IS NOT NULL)")
        if search and search.strip():
            like = f"%{search.strip().lower()}%"
            clauses.append(
                "(LOWER(company_name) LIKE ? OR LOWER(category) LIKE ? OR LOWER(city) LIKE ? OR LOWER(campaign_name) LIKE ?)"
            )
            params.extend([like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM leads {where} ORDER BY opportunity_score DESC, id DESC"
        with self._connect() as conn:
            return pd.read_sql_query(sql, conn, params=params)

    def get_next_copilot_leads(self, limit: int = 50) -> pd.DataFrame:
        """Retorna fila prioritária de leads prontos para abordagem no Copiloto."""
        sql = """
            SELECT * FROM leads
            WHERE status = 'pronto'
            ORDER BY
                CASE WHEN whatsapp_url != '' AND whatsapp_url IS NOT NULL THEN 0 ELSE 1 END,
                opportunity_score DESC,
                id ASC
            LIMIT ?
        """
        with self._connect() as conn:
            return pd.read_sql_query(sql, conn, params=[limit])

    def save_lead_messages(self, lead_id: int, opening_message: str, followup_message: str) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE leads
                SET opening_message = ?, followup_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (opening_message, followup_message, now_iso, lead_id),
            )

    def mark_contacted(
        self,
        lead_id: int,
        message_text: str,
        provider_used: str = "spintax",
        followup_hours: int = 48,
        is_followup: bool = False,
        max_followups: int = 2,
        now: datetime | None = None,
    ) -> None:
        """Transição para 'contatado', timestamp, agendamento finito de follow-up e log de evento."""
        current = now or datetime.now()
        now_iso = current.isoformat(timespec="seconds")
        next_due_iso: str | None = (current + timedelta(hours=followup_hours)).isoformat(timespec="seconds")
        event_type = "followup" if is_followup else "first_contact"

        with self._connect() as conn:
            if is_followup:
                row = conn.execute("SELECT COALESCE(followup_count, 0) AS fc FROM leads WHERE id = ?", (lead_id,)).fetchone()
                new_count = (int(row["fc"]) if row else 0) + 1
                if max_followups > 0 and new_count >= max_followups:
                    next_due_iso = None
                conn.execute(
                    """
                    UPDATE leads
                    SET status = 'contatado',
                        followup_message = ?,
                        followup_count = ?,
                        last_contacted_at = ?,
                        followup_due_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (message_text, new_count, now_iso, next_due_iso, now_iso, lead_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE leads
                    SET status = 'contatado',
                        opening_message = ?,
                        last_contacted_at = ?,
                        followup_due_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (message_text, now_iso, next_due_iso, now_iso, lead_id),
                )

            conn.execute(
                """
                INSERT INTO outreach_events (lead_id, event_type, channel, message_text, provider_used, created_at)
                VALUES (?, ?, 'whatsapp', ?, ?, ?)
                """,
                (lead_id, event_type, message_text, provider_used, now_iso),
            )

    def update_lead_status(self, lead_id: int, new_status: str, notes: str | None = None) -> None:
        if new_status not in CRM_STATUSES:
            raise ValueError(f"Status inválido: {new_status}")
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            if notes is not None:
                conn.execute(
                    "UPDATE leads SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
                    (new_status, notes, now_iso, lead_id),
                )
            else:
                conn.execute(
                    "UPDATE leads SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, now_iso, lead_id),
                )

    def get_leads_due_for_followup(self, now: datetime | None = None) -> pd.DataFrame:
        """Retorna leads em 'contatado' cujo prazo de silêncio (48h/72h) já venceu."""
        cutoff = (now or datetime.now()).isoformat(timespec="seconds")
        sql = """
            SELECT * FROM leads
            WHERE status = 'contatado'
              AND followup_due_at IS NOT NULL
              AND followup_due_at != ''
              AND followup_due_at <= ?
            ORDER BY followup_due_at ASC, opportunity_score DESC
        """
        with self._connect() as conn:
            return pd.read_sql_query(sql, conn, params=[cutoff])

    def get_daily_send_stats(self, now: datetime | None = None) -> dict[str, Any]:
        """Retorna total de envios no dia atual e horário do último disparo (para o Modo Seguro)."""
        current = now or datetime.now()
        day_prefix = current.strftime("%Y-%m-%d")
        with self._connect() as conn:
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM outreach_events WHERE created_at LIKE ?",
                (f"{day_prefix}%",),
            ).fetchone()
            last_row = conn.execute(
                "SELECT created_at FROM outreach_events WHERE created_at LIKE ? ORDER BY created_at DESC LIMIT 1",
                (f"{day_prefix}%",),
            ).fetchone()

        sent_today = int(count_row["cnt"]) if count_row else 0
        last_sent_at: datetime | None = None
        if last_row and last_row["created_at"]:
            try:
                last_sent_at = datetime.fromisoformat(last_row["created_at"])
            except ValueError:
                last_sent_at = None

        return {"sent_today": sent_today, "last_sent_at": last_sent_at}

    def get_niche_metrics(self) -> pd.DataFrame:
        """Calcula métricas de funil e conversão por categoria e cidade."""
        sql = """
            SELECT
                CASE WHEN TRIM(COALESCE(category, '')) = '' THEN 'Sem categoria' ELSE category END AS category,
                CASE WHEN TRIM(COALESCE(city, '')) = '' THEN 'Sem cidade' ELSE city END AS city,
                COUNT(*) AS extracted,
                SUM(CASE WHEN whatsapp_url != '' AND whatsapp_url IS NOT NULL THEN 1 ELSE 0 END) AS with_whatsapp,
                SUM(CASE WHEN status IN ('contatado', 'em_conversa', 'convertido') THEN 1 ELSE 0 END) AS contacted,
                SUM(CASE WHEN status IN ('em_conversa', 'convertido') THEN 1 ELSE 0 END) AS replied,
                SUM(CASE WHEN status = 'convertido' THEN 1 ELSE 0 END) AS converted,
                ROUND(AVG(opportunity_score), 1) AS avg_opportunity_score
            FROM leads
            GROUP BY 1, 2
            ORDER BY extracted DESC, avg_opportunity_score DESC
        """
        with self._connect() as conn:
            df = pd.read_sql_query(sql, conn)

        if df.empty:
            return df

        df["send_rate_pct"] = (
            (df["contacted"] / df["extracted"].replace(0, pd.NA) * 100).fillna(0).round(1)
        )
        df["reply_rate_pct"] = (
            (df["replied"] / df["contacted"].replace(0, pd.NA) * 100).fillna(0).round(1)
        )
        return df
