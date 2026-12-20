#!/usr/bin/env python3
"""Merge SmartThings App statistics into the legacy Family Hub statistic IDs.

Run with Home Assistant stopped. Dry-run by default.

    python3 merge_statistics.py --db /config/home-assistant_v2.db
    python3 merge_statistics.py --db /config/home-assistant_v2.db --apply

The script:
  * merges recorder statistics / statistics_short_term rows from the new
    statistic_id into the old statistic_id;
  * rescales Wh<->kWh if needed and aligns the cumulative energy sum;
  * optionally merges the states metadata (short-term history);
  * renames the new entity_registry entity_id to the old one so HA keeps
    writing to the merged statistic_id after restart.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

# old statistic_id / entity_id -> suffix of unique_id of the new smartthings_app entity
MAPPINGS: tuple[dict[str, str], ...] = (
    {
        "name": "energy",
        "old_entity_id": "sensor.family_hub_energia",
        "unique_suffix": "_energy",
        "device_class": "energy",
    },
    {
        "name": "power",
        "old_entity_id": "sensor.family_hub_potenza_corretto",
        "unique_suffix": "_power",
        "device_class": "power",
    },
    {
        "name": "water_filter",
        "old_entity_id": "sensor.family_hub_utilizzo_del_filtro_dell_acqua",
        "unique_suffix": "_water_filter_usage",
        "device_class": None,
    },
)

SCALE_COLUMNS = ("state", "sum", "mean", "min", "max")


def unit_scale(from_unit: str | None, to_unit: str | None) -> float:
    if from_unit == to_unit:
        return 1.0
    if from_unit == "Wh" and to_unit == "kWh":
        return 0.001
    if from_unit == "kWh" and to_unit == "Wh":
        return 1000.0
    raise SystemExit(f"Unsupported unit conversion: {from_unit!r} -> {to_unit!r}")


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def load_registry(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_mappings(registry: dict[str, Any], device_id: str | None) -> list[dict[str, Any]]:
    entities = registry["data"]["entities"]
    app_entities = [e for e in entities if e.get("platform") == "smartthings_app"]
    if device_id:
        app_entities = [
            e for e in app_entities if str(e.get("unique_id", "")).startswith(device_id + "_")
        ]
    if not app_entities:
        raise SystemExit("No smartthings_app entities found in core.entity_registry")

    resolved: list[dict[str, Any]] = []
    for mapping in MAPPINGS:
        suffix = mapping["unique_suffix"]
        candidates = [
            e for e in app_entities if str(e.get("unique_id", "")).endswith(suffix)
        ]
        if len(candidates) != 1:
            raise SystemExit(
                f"Expected exactly one entity with unique_id ending {suffix!r}, "
                f"found {len(candidates)}: "
                + ", ".join(f"{e.get('entity_id')} ({e.get('unique_id')})" for e in candidates)
            )
        item = dict(mapping)
        item["registry_entry"] = candidates[0]
        item["new_entity_id"] = candidates[0]["entity_id"]
        item["new_unique_id"] = candidates[0]["unique_id"]
        resolved.append(item)
    return resolved


def inspect_series(conn: sqlite3.Connection, statistic_id: str) -> dict[str, Any] | None:
    meta_cols = table_columns(conn, "statistics_meta")
    columns = ["id", "statistic_id", "unit_of_measurement", "has_sum"]
    if "unit_class" in meta_cols:
        columns.append("unit_class")
    if "mean_type" in meta_cols:
        columns.append("mean_type")
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM statistics_meta WHERE statistic_id = ?",
        (statistic_id,),
    ).fetchone()
    if row is None:
        return None
    info: dict[str, Any] = dict(zip(columns, row))
    info["tables"] = {}
    for table in ("statistics", "statistics_short_term"):
        count = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE metadata_id = ?", (info["id"],)
        ).fetchone()[0]
        bounds = conn.execute(
            f"SELECT MIN(start_ts), MAX(start_ts) FROM {table} WHERE metadata_id = ?",
            (info["id"],),
        ).fetchone()
        info["tables"][table] = {"count": count, "min_start_ts": bounds[0], "max_start_ts": bounds[1]}
    return info


def fetch_boundary(conn: sqlite3.Connection, metadata_id: int, table_order: tuple[str, ...], reverse: bool) -> sqlite3.Row | None:
    table = next(
        (
            t
            for t in table_order
            if conn.execute(
                f"SELECT 1 FROM {t} WHERE metadata_id = ? LIMIT 1", (metadata_id,)
            ).fetchone()
        ),
        None,
    )
    if table is None:
        return None
    direction = "DESC" if reverse else "ASC"
    return conn.execute(
        f"SELECT id, start_ts, state, sum FROM {table} "
        f"WHERE metadata_id = ? ORDER BY start_ts {direction} LIMIT 1",
        (metadata_id,),
    ).fetchone()


def scale_rows(
    conn: sqlite3.Connection,
    table: str,
    metadata_id: int,
    factor: float,
    columns: set[str],
) -> int:
    if factor == 1.0:
        return 0
    cols = [c for c in SCALE_COLUMNS if c in columns]
    if not cols:
        return 0
    set_sql = ", ".join(f"{c} = CASE WHEN {c} IS NULL THEN NULL ELSE {c} * ? END" for c in cols)
    params = [factor] * len(cols) + [metadata_id]
    cur = conn.execute(f"UPDATE {table} SET {set_sql} WHERE metadata_id = ?", params)
    return cur.rowcount


def merge_table(
    conn: sqlite3.Connection,
    table: str,
    old_meta_id: int,
    new_meta_id: int,
    columns: set[str],
    scale_new: float,
    sum_offset: float,
) -> tuple[int, int]:
    """Move rows from new_meta_id to old_meta_id. Returns (moved, replaced)."""
    rows = conn.execute(
        f"SELECT id, start_ts, mean, min, max, state, sum FROM {table} "
        "WHERE metadata_id = ? ORDER BY start_ts ASC",
        (new_meta_id,),
    ).fetchall()
    if not rows:
        return 0, 0

    new_starts = [r[1] for r in rows]
    placeholders = ",".join("?" for _ in new_starts)
    replaced = conn.execute(
        f"DELETE FROM {table} WHERE metadata_id = ? AND start_ts IN ({placeholders})",
        [old_meta_id, *new_starts],
    ).rowcount

    for row_id, _start_ts, mean, minimum, maximum, state, total in rows:
        def scaled(value):
            if value is None:
                return None
            value = value * scale_new
            return value

        new_state = scaled(state)
        new_sum = None if total is None else total * scale_new + sum_offset
        conn.execute(
            f"UPDATE {table} SET metadata_id = ?, mean = ?, min = ?, max = ?, state = ?, sum = ? "
            "WHERE id = ?",
            (old_meta_id, scaled(mean), scaled(minimum), scaled(maximum), new_state, new_sum, row_id),
        )
    return len(rows), replaced


def merge_db(
    conn: sqlite3.Connection,
    mappings: list[dict[str, Any]],
    include_gap_delta: bool,
) -> None:
    db_cols = {t: table_columns(conn, t) for t in ("statistics", "statistics_short_term", "statistics_meta")}
    for table in ("statistics", "statistics_short_term"):
        required = {"id", "metadata_id", "start_ts", "mean", "min", "max", "state", "sum"}
        missing = required - db_cols[table]
        if missing:
            raise SystemExit(f"Unexpected recorder schema: {table} missing {sorted(missing)}")

    for mapping in mappings:
        old_id = mapping["old_entity_id"]
        new_id = mapping["new_entity_id"]
        old_meta = inspect_series(conn, old_id)
        new_meta = inspect_series(conn, new_id)

        print(f"\n=== {mapping['name']}: {new_id} -> {old_id}")
        if old_id == new_id:
            print("  SKIP: already merged (new and old statistic_id are the same)")
            continue
        if old_meta is None and new_meta is None:
            print("  SKIP: neither statistic_id exists")
            continue
        if new_meta is None:
            print("  SKIP: new statistic_id has no statistics metadata")
            continue
        if old_meta is not None and old_meta["id"] == new_meta["id"]:
            print("  SKIP: new and old statistic_id point to the same metadata")
            continue
        if old_meta is None:
            print("  Old metadata missing: renaming new metadata to the old statistic_id")
            conn.execute(
                "UPDATE statistics_meta SET statistic_id = ? WHERE id = ?",
                (old_id, new_meta["id"]),
            )
            continue

        old_unit = old_meta["unit_of_measurement"]
        new_unit = new_meta["unit_of_measurement"]
        target_unit = "kWh" if mapping.get("device_class") == "energy" else old_unit
        if mapping.get("device_class") == "energy" and target_unit not in ("kWh", "Wh"):
            raise SystemExit(f"{old_id}: unsupported old energy unit {old_unit!r}")
        if mapping.get("device_class") != "energy" and old_unit != new_unit:
            raise SystemExit(
                f"{old_id}: unit mismatch old={old_unit!r} new={new_unit!r}; refusing to merge"
            )

        old_scale = unit_scale(old_unit, target_unit)
        new_scale = unit_scale(new_unit, target_unit)
        print(f"  old unit={old_unit!r} new unit={new_unit!r} target={target_unit!r}")
        print(
            f"  old rows: statistics={old_meta['tables']['statistics']['count']} "
            f"short_term={old_meta['tables']['statistics_short_term']['count']}"
        )
        print(
            f"  new rows: statistics={new_meta['tables']['statistics']['count']} "
            f"short_term={new_meta['tables']['statistics_short_term']['count']}"
        )

        # Scale the old series if its stored unit differs from the target unit.
        for table in ("statistics", "statistics_short_term"):
            changed = scale_rows(conn, table, old_meta["id"], old_scale, db_cols[table])
            if changed:
                print(f"  scaled {changed} old rows in {table} by {old_scale}")

        # Continuity of cumulative sum (energy).  Start from the last old
        # short-term row when available, because that is what the recorder
        # uses to continue compiling a total_increasing sensor.
        # Old rows were scaled above, so old_last is already in target units.
        old_last = fetch_boundary(
            conn, old_meta["id"], ("statistics_short_term", "statistics"), reverse=True
        )
        new_first = fetch_boundary(
            conn, new_meta["id"], ("statistics_short_term", "statistics"), reverse=False
        )

        sum_offset = 0.0
        if old_last is not None and new_first is not None:
            old_state = old_last["state"]
            old_sum = old_last["sum"]
            new_state = None if new_first["state"] is None else new_first["state"] * new_scale
            new_sum = None if new_first["sum"] is None else new_first["sum"] * new_scale
            print(
                f"  boundary: old(last state={old_state} sum={old_sum}) "
                f"new(first state={new_state} sum={new_sum})"
            )
            if old_sum is not None and new_sum is not None and new_state is not None:
                gap_delta = 0.0
                if old_state is not None:
                    raw_gap = new_state - old_state
                    if include_gap_delta:
                        if raw_gap >= 0:
                            gap_delta = raw_gap
                        else:
                            print(
                                f"  WARNING: new state ({new_state}) < old state ({old_state}); "
                                "treating the gap as a meter reset (gap delta = 0)"
                            )
                    print(f"  gap delta added to sum: {gap_delta}")
                sum_offset = old_sum + gap_delta - new_sum
                print(f"  sum offset for new rows: {sum_offset}")

        moved_total = 0
        replaced_total = 0
        for table in ("statistics", "statistics_short_term"):
            moved, replaced = merge_table(
                conn,
                table,
                old_meta["id"],
                new_meta["id"],
                db_cols[table],
                new_scale,
                sum_offset,
            )
            moved_total += moved
            replaced_total += replaced
            print(f"  {table}: moved={moved} replaced_overlaps={replaced}")

        # Make sure the old metadata advertises the target unit.
        if mapping.get("device_class") == "energy":
            updates = ["unit_of_measurement = ?"]
            params: list[Any] = [target_unit]
            if "unit_class" in db_cols["statistics_meta"]:
                updates.append("unit_class = ?")
                params.append("energy")
            if "has_sum" in db_cols["statistics_meta"]:
                updates.append("has_sum = ?")
                params.append(1)
            params.append(old_meta["id"])
            conn.execute(
                f"UPDATE statistics_meta SET {', '.join(updates)} WHERE id = ?", params
            )

        remaining = 0
        for table in ("statistics", "statistics_short_term"):
            remaining += conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE metadata_id = ?", (new_meta["id"],)
            ).fetchone()[0]
        if remaining:
            raise SystemExit(f"{old_id}: {remaining} rows were not moved; rolling back")
        conn.execute("DELETE FROM statistics_meta WHERE id = ?", (new_meta["id"],))
        print(f"  deleted new metadata id={new_meta['id']} ({moved_total} rows moved)")


def merge_states(conn: sqlite3.Connection, mappings: list[dict[str, Any]]) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "states" not in tables or "states_meta" not in tables:
        return
    states_cols = table_columns(conn, "states")
    for mapping in mappings:
        old_id = mapping["old_entity_id"]
        new_id = mapping["new_entity_id"]
        if old_id == new_id:
            continue
        old_meta = conn.execute(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?", (old_id,)
        ).fetchone()
        new_meta = conn.execute(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?", (new_id,)
        ).fetchone()
        if new_meta is None:
            continue
        if old_meta is not None and old_meta[0] == new_meta[0]:
            continue
        if old_meta is None:
            if "entity_id" in states_cols:
                conn.execute(
                    "UPDATE states SET entity_id = ? WHERE metadata_id = ? AND entity_id = ?",
                    (old_id, new_meta[0], new_id),
                )
            conn.execute(
                "UPDATE states_meta SET entity_id = ? WHERE metadata_id = ?",
                (old_id, new_meta[0]),
            )
            print(f"  states: renamed metadata {new_id} -> {old_id}")
            continue
        cur = conn.execute(
            "UPDATE states SET metadata_id = ? WHERE metadata_id = ?",
            (old_meta[0], new_meta[0]),
        )
        if "entity_id" in states_cols:
            conn.execute(
                "UPDATE states SET entity_id = ? WHERE metadata_id = ? AND entity_id = ?",
                (old_id, old_meta[0], new_id),
            )
        conn.execute("DELETE FROM states_meta WHERE metadata_id = ?", (new_meta[0],))
        print(f"  states: moved {cur.rowcount} history rows {new_id} -> {old_id}")


def check_registry_conflicts(
    registry: dict[str, Any], mappings: list[dict[str, Any]], drop_conflicts: bool
) -> None:
    entities = registry["data"]["entities"]
    for mapping in mappings:
        old_id = mapping["old_entity_id"]
        target = mapping["registry_entry"]
        conflicts = [
            e
            for e in entities
            if e.get("entity_id") == old_id
            and e.get("unique_id") != target.get("unique_id")
        ]
        if conflicts:
            if not drop_conflicts:
                details = ", ".join(
                    f"{e.get('entity_id')} (platform={e.get('platform')}, unique_id={e.get('unique_id')})"
                    for e in conflicts
                )
                raise SystemExit(
                    f"Entity registry already has {old_id} used by {details}. "
                    "Run with --drop-conflicting-registry-entries if these are stale entries "
                    "from the removed integration."
                )
            for conflict in conflicts:
                print(f"  registry: dropping conflicting entry {conflict.get('entity_id')} ({conflict.get('unique_id')})")
                entities.remove(conflict)


def rename_registry(registry: dict[str, Any], mappings: list[dict[str, Any]]) -> None:
    for mapping in mappings:
        entry = mapping["registry_entry"]
        if entry["entity_id"] != mapping["old_entity_id"]:
            print(f"  registry: {entry['entity_id']} -> {mapping['old_entity_id']}")
            entry["entity_id"] = mapping["old_entity_id"]
        # Drop a sensor-specific unit override that could force Wh again.
        options = entry.get("options") or {}
        if mapping.get("device_class") == "energy":
            if "sensor.private" in options:
                options.pop("sensor.private", None)
                print(f"  registry: removed sensor.private options for {mapping['old_entity_id']}")
            sensor_options = dict(options.get("sensor") or {})
            if sensor_options.get("unit_of_measurement") in ("Wh", "kWh"):
                sensor_options["unit_of_measurement"] = "kWh"
            if sensor_options:
                options["sensor"] = sensor_options
            if options:
                entry["options"] = options


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="/config/home-assistant_v2.db", help="recorder SQLite database")
    parser.add_argument(
        "--registry",
        default=None,
        help="path to core.entity_registry (default: <db dir>/.storage/core.entity_registry)",
    )
    parser.add_argument("--device-id", default=None, help="SmartThings device id, if several are configured")
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    parser.add_argument("--merge-states", action="store_true", help="also merge short-term states history")
    parser.add_argument(
        "--no-gap-delta",
        action="store_true",
        help="do not add (new_first_state - old_last_state) to the cumulative energy sum",
    )
    parser.add_argument(
        "--drop-conflicting-registry-entries",
        action="store_true",
        help="remove stale entity-registry entries using the old entity_id",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_file():
        raise SystemExit(f"Database not found: {db_path}")
    registry_path = (
        Path(args.registry)
        if args.registry
        else db_path.resolve().parent / ".storage" / "core.entity_registry"
    )
    if not registry_path.is_file():
        raise SystemExit(f"Entity registry not found: {registry_path}")

    registry = load_registry(registry_path)
    mappings = resolve_mappings(registry, args.device_id)
    print("Resolved mappings:")
    for m in mappings:
        print(
            f"  {m['name']}: {m['new_entity_id']} (unique_id={m['new_unique_id']}) -> {m['old_entity_id']}"
        )
    check_registry_conflicts(registry, mappings, args.drop_conflicting_registry_entries)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        print("\nCurrent statistics metadata:")
        for m in mappings:
            for label, sid in (("old", m["old_entity_id"]), ("new", m["new_entity_id"])):
                info = inspect_series(conn, sid)
                if info is None:
                    print(f"  {m['name']} {label}: {sid}: (no metadata)")
                else:
                    print(
                        f"  {m['name']} {label}: {sid}: id={info['id']} unit={info['unit_of_measurement']!r} "
                        f"has_sum={info.get('has_sum')} rows={info['tables']}"
                    )

        if not args.apply:
            print("\nDRY RUN: no changes written. Use --apply to merge.")
            return 0

        stamp = time.strftime("%Y%m%d-%H%M%S")
        db_backup = db_path.with_name(db_path.name + f".bak-{stamp}")
        registry_backup = registry_path.with_name(registry_path.name + f".bak-{stamp}")
        shutil.copy2(registry_path, registry_backup)
        backup_conn = sqlite3.connect(str(db_backup))
        try:
            conn.backup(backup_conn)
        finally:
            backup_conn.close()
        print(f"\nBackups:\n  {db_backup}\n  {registry_backup}")

        conn.execute("BEGIN IMMEDIATE")
        try:
            merge_db(conn, mappings, include_gap_delta=not args.no_gap_delta)
            if args.merge_states:
                print("\nMerging short-term states history...")
                merge_states(conn, mappings)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        print("\nDatabase merge committed.")
    finally:
        conn.close()

    rename_registry(registry, mappings)
    tmp_path = registry_path.with_suffix(registry_path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(registry, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp_path.replace(registry_path)
    print(f"Entity registry updated: {registry_path}")
    print("\nStart Home Assistant and verify the statistics page.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
