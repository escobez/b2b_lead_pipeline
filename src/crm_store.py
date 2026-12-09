"""Mini-CRM persistente em SQLite (WAL) com deduplicação cross-campanha, Kanban, Follow-up e Métricas."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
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


def _norm_key(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    return re.sub(r"[^a-z0-9]+", "", str(val).strip().lower())


def _safe_str(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    text = str(val).strip()
    return "" if text.lower() == "nan" else text


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


class CRMStore:
    """Camada de persistência do Mini-CRM, histórico de disparos e métricas por nicho."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT,
                    company_name TEXT NOT NULL,
                    category TEXT DEFAULT '',
                    city TEXT DEFAULT '',
                    state TEXT DEFAULT '',
                    domain TEXT DEFAULT '',
                    raw_website TEXT DEFAULT '',
                    phone TEXT DEFAULT '',
                    phone_e164 TEXT DEFAULT '',
                    phone_type TEXT DEFAULT 'invalid',
                    whatsapp_url TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    cnpj TEXT DEFAULT '',
                    social_url TEXT DEFAULT '',
                    facebook_url TEXT DEFAULT '',
                    has_ssl INTEGER DEFAULT 0,
                    digital_status TEXT DEFAULT 'sem_site',
                    commercial_diagnosis TEXT DEFAULT '',
                    opportunity_score INTEGER DEFAULT 0,
                    lead_score INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'pronto',
                    campaign_name TEXT DEFAULT 'geral',
                    opening_message TEXT DEFAULT '',
                    followup_message TEXT DEFAULT '',
                    last_contacted_at TEXT,
                    followup_due_at TEXT,
                    notes TEXT DEFAULT '',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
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

    def _find_duplicate_id(
        self,
        conn: sqlite3.Connection,
        phone_e164: str,
        domain: str,
        cnpj_digits: str,
        dedup_key: str,
    ) -> int | None:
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

    def upsert_leads_from_df(self, df: pd.DataFrame, campaign_name: str = "geral") -> dict[str, int]:
        """Insere novos leads no Mini-CRM bloqueando duplicados entre campanhas."""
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
                phone_e164 = _safe_str(row.get("phone_e164"))
                domain = _safe_str(row.get("domain")).lower()
                cnpj_digits = re.sub(r"\D", "", _safe_str(row.get("cnpj")))

                existing_id = self._find_duplicate_id(conn, phone_e164, domain, cnpj_digits, dedup_key)
                if existing_id is not None:
                    duplicates_blocked += 1
                    continue

                conn.execute(
                    """
                    INSERT INTO leads (
                        dedup_key, company_name, category, city, state, domain, raw_website,
                        phone, phone_e164, phone_type, whatsapp_url, email, cnpj,
                        social_url, facebook_url, has_ssl, digital_status, commercial_diagnosis,
                        opportunity_score, lead_score, status, campaign_name, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pronto', ?, ?, ?)
                    """,
                    (
                        dedup_key,
                        company_name,
                        _safe_str(row.get("category")),
                        city,
                        _safe_str(row.get("state")),
                        domain,
                        _safe_str(row.get("raw_website")),
                        _safe_str(row.get("phone")),
                        phone_e164,
                        _safe_str(row.get("phone_type")) or "invalid",
                        _safe_str(row.get("whatsapp")),
                        _safe_str(row.get("email")),
                        cnpj_digits,
                        _safe_str(row.get("social_url")),
                        _safe_str(row.get("facebook_url")),
                        int(bool(row.get("has_ssl"))) if pd.notna(row.get("has_ssl")) else 0,
                        _safe_str(row.get("digital_status")) or "sem_site",
                        _safe_str(row.get("commercial_diagnosis")),
                        _safe_int(row.get("opportunity_score"), 0),
                        _safe_int(row.get("lead_score"), 0),
                        campaign_name.strip() or "geral",
                        now_iso,
                        now_iso,
                    ),
                )
                inserted += 1

        return {"inserted": inserted, "duplicates_blocked": duplicates_blocked}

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
        now: datetime | None = None,
    ) -> None:
        """Transição automática para 'contatado', timestamp, agendamento de follow-up e log de evento."""
        current = now or datetime.now()
        now_iso = current.isoformat(timespec="seconds")
        followup_iso = (current + timedelta(hours=followup_hours)).isoformat(timespec="seconds")
        event_type = "followup" if is_followup else "first_contact"

        with self._connect() as conn:
            if is_followup:
                conn.execute(
                    """
                    UPDATE leads
                    SET status = 'contatado',
                        followup_message = ?,
                        last_contacted_at = ?,
                        followup_due_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (message_text, now_iso, followup_iso, now_iso, lead_id),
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
                    (message_text, now_iso, followup_iso, now_iso, lead_id),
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
