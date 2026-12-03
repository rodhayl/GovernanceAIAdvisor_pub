"""Adaptador de reloj. El dominio recibe el instante; nunca lo consulta él mismo.

Tener el reloj como puerto es lo que permite probar fin de mes, DST y ventanas
vacías sin depender del día en que se ejecuten las pruebas.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os

from governance_ai.core.i18n import t_default

class SystemClock:
    def now(self) -> datetime:
        fixed_time = os.environ.get("GOVAI_FIXED_TIME")
        if fixed_time is not None:
            try:
                moment = datetime.fromisoformat(fixed_time.replace("Z", "+00:00"))
                if moment.tzinfo is None:
                    raise ValueError
                return moment.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                raise ValueError(t_default("clock.invalid_fixed_time")) from None
        return datetime.now(timezone.utc)


class FrozenClock:
    """Reloj fijo para pruebas y para snapshots reproducibles."""

    def __init__(self, moment: datetime) -> None:
        if moment.tzinfo is None:
            raise ValueError("FrozenClock exige un instante con timezone")
        self._moment = moment

    def now(self) -> datetime:
        return self._moment


__all__ = ["FrozenClock", "SystemClock"]
