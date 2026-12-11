"""Persistencia e idempotencia del estado de restock.

El estado es un único documento JSON con un mapa ``items`` indexado por
``state_key(url, size, color_hint)``. Cada item guarda el estado confirmado,
las confirmaciones pendientes y el progreso de los avisos de Telegram.

Este módulo no conoce Telegram, Zara ni la configuración: solo aplica
observaciones y serializa el resultado de forma atómica.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_VERSION = 1

# Estados de stock confirmables. ``blocked`` y ``error`` son resultados de la
# comprobación (``last_check_status``), nunca estados del producto.
STOCK_STATUSES = frozenset(
    {"in_stock", "out_of_stock", "coming_soon", "not_found", "unknown"}
)


class StateError(Exception):
    """El archivo de estado no existe, está corrupto o no se pudo guardar."""


@dataclass
class Transition:
    """Resultado de aplicar una observación a un item de estado."""

    confirmed: bool
    changed: bool
    old_status: str | None
    new_status: str
    notify: bool


def _isoformat_utc(value: datetime) -> str:
    """Serializa un datetime como ISO 8601 UTC con sufijo ``Z``."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> datetime | None:
    """Parsea un timestamp ISO 8601 (``Z`` o ``+00:00``); inválido -> None."""

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def state_key(url: str, size: str, color_hint: str | None = None) -> str:
    """Clave estable de un objetivo producto/talla/color.

    La URL se conserva exactamente como se configuró; talla y color se
    normalizan con ``strip`` y ``casefold`` para que ``" M "`` y ``"m"``
    compartan estado.
    """

    size_part = "" if size is None else str(size)
    color_part = "" if color_hint is None else str(color_hint)
    return (
        f"{url}|{size_part.strip().casefold()}|{color_part.strip().casefold()}"
    )


def new_state() -> dict[str, Any]:
    """Devuelve un documento de estado vacío y válido."""

    return {
        "version": STATE_VERSION,
        "updated_at": _isoformat_utc(datetime.now(timezone.utc)),
        "items": {},
    }


def load_state(path: str | Path) -> dict[str, Any]:
    """Carga el estado desde disco.

    Un archivo inexistente devuelve ``new_state()``. Un JSON inválido, una
    versión desconocida o una forma incorrecta levantan ``StateError``. Los
    errores de E/S se propagan como ``OSError`` para que el llamador pueda
    distinguir "corrupto" de "ilegible".
    """

    state_path = Path(path)
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return new_state()
    except UnicodeDecodeError as exc:
        raise StateError(
            f"El estado {state_path} no es UTF-8 válido: {exc}"
        ) from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError(
            f"El estado {state_path} no es JSON válido "
            f"(línea {exc.lineno}, columna {exc.colno}): {exc.msg}"
        ) from exc

    if not isinstance(data, dict):
        raise StateError(
            f"El estado {state_path} debe ser un objeto JSON, no "
            f"{type(data).__name__}"
        )

    version = data.get("version")
    if version != STATE_VERSION:
        raise StateError(
            f"Versión de estado no compatible en {state_path}: "
            f"{version!r} (se esperaba {STATE_VERSION})"
        )

    items = data.get("items")
    if not isinstance(items, dict):
        raise StateError(
            f"El estado {state_path} no contiene un objeto 'items' válido"
        )

    for key, item in items.items():
        if not isinstance(item, dict):
            raise StateError(
                f"El item de estado {key!r} en {state_path} no es un objeto JSON"
            )

    return data


def save_state(path: str | Path, state: dict[str, Any]) -> None:
    """Guarda el estado de forma atómica.

    Escribe un temporal en el mismo directorio, fuerza su escritura a disco y
    lo mueve con ``os.replace``. Así un fallo a mitad de escritura nunca deja
    un ``state.json`` truncado.
    """

    state_path = Path(path)
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(
            f"No se pudo crear el directorio de {state_path}: {exc}"
        ) from exc

    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{state_path.name}.",
            suffix=".tmp",
            dir=str(state_path.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, state_path)
        tmp_name = None
    except (OSError, TypeError, ValueError) as exc:
        raise StateError(
            f"No se pudo guardar el estado en {state_path}: {exc}"
        ) from exc
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def cooldown_elapsed(
    last_notified_at: str | None,
    cooldown_seconds: int,
    now: datetime,
) -> bool:
    """Indica si ya pasó el cooldown desde el último aviso.

    Un timestamp ausente o inválido se considera "sin cooldown" (True), igual
    que un cooldown de cero o negativo.
    """

    last = _parse_timestamp(last_notified_at)
    if last is None:
        return True

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    try:
        cooldown = max(0.0, float(cooldown_seconds))
    except (TypeError, ValueError):
        cooldown = 0.0

    return (now - last).total_seconds() >= cooldown


def _ensure_item_shape(item: dict[str, Any]) -> None:
    item.setdefault("status", None)
    item.setdefault("last_check_status", None)
    item.setdefault("pending_status", None)
    item.setdefault("pending_count", 0)
    item.setdefault("last_checked_at", None)
    item.setdefault("last_changed_at", None)
    item.setdefault("last_price", None)
    item.setdefault("last_notified_at", None)
    item.setdefault("resolved_color", None)
    item.setdefault("last_error", None)
    item.setdefault("last_error_at", None)
    item.setdefault("last_error_notified_at", None)
    item.setdefault("notification_pending", False)
    if not isinstance(item.get("notified_chat_ids"), list):
        item["notified_chat_ids"] = []
    item["notification_pending"] = bool(item.get("notification_pending"))


def apply_observation(
    item: dict,
    observed_status: str,
    *,
    required_confirmations: int,
    cooldown_seconds: int,
    notify_when_first_seen: bool,
    now: datetime,
) -> Transition:
    """Aplica una observación y muta ``item`` con el nuevo estado.

    Las confirmaciones son consecutivas por estado observado: un estado
    distinto reinicia el contador a 1. Solo al alcanzar
    ``required_confirmations`` se actualiza ``status``. Los avisos solo se
    generan para una transición confirmada ``out_of_stock``/``unknown`` ->
    ``in_stock``; la primera observación de la vida del item también puede
    avisar si ``notify_when_first_seen`` es verdadero, pero nunca se salta el
    número de confirmaciones.
    """

    if not isinstance(item, dict):
        raise TypeError("item debe ser un dict")

    if observed_status not in STOCK_STATUSES:
        raise ValueError(
            f"observed_status no es un estado de stock válido: "
            f"{observed_status!r}"
        )

    _ensure_item_shape(item)

    try:
        required = max(1, int(required_confirmations))
    except (TypeError, ValueError):
        required = 1
    try:
        cooldown = max(0, int(cooldown_seconds))
    except (TypeError, ValueError):
        cooldown = 0

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    checked_at = _isoformat_utc(now)
    item["last_checked_at"] = checked_at

    current_status = item.get("status") or None
    observed = observed_status

    # La observación coincide con el estado ya confirmado: no hay transición.
    # Se cancela cualquier confirmación pendiente de otro estado.
    if current_status == observed:
        item["pending_status"] = None
        item["pending_count"] = 0
        return Transition(
            confirmed=True,
            changed=False,
            old_status=current_status,
            new_status=observed,
            notify=False,
        )

    pending_status = item.get("pending_status")
    pending_count = _coerce_count(item.get("pending_count"))
    if pending_status == observed and pending_count > 0:
        pending_count += 1
    else:
        pending_count = 1

    item["pending_status"] = observed
    item["pending_count"] = pending_count

    if pending_count < required:
        return Transition(
            confirmed=False,
            changed=False,
            old_status=current_status,
            new_status=observed,
            notify=False,
        )

    # Confirmación: la observación se convierte en el estado del item.
    item["status"] = observed
    item["pending_status"] = None
    item["pending_count"] = 0
    item["last_changed_at"] = checked_at

    is_restock = current_status in ("out_of_stock", "unknown") and observed == "in_stock"
    is_first_seen = (
        current_status is None
        and observed == "in_stock"
        and bool(notify_when_first_seen)
    )
    notify = (is_restock or is_first_seen) and cooldown_elapsed(
        item.get("last_notified_at"), cooldown, now
    )

    if notify:
        # Un aviso nuevo invalida los envíos parciales del aviso anterior.
        item["notification_pending"] = True
        item["notified_chat_ids"] = []

    return Transition(
        confirmed=True,
        changed=True,
        old_status=current_status,
        new_status=observed,
        notify=notify,
    )
