"""Modo Seguro (Anti-Ban): aquecimento gradual (warm-up), cooldown aleatório e janela comercial."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import random

WARMUP_PRESETS: dict[str, dict[str, int | str]] = {
    "iniciante_10": {"label": "Iniciante / Chip Novo (10/dia)", "daily_limit": 10},
    "crescimento_20": {"label": "Em Aquecimento (20/dia)", "daily_limit": 20},
    "aquecido_40": {"label": "Conta Aquecida (40/dia)", "daily_limit": 40},
}


@dataclass(slots=True)
class SafeModeConfig:
    """Parâmetros de proteção operacional para abordagem no WhatsApp."""

    warmup_level: str = "iniciante_10"
    custom_daily_limit: int | None = None
    business_hours_start: int = 8
    business_hours_end: int = 18
    allow_saturday: bool = True
    saturday_end_hour: int = 13
    allow_sunday: bool = False
    min_delay_seconds: int = 45
    max_delay_seconds: int = 120
    batch_cooldown_every: int = 10
    batch_cooldown_minutes: int = 10

    @property
    def daily_limit(self) -> int:
        if self.custom_daily_limit is not None and self.custom_daily_limit > 0:
            return self.custom_daily_limit
        preset = WARMUP_PRESETS.get(self.warmup_level, WARMUP_PRESETS["iniciante_10"])
        return int(preset["daily_limit"])


@dataclass(slots=True)
class SafeModeStatus:
    """Estado calculado das travas de proteção em um dado instante."""

    can_send: bool
    sent_today: int
    daily_limit: int
    remaining_today: int
    in_business_hours: bool
    cooldown_remaining_sec: int
    recommended_next_delay_sec: int
    warnings: list[str] = field(default_factory=list)


def is_within_business_hours(cfg: SafeModeConfig, now: datetime | None = None) -> tuple[bool, str | None]:
    """Verifica se o horário atual está dentro da janela comercial configurada."""
    current = now or datetime.now()
    weekday = current.weekday()  # 0=Seg ... 5=Sáb, 6=Dom
    hour = current.hour

    if weekday == 6 and not cfg.allow_sunday:
        return False, "Envios bloqueados aos domingos pelo Modo Seguro."

    if weekday == 5:
        if not cfg.allow_saturday:
            return False, "Envios bloqueados aos sábados pelo Modo Seguro."
        if not (cfg.business_hours_start <= hour < cfg.saturday_end_hour):
            return (
                False,
                f"Fora do horário comercial de sábado ({cfg.business_hours_start:02d}h às {cfg.saturday_end_hour:02d}h).",
            )
        return True, None

    if not (cfg.business_hours_start <= hour < cfg.business_hours_end):
        return (
            False,
            f"Fora do horário comercial ({cfg.business_hours_start:02d}h às {cfg.business_hours_end:02d}h).",
        )

    return True, None


def evaluate_safe_mode(
    sent_today: int,
    last_sent_at: datetime | None,
    cfg: SafeModeConfig | None = None,
    now: datetime | None = None,
    seed: int | None = None,
) -> SafeModeStatus:
    """Avalia todas as travas anti-ban (warm-up, janela comercial e cooldown) antes do envio."""
    config = cfg or SafeModeConfig()
    current = now or datetime.now()
    rng = random.Random(seed)

    daily_limit = config.daily_limit
    remaining = max(0, daily_limit - sent_today)
    warnings: list[str] = []

    if remaining <= 0:
        warnings.append(f"Limite diário de aquecimento atingido ({sent_today}/{daily_limit}). Retome amanhã.")

    in_hours, hours_msg = is_within_business_hours(config, now=current)
    if not in_hours and hours_msg:
        warnings.append(hours_msg)

    recommended_delay = rng.randint(
        min(config.min_delay_seconds, config.max_delay_seconds),
        max(config.min_delay_seconds, config.max_delay_seconds),
    )

    cooldown_remaining = 0
    if last_sent_at is not None and sent_today > 0:
        elapsed = max(0, int((current - last_sent_at).total_seconds()))
        required_wait = config.min_delay_seconds
        if config.batch_cooldown_every > 0 and sent_today % config.batch_cooldown_every == 0:
            required_wait = max(required_wait, config.batch_cooldown_minutes * 60)
            if elapsed < required_wait:
                cooldown_remaining = required_wait - elapsed
                warnings.append(
                    f"Pausa automática de bloco ({config.batch_cooldown_every} envios): aguarde {cooldown_remaining}s."
                )
        elif elapsed < required_wait:
            cooldown_remaining = required_wait - elapsed
            warnings.append(f"Cooldown entre envios ativo: aguarde {cooldown_remaining}s.")

    can_send = remaining > 0 and in_hours and cooldown_remaining == 0

    return SafeModeStatus(
        can_send=can_send,
        sent_today=sent_today,
        daily_limit=daily_limit,
        remaining_today=remaining,
        in_business_hours=in_hours,
        cooldown_remaining_sec=cooldown_remaining,
        recommended_next_delay_sec=recommended_delay,
        warnings=warnings,
    )
