"""Etapa 5: Normalização final, ordenação, formatação de planilha e exportação segura."""

from datetime import datetime
import logging
from pathlib import Path
from openpyxl.utils import get_column_letter
import pandas as pd

logger = logging.getLogger("b2b_pipeline.exporter")


def _sort_leads(df: pd.DataFrame) -> pd.DataFrame:
    sort_cols: list[str] = []
    ascending: list[bool] = []

    if "opportunity_score" in df.columns:
        sort_cols.append("opportunity_score")
        ascending.append(False)

    if "lead_score" in df.columns:
        sort_cols.append("lead_score")
        ascending.append(False)

    for col in ("state", "city", "company_name"):
        if col in df.columns:
            sort_cols.append(col)
            ascending.append(True)

    if sort_cols:
        return df.sort_values(by=sort_cols, ascending=ascending, na_position="last").reset_index(drop=True)
    return df.reset_index(drop=True)


def _write_dataframe(df: pd.DataFrame, target_path: Path) -> None:
    if target_path.suffix.lower() == ".csv":
        df.to_csv(target_path, index=False, encoding="utf-8-sig")
        return

    with pd.ExcelWriter(target_path, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Leads_B2B")
        ws = writer.sheets["Leads_B2B"]
        ws.freeze_panes = "A2"
        for idx, col in enumerate(df.columns, start=1):
            max_len = max([len(str(col))] + [len(str(val)) for val in df[col].head(200)])
            ws.column_dimensions[get_column_letter(idx)].width = min(max(max_len + 3, 12), 48)


def export_leads(
    df: pd.DataFrame,
    output_path: Path,
    export_columns: tuple[str, ...],
) -> Path:
    """Normaliza colunas, ordena leads e exporta para CSV ou XLSX com fallback em PermissionError."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cols = [col for col in export_columns if col in df.columns]
    normalized = df[cols].copy()

    text_cols = (
        "company_name",
        "razao_social",
        "cnae",
        "category",
        "city",
        "state",
        "full_address",
        "site_health",
        "site_details",
        "phone",
        "whatsapp",
        "cnpj",
        "first_name",
        "last_name",
        "title",
        "scraped_emails",
        "social_url",
        "facebook_url",
        "place_id",
    )
    for text_col in text_cols:
        if text_col in normalized.columns:
            normalized[text_col] = normalized[text_col].fillna("").astype(str).str.strip()

    normalized = _sort_leads(normalized)

    final_path = output_path
    try:
        _write_dataframe(normalized, final_path)
    except PermissionError:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        final_path = output_path.with_name(f"{output_path.stem}_{stamp}{output_path.suffix}")
        logger.warning(
            "Arquivo '%s' está em uso/bloqueado. Salvando em: %s",
            output_path,
            final_path,
        )
        _write_dataframe(normalized, final_path)

    logger.info("Arquivo exportado com %d leads em: %s", len(normalized), final_path)
    return final_path
