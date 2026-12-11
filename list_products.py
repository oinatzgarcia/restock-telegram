#!/usr/bin/env python3
"""Muestra la configuración y el estado de restock sin tocar la red."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import state
from check_stock import ConfigError, __version__, load_config

HEADERS = (
    "NOMBRE",
    "TALLA",
    "COLOR",
    "ESTADO",
    "ÚLT. COMP.",
    "PRECIO",
    "PENDIENTE",
    "ÚLTIMO ERROR",
)
WIDTHS = (38, 6, 16, 13, 20, 14, 9, 44)


def _format_timestamp(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "—"
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _one_line(value: Any) -> str:
    if value is None:
        return "—"
    text = " ".join(str(value).split())
    return text or "—"


def _fit(text: Any, width: int) -> str:
    value = _one_line(text)
    if len(value) > width:
        value = value[: max(0, width - 1)] + "…"
    return value.ljust(width)


def _row(cells: tuple[Any, ...]) -> str:
    return "  ".join(_fit(cell, width) for cell, width in zip(cells, WIDTHS))


def _print_table(rows: list[tuple[Any, ...]]) -> None:
    print(_row(HEADERS))
    print("  ".join("-" * width for width in WIDTHS))
    for row in rows:
        print(_row(row))


def _display_status(entry: dict[str, Any]) -> str:
    """Prioriza un bloqueo/error de la última comprobación sobre el estado."""

    last_check = entry.get("last_check_status")
    if last_check == "blocked":
        return "blocked"
    if last_check == "error":
        return "error"
    return entry.get("status") or "sin estado"


def _build_rows(
    products: list[Any],
    state_data: dict[str, Any],
) -> tuple[list[tuple[Any, ...]], dict[str, int]]:
    items = state_data.get("items")
    if not isinstance(items, dict):
        items = {}

    rows: list[tuple[Any, ...]] = []
    totals = {
        "with_state": 0,
        "in_stock": 0,
        "pending": 0,
        "errors": 0,
        "blocked": 0,
        "check_errors": 0,
    }

    for product in products:
        key = state.state_key(product.url, product.size, product.color)
        entry = items.get(key)
        if not isinstance(entry, dict):
            entry = {}
        else:
            totals["with_state"] += 1

        status = _display_status(entry)
        pending = bool(entry.get("notification_pending"))
        last_error = entry.get("last_error")

        if status == "in_stock":
            totals["in_stock"] += 1
        if status == "blocked":
            totals["blocked"] += 1
        elif status == "error":
            totals["check_errors"] += 1
        if pending:
            totals["pending"] += 1
        if last_error:
            totals["errors"] += 1

        rows.append(
            (
                product.name,
                product.size,
                product.color or "—",
                status,
                _format_timestamp(entry.get("last_checked_at")),
                entry.get("last_price") or "—",
                "sí" if pending else "no",
                last_error or "—",
            )
        )

    return rows, totals


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Muestra los productos configurados y el estado guardado, sin "
            "hacer peticiones de red."
        )
    )
    parser.add_argument(
        "--config",
        default="config.json",
        metavar="PATH",
        help="Ruta de config.json (por defecto: config.json)",
    )
    parser.add_argument(
        "--state",
        default="state.json",
        metavar="PATH",
        help="Ruta del estado persistente (por defecto: state.json)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    state_path = Path(args.state)

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        return 1

    try:
        state_data = state.load_state(state_path)
    except state.StateError as exc:
        print(f"Estado no válido: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"No se pudo leer el estado {state_path}: {exc}", file=sys.stderr)
        return 1

    rows, totals = _build_rows(config.products, state_data)

    if not rows:
        print("No hay productos habilitados en la configuración.")
    else:
        _print_table(rows)

    print()
    print(f"Total configurado: {len(rows)}")
    print(
        f"Con estado: {totals['with_state']} | "
        f"Sin estado: {len(rows) - totals['with_state']}"
    )
    print(
        f"En stock: {totals['in_stock']} | "
        f"Avisos pendientes: {totals['pending']} | "
        f"Con último error: {totals['errors']}"
    )
    print(
        f"Bloqueados: {totals['blocked']} | "
        f"Última comprobación con error: {totals['check_errors']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
