"""Camada de cache local em SQLite com WAL e TTL para idempotência e economia de créditos."""

import json
import sqlite3
from pathlib import Path
from typing import Any


class PipelineCache:
    """Armazena resultados intermediários de extração, sites, CNPJ, Apollo, MX e MillionVerifier."""

    def __init__(self, db_path: Path, ttl_days: int = 30) -> None:
        self.db_path = db_path
        self.ttl_days = ttl_days
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30.0)

    def _ttl_modifier(self) -> str:
        return f"-{self.ttl_days} days"

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS extraction_cache (
                    query_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS site_status (
                    domain TEXT PRIMARY KEY,
                    is_alive INTEGER NOT NULL,
                    has_ssl INTEGER DEFAULT 0,
                    site_health TEXT DEFAULT '',
                    site_details TEXT DEFAULT '',
                    redirected_social_url TEXT DEFAULT '',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            existing_site_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(site_status)").fetchall()
            }
            for col_name, col_def in (
                ("has_ssl", "INTEGER DEFAULT 0"),
                ("site_health", "TEXT DEFAULT ''"),
                ("site_details", "TEXT DEFAULT ''"),
                ("redirected_social_url", "TEXT DEFAULT ''"),
            ):
                if col_name not in existing_site_cols:
                    conn.execute(f"ALTER TABLE site_status ADD COLUMN {col_name} {col_def};")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS site_contacts (
                    domain TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cnpj_enrichment (
                    cnpj TEXT PRIMARY KEY,
                    payload_json TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS apollo_enrichment (
                    domain TEXT PRIMARY KEY,
                    payload_json TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mx_cache (
                    domain TEXT PRIMARY KEY,
                    has_mx INTEGER NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS email_verification (
                    email TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    def _query_one(self, sql_with_ttl: str, sql_no_ttl: str, key: str) -> Any:
        with self._connect() as conn:
            if self.ttl_days > 0:
                return conn.execute(sql_with_ttl, (key, self._ttl_modifier())).fetchone()
            return conn.execute(sql_no_ttl, (key,)).fetchone()

    def get_extraction(
        self,
        query: str,
        limit: int,
        source: str = "outscraper",
        mode: str = "corporate",
    ) -> list[dict[str, Any]] | None:
        """Recupera registros em cache de uma consulta respeitando modo e TTL."""
        normalized_mode = (mode or "corporate").strip().lower()
        query_key = f"{source}::{normalized_mode}::{query.strip().lower()}::{limit}"
        row = self._query_one(
            "SELECT payload_json FROM extraction_cache WHERE query_key = ? AND updated_at >= datetime('now', ?)",
            "SELECT payload_json FROM extraction_cache WHERE query_key = ?",
            query_key,
        )
        return json.loads(row[0]) if row is not None else None

    def set_extraction(
        self,
        query: str,
        limit: int,
        records: list[dict[str, Any]],
        source: str = "outscraper",
        mode: str = "corporate",
    ) -> None:
        """Persiste registros extraídos de uma consulta segregados por modo."""
        normalized_mode = (mode or "corporate").strip().lower()
        query_key = f"{source}::{normalized_mode}::{query.strip().lower()}::{limit}"
        serialized = json.dumps(records, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO extraction_cache (query_key, payload_json)
                VALUES (?, ?)
                ON CONFLICT(query_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (query_key, serialized),
            )

    def get_site_status(self, domain: str) -> bool | None:
        row = self._query_one(
            "SELECT is_alive FROM site_status WHERE domain = ? AND updated_at >= datetime('now', ?)",
            "SELECT is_alive FROM site_status WHERE domain = ?",
            domain,
        )
        return bool(row[0]) if row is not None else None

    def get_site_meta(self, domain: str) -> dict[str, Any] | None:
        """Recupera metadados completos do status do site (is_alive, has_ssl, site_health, redirect)."""
        row = self._query_one(
            """
            SELECT is_alive, has_ssl, site_health, site_details, redirected_social_url
            FROM site_status
            WHERE domain = ? AND updated_at >= datetime('now', ?)
            """,
            """
            SELECT is_alive, has_ssl, site_health, site_details, redirected_social_url
            FROM site_status
            WHERE domain = ?
            """,
            domain,
        )
        if row is None:
            return None
        is_alive = bool(row[0])
        site_health = row[2] or ("online_relevant" if is_alive else "offline")
        return {
            "is_alive": is_alive,
            "has_ssl": bool(row[1]),
            "site_health": site_health,
            "site_details": row[3] or "",
            "redirected_social_url": row[4] or None,
        }

    def set_site_status(
        self,
        domain: str,
        is_alive: bool,
        has_ssl: bool = False,
        site_health: str | None = None,
        site_details: str = "",
        redirected_social_url: str | None = None,
    ) -> None:
        effective_health = site_health or ("online_relevant" if is_alive else "offline")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO site_status (
                    domain, is_alive, has_ssl, site_health, site_details, redirected_social_url
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    is_alive = excluded.is_alive,
                    has_ssl = excluded.has_ssl,
                    site_health = excluded.site_health,
                    site_details = excluded.site_details,
                    redirected_social_url = excluded.redirected_social_url,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    domain,
                    int(is_alive),
                    int(has_ssl),
                    effective_health,
                    site_details or "",
                    redirected_social_url or "",
                ),
            )

    def get_site_contacts(self, domain: str) -> dict[str, Any] | None:
        row = self._query_one(
            "SELECT payload_json FROM site_contacts WHERE domain = ? AND updated_at >= datetime('now', ?)",
            "SELECT payload_json FROM site_contacts WHERE domain = ?",
            domain,
        )
        return json.loads(row[0]) if row is not None else None

    def set_site_contacts(self, domain: str, contacts: dict[str, Any]) -> None:
        serialized = json.dumps(contacts, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO site_contacts (domain, payload_json)
                VALUES (?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (domain, serialized),
            )

    def get_cnpj(self, cnpj_digits: str) -> tuple[bool, dict[str, Any] | None]:
        row = self._query_one(
            "SELECT payload_json FROM cnpj_enrichment WHERE cnpj = ? AND updated_at >= datetime('now', ?)",
            "SELECT payload_json FROM cnpj_enrichment WHERE cnpj = ?",
            cnpj_digits,
        )
        if row is None:
            return False, None
        return True, json.loads(row[0]) if row[0] else None

    def set_cnpj(self, cnpj_digits: str, payload: dict[str, Any] | None) -> None:
        serialized = json.dumps(payload, ensure_ascii=False) if payload else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cnpj_enrichment (cnpj, payload_json)
                VALUES (?, ?)
                ON CONFLICT(cnpj) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (cnpj_digits, serialized),
            )

    def get_apollo(self, domain: str) -> tuple[bool, dict[str, Any] | None]:
        row = self._query_one(
            "SELECT payload_json FROM apollo_enrichment WHERE domain = ? AND updated_at >= datetime('now', ?)",
            "SELECT payload_json FROM apollo_enrichment WHERE domain = ?",
            domain,
        )
        if row is None:
            return False, None
        return True, json.loads(row[0]) if row[0] else None

    def set_apollo(self, domain: str, payload: dict[str, Any] | None) -> None:
        serialized = json.dumps(payload, ensure_ascii=False) if payload else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO apollo_enrichment (domain, payload_json)
                VALUES (?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (domain, serialized),
            )

    def get_mx_status(self, domain: str) -> bool | None:
        row = self._query_one(
            "SELECT has_mx FROM mx_cache WHERE domain = ? AND updated_at >= datetime('now', ?)",
            "SELECT has_mx FROM mx_cache WHERE domain = ?",
            domain.lower(),
        )
        return bool(row[0]) if row is not None else None

    def set_mx_status(self, domain: str, has_mx: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mx_cache (domain, has_mx)
                VALUES (?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    has_mx = excluded.has_mx,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (domain.lower(), int(has_mx)),
            )

    def get_email_status(self, email: str) -> str | None:
        row = self._query_one(
            "SELECT status FROM email_verification WHERE email = ? AND updated_at >= datetime('now', ?)",
            "SELECT status FROM email_verification WHERE email = ?",
            email.lower(),
        )
        return row[0] if row is not None else None

    def set_email_status(self, email: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO email_verification (email, status)
                VALUES (?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    status = excluded.status,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (email.lower(), status),
            )
