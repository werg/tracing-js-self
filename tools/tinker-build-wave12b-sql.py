#!/usr/bin/env python3
"""Wave 12B Track B Builder — Hard Realistic Multi-Table SQL Edge Cases & Large On-Demand DBs.

Generates 102 verified SQL tasks across 17 brand-new realistic 6-10-table database schemas
(51 counterfactual causal pairs, 100% outcome-divergent):
  - Bucket 1 (Hard Window Frames & Multi-Window CTEs): 36 tasks across 6 schemas (6-7 tables each, 18 pairs)
    Covers ROWS vs RANGE (with ties), GROUPS BETWEEN, EXCLUDE CURRENT ROW/GROUP/TIES,
    FIRST_VALUE/LAST_VALUE/NTH_VALUE frame traps, multiple named WINDOW clauses,
    NULLS FIRST/LAST, FILTER (WHERE ...), NOT IN NULL 3VL traps, LEFT JOIN ON vs WHERE.
  - Bucket 2 (Hard Stateful DML, UPSERT, Triggers, FKs & Rollbacks): 36 tasks across 6 schemas (6-7 tables each, 18 pairs)
    Covers ON CONFLICT(...) DO UPDATE SET ... WHERE ... (excluded.*) vs DO NOTHING,
    UPSERT + DELETE + RETURNING, FOREIGN KEY ON DELETE CASCADE/SET NULL/RESTRICT,
    BEFORE/AFTER triggers calling RAISE(ABORT, ...), CHECK & partial UNIQUE index violations
    with both full transaction rollback and SAVEPOINT/ROLLBACK TO/RELEASE partial rollback.
  - Bucket 3 (Large On-Demand Multi-Table DB Planning): 30 tasks across 5 schemas (8-10 tables each,
    150-600 rows per table, 15 pairs)
    Every task runs sqlMode="ondemand" with batched parallel db.table_stats / db.index_lookup /
    db.scan_table turns grounded in EXPLAIN QUERY PLAN (no db.explain_hint).

Can be run standalone (to test Track B directly) or imported by tools/tinker-build-wave12b.py.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)


def _mk_task(
    *,
    tid: str,
    family: str,
    schema: str,
    tables: dict[str, dict[str, Any]],
    query: str,
    bucket: str,
    pair_id: str,
    features: list[str],
    tier: int,
    sql_mode: str = "inline",
    world_mode: str = "readonly",
    ordered: bool | None = None,
    teacher_batches: list[list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": tid,
        "family": family,
        "language": "sql",
        "sqlMode": sql_mode,
        "worldMode": world_mode,
        "schema": schema,
        "initialTables": tables,
        "query": query,
        "features": sorted(set(["sql", "wave12b", bucket, *features])),
        "tier": tier,
        "metadata": {
            "wave": "wave12b-oss-handover-sql",
            "track": "track-b-hard-sql",
            "bucket": bucket,
            "pairId": pair_id,
            "tableCount": len(tables),
        },
    }
    if ordered is not None:
        task["ordered"] = ordered
    if teacher_batches is not None:
        task["teacherToolBatches"] = teacher_batches
    return task


# ===========================================================================
# Bucket 1: Hard Window Frames, Ties, Exclusions & Multi-Window CTEs
# (6 brand-new 6-7 table schemas x 6 tasks = 36 tasks, 18 counterfactual pairs)
# ===========================================================================

def build_window_edge_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Schema 1: Geothermal Plant Operations (6 tables) ---
    s1 = (
        "CREATE TABLE geo_fields (id INTEGER PRIMARY KEY, code TEXT NOT NULL, region TEXT NOT NULL);\n"
        "CREATE TABLE geo_wells (id INTEGER PRIMARY KEY, field_id INTEGER NOT NULL REFERENCES geo_fields(id), name TEXT NOT NULL, depth_m INTEGER NOT NULL);\n"
        "CREATE TABLE geo_turbines (id INTEGER PRIMARY KEY, well_id INTEGER NOT NULL REFERENCES geo_wells(id), rated_mw INTEGER NOT NULL, status TEXT NOT NULL);\n"
        "CREATE TABLE steam_readings (id INTEGER PRIMARY KEY, turbine_id INTEGER NOT NULL REFERENCES geo_turbines(id), hour_slot INTEGER NOT NULL, output_mw INTEGER NOT NULL, pressure_bar INTEGER);\n"
        "CREATE TABLE maint_events (id INTEGER PRIMARY KEY, turbine_id INTEGER NOT NULL REFERENCES geo_turbines(id), hour_slot INTEGER NOT NULL, kind TEXT NOT NULL);\n"
        "CREATE TABLE grid_dispatch (id INTEGER PRIMARY KEY, field_id INTEGER NOT NULL REFERENCES geo_fields(id), hour_slot INTEGER NOT NULL, target_mw INTEGER NOT NULL);"
    )
    t1 = {
        "geo_fields": {"columns": ["id", "code", "region"], "rows": [[1, "GF-NORTH", "iceland"], [2, "GF-RIFT", "kenya"]]},
        "geo_wells": {"columns": ["id", "field_id", "name", "depth_m"], "rows": [[10, 1, "W-Alpha", 2100], [11, 1, "W-Beta", 2400], [20, 2, "W-Kibo", 1900]]},
        "geo_turbines": {"columns": ["id", "well_id", "rated_mw", "status"], "rows": [[100, 10, 45, "online"], [101, 11, 50, "online"], [200, 20, 40, "online"]]},
        # Deliberate tied hour_slot values (hour_slot=10 twice, hour_slot=20 twice) to separate ROWS / RANGE / GROUPS!
        "steam_readings": {"columns": ["id", "turbine_id", "hour_slot", "output_mw", "pressure_bar"], "rows": [
            [1, 100, 10, 18, 120],
            [2, 100, 10, 22, 125],
            [3, 100, 12, 30, 130],
            [4, 100, 20, 15, 110],
            [5, 100, 20, 25, 115],
            [6, 101, 10, 40, 140],
            [7, 101, 15, 35, 135],
            [8, 101, 15, 45, 145],
            [9, 200, 10, 28, None],
            [10, 200, 10, 12, 105],
        ]},
        "maint_events": {"columns": ["id", "turbine_id", "hour_slot", "kind"], "rows": [[1, 100, 12, "valve_flush"], [2, 101, 15, "sensor_zero"]]},
        "grid_dispatch": {"columns": ["id", "field_id", "hour_slot", "target_mw"], "rows": [[1, 1, 10, 75], [2, 1, 20, 80], [3, 2, 10, 35]]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-geo-rows-vs-range-a", family="wave12b-sql-win-geothermal", schema=s1, tables=t1,
            query=(
                "SELECT r.id, w.name, r.hour_slot, r.output_mw, "
                "SUM(r.output_mw) OVER (PARTITION BY r.turbine_id ORDER BY r.hour_slot ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_mw "
                "FROM steam_readings r JOIN geo_turbines t ON t.id = r.turbine_id JOIN geo_wells w ON w.id = t.well_id "
                "ORDER BY r.turbine_id, r.hour_slot, r.id;"
            ),
            bucket="window-edge", pair_id="w12b-geo-rows-range", features=["window-rows", "ties"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-geo-rows-vs-range-b", family="wave12b-sql-win-geothermal", schema=s1, tables=t1,
            query=(
                "SELECT r.id, w.name, r.hour_slot, r.output_mw, "
                "SUM(r.output_mw) OVER (PARTITION BY r.turbine_id ORDER BY r.hour_slot RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_mw "
                "FROM steam_readings r JOIN geo_turbines t ON t.id = r.turbine_id JOIN geo_wells w ON w.id = t.well_id "
                "ORDER BY r.turbine_id, r.hour_slot, r.id;"
            ),
            bucket="window-edge", pair_id="w12b-geo-rows-range", features=["window-range", "ties"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-geo-groups-vs-rows-a", family="wave12b-sql-win-geothermal", schema=s1, tables=t1,
            query=(
                "SELECT r.id, r.turbine_id, r.hour_slot, r.output_mw, "
                "SUM(r.output_mw) OVER (PARTITION BY r.turbine_id ORDER BY r.hour_slot GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW) AS win_mw "
                "FROM steam_readings r ORDER BY r.turbine_id, r.hour_slot, r.id;"
            ),
            bucket="window-edge", pair_id="w12b-geo-groups-rows", features=["window-groups", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-geo-groups-vs-rows-b", family="wave12b-sql-win-geothermal", schema=s1, tables=t1,
            query=(
                "SELECT r.id, r.turbine_id, r.hour_slot, r.output_mw, "
                "SUM(r.output_mw) OVER (PARTITION BY r.turbine_id ORDER BY r.hour_slot ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS win_mw "
                "FROM steam_readings r ORDER BY r.turbine_id, r.hour_slot, r.id;"
            ),
            bucket="window-edge", pair_id="w12b-geo-groups-rows", features=["window-rows", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-geo-exclude-cur-vs-grp-a", family="wave12b-sql-win-geothermal", schema=s1, tables=t1,
            query=(
                "SELECT r.id, r.turbine_id, r.hour_slot, r.output_mw, "
                "COALESCE(SUM(r.output_mw) OVER (w RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE CURRENT ROW), 0) AS other_mw "
                "FROM steam_readings r "
                "WINDOW w AS (PARTITION BY r.turbine_id ORDER BY r.hour_slot) "
                "ORDER BY r.turbine_id, r.hour_slot, r.id;"
            ),
            bucket="window-edge", pair_id="w12b-geo-exclude", features=["window-exclude", "named-window"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-geo-exclude-cur-vs-grp-b", family="wave12b-sql-win-geothermal", schema=s1, tables=t1,
            query=(
                "SELECT r.id, r.turbine_id, r.hour_slot, r.output_mw, "
                "COALESCE(SUM(r.output_mw) OVER (w RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE GROUP), 0) AS other_mw "
                "FROM steam_readings r "
                "WINDOW w AS (PARTITION BY r.turbine_id ORDER BY r.hour_slot) "
                "ORDER BY r.turbine_id, r.hour_slot, r.id;"
            ),
            bucket="window-edge", pair_id="w12b-geo-exclude", features=["window-exclude", "named-window"], tier=5,
        ),
    ])

    # --- Schema 2: Seismic Sensor Network (6 tables) ---
    s2 = (
        "CREATE TABLE seismic_arrays (id INTEGER PRIMARY KEY, code TEXT NOT NULL, zone TEXT NOT NULL);\n"
        "CREATE TABLE stations (id INTEGER PRIMARY KEY, array_id INTEGER NOT NULL REFERENCES seismic_arrays(id), callsign TEXT NOT NULL, elev_m INTEGER NOT NULL);\n"
        "CREATE TABLE sensors (id INTEGER PRIMARY KEY, station_id INTEGER NOT NULL REFERENCES stations(id), axis TEXT NOT NULL, gain INTEGER NOT NULL);\n"
        "CREATE TABLE waveforms (id INTEGER PRIMARY KEY, sensor_id INTEGER NOT NULL REFERENCES sensors(id), epoch_s INTEGER NOT NULL, mag_tenths INTEGER NOT NULL, quality TEXT NOT NULL);\n"
        "CREATE TABLE alert_rules (id INTEGER PRIMARY KEY, array_id INTEGER NOT NULL REFERENCES seismic_arrays(id), min_mag INTEGER NOT NULL);\n"
        "CREATE TABLE cal_runs (id INTEGER PRIMARY KEY, sensor_id INTEGER NOT NULL REFERENCES sensors(id), drift_ppm INTEGER);"
    )
    t2 = {
        "seismic_arrays": {"columns": ["id", "code", "zone"], "rows": [[1, "SA-PAC", "cascadia"], [2, "SA-AND", "atacama"]]},
        "stations": {"columns": ["id", "array_id", "callsign", "elev_m"], "rows": [[10, 1, "ST-RAIN", 920], [20, 2, "ST-PUNA", 3100]]},
        "sensors": {"columns": ["id", "station_id", "axis", "gain"], "rows": [[1, 10, "Z", 4], [2, 10, "N", 4], [3, 20, "Z", 8]]},
        "waveforms": {"columns": ["id", "sensor_id", "epoch_s", "mag_tenths", "quality"], "rows": [
            [1, 1, 100, 21, "ok"],
            [2, 1, 103, 34, "ok"],
            [3, 1, 103, 29, "noisy"],
            [4, 1, 108, 42, "ok"],
            [5, 1, 120, 19, "ok"],
            [6, 2, 100, 15, "ok"],
            [7, 2, 104, 27, "ok"],
            [8, 2, 110, 31, "ok"],
            [9, 3, 100, 38, "ok"],
            [10, 3, 105, 44, "ok"],
            [11, 3, 105, 41, "ok"],
        ]},
        "alert_rules": {"columns": ["id", "array_id", "min_mag"], "rows": [[1, 1, 30], [2, 2, 40]]},
        "cal_runs": {"columns": ["id", "sensor_id", "drift_ppm"], "rows": [[1, 1, 3], [2, 2, None], [3, 3, 5]]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-seis-lastval-default", family="wave12b-sql-win-seismic", schema=s2, tables=t2,
            query=(
                "SELECT w.id, s.axis, w.epoch_s, w.mag_tenths, "
                "FIRST_VALUE(w.mag_tenths) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s, w.id) AS first_m, "
                "LAST_VALUE(w.mag_tenths) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s, w.id) AS last_m "
                "FROM waveforms w JOIN sensors s ON s.id = w.sensor_id ORDER BY w.sensor_id, w.epoch_s, w.id;"
            ),
            bucket="window-edge", pair_id="w12b-seis-lastval-frame", features=["first-last-value", "default-frame-trap"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-seis-lastval-unbounded", family="wave12b-sql-win-seismic", schema=s2, tables=t2,
            query=(
                "SELECT w.id, s.axis, w.epoch_s, w.mag_tenths, "
                "FIRST_VALUE(w.mag_tenths) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s, w.id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS first_m, "
                "LAST_VALUE(w.mag_tenths) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s, w.id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS last_m "
                "FROM waveforms w JOIN sensors s ON s.id = w.sensor_id ORDER BY w.sensor_id, w.epoch_s, w.id;"
            ),
            bucket="window-edge", pair_id="w12b-seis-lastval-frame", features=["first-last-value", "window-rows"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-seis-nthval-default", family="wave12b-sql-win-seismic", schema=s2, tables=t2,
            query=(
                "SELECT w.id, w.sensor_id, w.epoch_s, w.mag_tenths, "
                "NTH_VALUE(w.mag_tenths, 2) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s, w.id) AS second_m "
                "FROM waveforms w ORDER BY w.sensor_id, w.epoch_s, w.id;"
            ),
            bucket="window-edge", pair_id="w12b-seis-nthval", features=["nth-value", "default-frame-trap"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-seis-nthval-full", family="wave12b-sql-win-seismic", schema=s2, tables=t2,
            query=(
                "SELECT w.id, w.sensor_id, w.epoch_s, w.mag_tenths, "
                "NTH_VALUE(w.mag_tenths, 2) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s, w.id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS second_m "
                "FROM waveforms w ORDER BY w.sensor_id, w.epoch_s, w.id;"
            ),
            bucket="window-edge", pair_id="w12b-seis-nthval", features=["nth-value", "window-rows"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-seis-range-offset", family="wave12b-sql-win-seismic", schema=s2, tables=t2,
            query=(
                "SELECT w.id, w.sensor_id, w.epoch_s, w.mag_tenths, "
                "SUM(w.mag_tenths) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s RANGE BETWEEN 5 PRECEDING AND 5 FOLLOWING) AS local_sum, "
                "COUNT(*) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s RANGE BETWEEN 5 PRECEDING AND 5 FOLLOWING) AS local_cnt "
                "FROM waveforms w ORDER BY w.sensor_id, w.epoch_s, w.id;"
            ),
            bucket="window-edge", pair_id="w12b-seis-offset", features=["window-range-offset", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-seis-rows-offset", family="wave12b-sql-win-seismic", schema=s2, tables=t2,
            query=(
                "SELECT w.id, w.sensor_id, w.epoch_s, w.mag_tenths, "
                "SUM(w.mag_tenths) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) AS local_sum, "
                "COUNT(*) OVER (PARTITION BY w.sensor_id ORDER BY w.epoch_s ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) AS local_cnt "
                "FROM waveforms w ORDER BY w.sensor_id, w.epoch_s, w.id;"
            ),
            bucket="window-edge", pair_id="w12b-seis-offset", features=["window-rows", "ties"], tier=5,
        ),
    ])

    # --- Schema 3: Freight Rail Corridor (7 tables) ---
    s3 = (
        "CREATE TABLE corridors (id INTEGER PRIMARY KEY, code TEXT NOT NULL);\n"
        "CREATE TABLE rail_yards (id INTEGER PRIMARY KEY, corridor_id INTEGER NOT NULL REFERENCES corridors(id), name TEXT NOT NULL);\n"
        "CREATE TABLE locomotives (id INTEGER PRIMARY KEY, model TEXT NOT NULL, hp INTEGER NOT NULL);\n"
        "CREATE TABLE consists (id INTEGER PRIMARY KEY, yard_id INTEGER NOT NULL REFERENCES rail_yards(id), loco_id INTEGER NOT NULL REFERENCES locomotives(id), priority INTEGER NOT NULL);\n"
        "CREATE TABLE waybills (id INTEGER PRIMARY KEY, consist_id INTEGER NOT NULL REFERENCES consists(id), commodity TEXT NOT NULL, tons INTEGER NOT NULL, tariff_band INTEGER NOT NULL);\n"
        "CREATE TABLE yard_delays (id INTEGER PRIMARY KEY, consist_id INTEGER NOT NULL REFERENCES consists(id), reason TEXT, delay_min INTEGER NOT NULL);\n"
        "CREATE TABLE blocked_commodities (commodity TEXT);"
    )
    t3_base = {
        "corridors": {"columns": ["id", "code"], "rows": [[1, "C-WEST"], [2, "C-GULF"]]},
        "rail_yards": {"columns": ["id", "corridor_id", "name"], "rows": [[10, 1, "Spokane"], [11, 1, "Tacoma"], [20, 2, "Galveston"]]},
        "locomotives": {"columns": ["id", "model", "hp"], "rows": [[1, "ES44AC", 4400], [2, "SD70M", 4000]]},
        "consists": {"columns": ["id", "yard_id", "loco_id", "priority"], "rows": [[101, 10, 1, 1], [102, 10, 2, 2], [103, 11, 1, 1], [201, 20, 2, 1]]},
        "waybills": {"columns": ["id", "consist_id", "commodity", "tons", "tariff_band"], "rows": [
            [1, 101, "grain", 80, 2],
            [2, 101, "lumber", 80, 2],
            [3, 101, "steel", 120, 3],
            [4, 102, "grain", 60, 1],
            [5, 102, "potash", 60, 2],
            [6, 103, "hazmat", 50, 3],
            [7, 201, "grain", 90, 2],
            [8, 201, "sulfur", 90, 2],
            [9, 201, "steel", 110, 3],
        ]},
        "yard_delays": {"columns": ["id", "consist_id", "reason", "delay_min"], "rows": [[1, 101, "signal", 25], [2, 103, "crew", 40]]},
        "blocked_commodities": {"columns": ["commodity"], "rows": [["hazmat"]]},
    }
    t3_null_block = {**t3_base, "blocked_commodities": {"columns": ["commodity"], "rows": [["hazmat"], [None]]}}
    tasks.extend([
        _mk_task(
            tid="w12b-sql-rail-multiwin-rows", family="wave12b-sql-win-freight-rail", schema=s3, tables=t3_base,
            query=(
                "SELECT wb.id, c.id AS consist_id, y.corridor_id, wb.tons, "
                "SUM(wb.tons) OVER w_consist AS consist_cum, "
                "SUM(wb.tons) OVER w_corr AS corr_cum "
                "FROM waybills wb JOIN consists c ON c.id = wb.consist_id JOIN rail_yards y ON y.id = c.yard_id "
                "WINDOW w_consist AS (PARTITION BY c.id ORDER BY wb.tons ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW), "
                "w_corr AS (PARTITION BY y.corridor_id ORDER BY wb.tariff_band ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
                "ORDER BY wb.id;"
            ),
            bucket="window-edge", pair_id="w12b-rail-multiwin", features=["multiple-window-clauses", "window-rows", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-rail-multiwin-range", family="wave12b-sql-win-freight-rail", schema=s3, tables=t3_base,
            query=(
                "SELECT wb.id, c.id AS consist_id, y.corridor_id, wb.tons, "
                "SUM(wb.tons) OVER w_consist AS consist_cum, "
                "SUM(wb.tons) OVER w_corr AS corr_cum "
                "FROM waybills wb JOIN consists c ON c.id = wb.consist_id JOIN rail_yards y ON y.id = c.yard_id "
                "WINDOW w_consist AS (PARTITION BY c.id ORDER BY wb.tons RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW), "
                "w_corr AS (PARTITION BY y.corridor_id ORDER BY wb.tariff_band RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
                "ORDER BY wb.id;"
            ),
            bucket="window-edge", pair_id="w12b-rail-multiwin", features=["multiple-window-clauses", "window-range", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-rail-exclude-ties", family="wave12b-sql-win-freight-rail", schema=s3, tables=t3_base,
            query=(
                "SELECT wb.id, wb.consist_id, wb.tons, "
                "SUM(wb.tons) OVER (PARTITION BY wb.consist_id ORDER BY wb.tons RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE TIES) AS adj_tons "
                "FROM waybills wb ORDER BY wb.consist_id, wb.tons, wb.id;"
            ),
            bucket="window-edge", pair_id="w12b-rail-exclude-ties", features=["window-exclude-ties", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-rail-exclude-no-others", family="wave12b-sql-win-freight-rail", schema=s3, tables=t3_base,
            query=(
                "SELECT wb.id, wb.consist_id, wb.tons, "
                "SUM(wb.tons) OVER (PARTITION BY wb.consist_id ORDER BY wb.tons RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE NO OTHERS) AS adj_tons "
                "FROM waybills wb ORDER BY wb.consist_id, wb.tons, wb.id;"
            ),
            bucket="window-edge", pair_id="w12b-rail-exclude-ties", features=["window-exclude", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-rail-notin-clean", family="wave12b-sql-win-freight-rail", schema=s3, tables=t3_base,
            query=(
                "SELECT wb.id, wb.commodity, wb.tons, COALESCE(d.delay_min, 0) AS delay_min "
                "FROM waybills wb LEFT JOIN yard_delays d ON d.consist_id = wb.consist_id "
                "WHERE wb.commodity NOT IN (SELECT commodity FROM blocked_commodities) ORDER BY wb.id;"
            ),
            bucket="window-edge", pair_id="w12b-rail-notin-null", features=["null-3vl", "left-join"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-rail-notin-null-trap", family="wave12b-sql-win-freight-rail", schema=s3, tables=t3_null_block,
            query=(
                "SELECT wb.id, wb.commodity, wb.tons, COALESCE(d.delay_min, 0) AS delay_min "
                "FROM waybills wb LEFT JOIN yard_delays d ON d.consist_id = wb.consist_id "
                "WHERE wb.commodity NOT IN (SELECT commodity FROM blocked_commodities) ORDER BY wb.id;"
            ),
            bucket="window-edge", pair_id="w12b-rail-notin-null", features=["null-3vl", "left-join"], tier=4,
        ),
    ])

    # --- Schema 4: Semiconductor Fab Lithography (7 tables) ---
    s4 = (
        "CREATE TABLE fabs (id INTEGER PRIMARY KEY, code TEXT NOT NULL);\n"
        "CREATE TABLE wafer_lots (id INTEGER PRIMARY KEY, fab_id INTEGER NOT NULL REFERENCES fabs(id), recipe TEXT NOT NULL);\n"
        "CREATE TABLE wafers (id INTEGER PRIMARY KEY, lot_id INTEGER NOT NULL REFERENCES wafer_lots(id), slot_no INTEGER NOT NULL);\n"
        "CREATE TABLE litho_steps (id INTEGER PRIMARY KEY, wafer_id INTEGER NOT NULL REFERENCES wafers(id), step_seq INTEGER NOT NULL, dose_mj INTEGER NOT NULL, defect_cnt INTEGER);\n"
        "CREATE TABLE metrology (id INTEGER PRIMARY KEY, step_id INTEGER NOT NULL REFERENCES litho_steps(id), cd_nm INTEGER NOT NULL);\n"
        "CREATE TABLE defect_classes (code TEXT PRIMARY KEY, severity INTEGER NOT NULL);\n"
        "CREATE TABLE yield_grades (lot_id INTEGER PRIMARY KEY REFERENCES wafer_lots(id), target_pct INTEGER NOT NULL);"
    )
    t4 = {
        "fabs": {"columns": ["id", "code"], "rows": [[1, "FAB-3N"], [2, "FAB-5N"]]},
        "wafer_lots": {"columns": ["id", "fab_id", "recipe"], "rows": [[10, 1, "EUV-A"], [20, 2, "DUV-B"]]},
        "wafers": {"columns": ["id", "lot_id", "slot_no"], "rows": [[100, 10, 1], [101, 10, 2], [200, 20, 1]]},
        "litho_steps": {"columns": ["id", "wafer_id", "step_seq", "dose_mj", "defect_cnt"], "rows": [
            [1, 100, 1, 30, None],
            [2, 100, 1, 35, 2],
            [3, 100, 2, 40, 5],
            [4, 100, 3, 45, 1],
            [5, 101, 1, 32, 4],
            [6, 101, 2, 32, None],
            [7, 101, 2, 38, 3],
            [8, 200, 1, 50, 0],
            [9, 200, 2, 55, 6],
            [10, 200, 2, 60, 2],
        ]},
        "metrology": {"columns": ["id", "step_id", "cd_nm"], "rows": [[1, 2, 14], [2, 3, 15], [3, 5, 16], [4, 9, 22]]},
        "defect_classes": {"columns": ["code", "severity"], "rows": [["bridge", 3], ["void", 2], ["scratch", 1]]},
        "yield_grades": {"columns": ["lot_id", "target_pct"], "rows": [[10, 92], [20, 88]]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-fab-nulls-first", family="wave12b-sql-win-semiconductor", schema=s4, tables=t4,
            query=(
                "SELECT id, wafer_id, defect_cnt, "
                "FIRST_VALUE(defect_cnt) OVER (PARTITION BY wafer_id ORDER BY defect_cnt ASC NULLS FIRST, id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS fv, "
                "NTH_VALUE(defect_cnt, 2) OVER (PARTITION BY wafer_id ORDER BY defect_cnt ASC NULLS FIRST, id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS nv2 "
                "FROM litho_steps ORDER BY wafer_id, id;"
            ),
            bucket="window-edge", pair_id="w12b-fab-nulls-order", features=["nulls-first-last", "first-last-value", "nth-value"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-fab-nulls-last", family="wave12b-sql-win-semiconductor", schema=s4, tables=t4,
            query=(
                "SELECT id, wafer_id, defect_cnt, "
                "FIRST_VALUE(defect_cnt) OVER (PARTITION BY wafer_id ORDER BY defect_cnt ASC NULLS LAST, id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS fv, "
                "NTH_VALUE(defect_cnt, 2) OVER (PARTITION BY wafer_id ORDER BY defect_cnt ASC NULLS LAST, id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS nv2 "
                "FROM litho_steps ORDER BY wafer_id, id;"
            ),
            bucket="window-edge", pair_id="w12b-fab-nulls-order", features=["nulls-first-last", "first-last-value", "nth-value"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-fab-groups-following", family="wave12b-sql-win-semiconductor", schema=s4, tables=t4,
            query=(
                "SELECT id, wafer_id, step_seq, dose_mj, "
                "SUM(dose_mj) OVER (PARTITION BY wafer_id ORDER BY step_seq GROUPS BETWEEN CURRENT ROW AND 1 FOLLOWING) AS fwd_dose "
                "FROM litho_steps ORDER BY wafer_id, step_seq, id;"
            ),
            bucket="window-edge", pair_id="w12b-fab-groups-follow", features=["window-groups", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-fab-rows-following", family="wave12b-sql-win-semiconductor", schema=s4, tables=t4,
            query=(
                "SELECT id, wafer_id, step_seq, dose_mj, "
                "SUM(dose_mj) OVER (PARTITION BY wafer_id ORDER BY step_seq ROWS BETWEEN CURRENT ROW AND 1 FOLLOWING) AS fwd_dose "
                "FROM litho_steps ORDER BY wafer_id, step_seq, id;"
            ),
            bucket="window-edge", pair_id="w12b-fab-groups-follow", features=["window-rows", "ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-fab-filter-range", family="wave12b-sql-win-semiconductor", schema=s4, tables=t4,
            query=(
                "SELECT id, wafer_id, dose_mj, defect_cnt, "
                "COALESCE(SUM(dose_mj) FILTER (WHERE defect_cnt IS NOT NULL) OVER (PARTITION BY wafer_id ORDER BY dose_mj RANGE BETWEEN 10 PRECEDING AND CURRENT ROW), 0) AS clean_dose "
                "FROM litho_steps ORDER BY wafer_id, dose_mj, id;"
            ),
            bucket="window-edge", pair_id="w12b-fab-filter-win", features=["window-filter", "window-range-offset"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-fab-filter-rows", family="wave12b-sql-win-semiconductor", schema=s4, tables=t4,
            query=(
                "SELECT id, wafer_id, dose_mj, defect_cnt, "
                "COALESCE(SUM(dose_mj) FILTER (WHERE defect_cnt IS NOT NULL) OVER (PARTITION BY wafer_id ORDER BY dose_mj ROWS BETWEEN 1 PRECEDING AND CURRENT ROW), 0) AS clean_dose "
                "FROM litho_steps ORDER BY wafer_id, dose_mj, id;"
            ),
            bucket="window-edge", pair_id="w12b-fab-filter-win", features=["window-filter", "window-rows"], tier=5,
        ),
    ])

    # --- Schema 5: Oceanography Buoy Profiles (6 tables) ---
    s5 = (
        "CREATE TABLE ocean_basins (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "CREATE TABLE buoys (id INTEGER PRIMARY KEY, basin_id INTEGER NOT NULL REFERENCES ocean_basins(id), code TEXT NOT NULL);\n"
        "CREATE TABLE profiles (id INTEGER PRIMARY KEY, buoy_id INTEGER NOT NULL REFERENCES buoys(id), cast_day TEXT NOT NULL);\n"
        "CREATE TABLE salinity_obs (id INTEGER PRIMARY KEY, profile_id INTEGER NOT NULL REFERENCES profiles(id), depth_m INTEGER NOT NULL, psu_x10 INTEGER NOT NULL);\n"
        "CREATE TABLE current_vecs (id INTEGER PRIMARY KEY, profile_id INTEGER NOT NULL REFERENCES profiles(id), speed_cms INTEGER NOT NULL);\n"
        "CREATE TABLE qa_flags (id INTEGER PRIMARY KEY, obs_id INTEGER NOT NULL REFERENCES salinity_obs(id), severity TEXT NOT NULL);"
    )
    t5 = {
        "ocean_basins": {"columns": ["id", "name"], "rows": [[1, "NorthAtlantic"], [2, "SouthernOcean"]]},
        "buoys": {"columns": ["id", "basin_id", "code"], "rows": [[10, 1, "B-41002"], [20, 2, "B-55011"]]},
        "profiles": {"columns": ["id", "buoy_id", "cast_day"], "rows": [[100, 10, "2026-02-01"], [200, 20, "2026-02-01"]]},
        "salinity_obs": {"columns": ["id", "profile_id", "depth_m", "psu_x10"], "rows": [
            [1, 100, 10, 351],
            [2, 100, 10, 353],
            [3, 100, 12, 355],
            [4, 100, 20, 349],
            [5, 100, 20, 347],
            [6, 200, 10, 340],
            [7, 200, 11, 342],
            [8, 200, 11, 344],
            [9, 200, 15, 346],
        ]},
        "current_vecs": {"columns": ["id", "profile_id", "speed_cms"], "rows": [[1, 100, 42], [2, 200, 68]]},
        "qa_flags": {"columns": ["id", "obs_id", "severity"], "rows": [[1, 2, "warn"], [2, 5, "suspect"], [3, 8, "warn"]]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-ocean-rows-2pre", family="wave12b-sql-win-oceanography", schema=s5, tables=t5,
            query=(
                "SELECT id, profile_id, depth_m, psu_x10, "
                "SUM(psu_x10) OVER (PARTITION BY profile_id ORDER BY depth_m ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS win_sum "
                "FROM salinity_obs ORDER BY profile_id, depth_m, id;"
            ),
            bucket="window-edge", pair_id="w12b-ocean-rows-range", features=["window-rows", "ties"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-ocean-range-2pre", family="wave12b-sql-win-oceanography", schema=s5, tables=t5,
            query=(
                "SELECT id, profile_id, depth_m, psu_x10, "
                "SUM(psu_x10) OVER (PARTITION BY profile_id ORDER BY depth_m RANGE BETWEEN 2 PRECEDING AND CURRENT ROW) AS win_sum "
                "FROM salinity_obs ORDER BY profile_id, depth_m, id;"
            ),
            bucket="window-edge", pair_id="w12b-ocean-rows-range", features=["window-range-offset", "ties"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-ocean-groups-excl-cur", family="wave12b-sql-win-oceanography", schema=s5, tables=t5,
            query=(
                "SELECT id, profile_id, depth_m, psu_x10, "
                "COALESCE(SUM(psu_x10) OVER (PARTITION BY profile_id ORDER BY depth_m GROUPS BETWEEN 1 PRECEDING AND 1 FOLLOWING EXCLUDE CURRENT ROW), 0) AS peer_sum "
                "FROM salinity_obs ORDER BY profile_id, depth_m, id;"
            ),
            bucket="window-edge", pair_id="w12b-ocean-groups-excl", features=["window-groups", "window-exclude"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-ocean-groups-excl-ties", family="wave12b-sql-win-oceanography", schema=s5, tables=t5,
            query=(
                "SELECT id, profile_id, depth_m, psu_x10, "
                "COALESCE(SUM(psu_x10) OVER (PARTITION BY profile_id ORDER BY depth_m GROUPS BETWEEN 1 PRECEDING AND 1 FOLLOWING EXCLUDE TIES), 0) AS peer_sum "
                "FROM salinity_obs ORDER BY profile_id, depth_m, id;"
            ),
            bucket="window-edge", pair_id="w12b-ocean-groups-excl", features=["window-groups", "window-exclude-ties"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-ocean-ljoin-on", family="wave12b-sql-win-oceanography", schema=s5, tables=t5,
            query=(
                "SELECT o.id, o.profile_id, o.depth_m, q.severity "
                "FROM salinity_obs o LEFT JOIN qa_flags q ON q.obs_id = o.id AND q.severity = 'warn' "
                "ORDER BY o.id;"
            ),
            bucket="window-edge", pair_id="w12b-ocean-ljoin-pred", features=["left-join", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="w12b-sql-ocean-ljoin-where", family="wave12b-sql-win-oceanography", schema=s5, tables=t5,
            query=(
                "SELECT o.id, o.profile_id, o.depth_m, q.severity "
                "FROM salinity_obs o LEFT JOIN qa_flags q ON q.obs_id = o.id "
                "WHERE q.severity = 'warn' "
                "ORDER BY o.id;"
            ),
            bucket="window-edge", pair_id="w12b-ocean-ljoin-pred", features=["left-join", "null-3vl"], tier=3,
        ),
    ])

    # --- Schema 6: Wholesale Power Capacity Auction (7 tables) ---
    s6 = (
        "CREATE TABLE grid_zones (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "CREATE TABLE bidders (id INTEGER PRIMARY KEY, code TEXT NOT NULL, credit_tier TEXT NOT NULL);\n"
        "CREATE TABLE auctions (id INTEGER PRIMARY KEY, zone_id INTEGER NOT NULL REFERENCES grid_zones(id), delivery_q TEXT NOT NULL, target_mw INTEGER NOT NULL);\n"
        "CREATE TABLE bids (id INTEGER PRIMARY KEY, auction_id INTEGER NOT NULL REFERENCES auctions(id), bidder_id INTEGER NOT NULL REFERENCES bidders(id), bid_price INTEGER NOT NULL, mw INTEGER NOT NULL);\n"
        "CREATE TABLE clearing_prices (auction_id INTEGER PRIMARY KEY REFERENCES auctions(id), mcp INTEGER NOT NULL);\n"
        "CREATE TABLE settlements (id INTEGER PRIMARY KEY, auction_id INTEGER NOT NULL REFERENCES auctions(id), bidder_id INTEGER NOT NULL REFERENCES bidders(id), payout INTEGER NOT NULL);\n"
        "CREATE TABLE penalties (id INTEGER PRIMARY KEY, bidder_id INTEGER NOT NULL REFERENCES bidders(id), fine INTEGER NOT NULL);"
    )
    t6 = {
        "grid_zones": {"columns": ["id", "name"], "rows": [[1, "ERCOT-N"], [2, "PJM-E"]]},
        "bidders": {"columns": ["id", "code", "credit_tier"], "rows": [[1, "SOLAR-A", "AA"], [2, "GAS-B", "A"], [3, "BATT-C", "AA"], [4, "WIND-D", "BBB"]]},
        "auctions": {"columns": ["id", "zone_id", "delivery_q", "target_mw"], "rows": [[10, 1, "2026Q3", 250], [20, 2, "2026Q3", 180]]},
        "bids": {"columns": ["id", "auction_id", "bidder_id", "bid_price", "mw"], "rows": [
            [1, 10, 1, 40, 80],
            [2, 10, 2, 40, 60],
            [3, 10, 3, 55, 70],
            [4, 10, 4, 55, 90],
            [5, 10, 1, 70, 50],
            [6, 20, 2, 45, 75],
            [7, 20, 3, 45, 55],
            [8, 20, 4, 60, 85],
        ]},
        "clearing_prices": {"columns": ["auction_id", "mcp"], "rows": [[10, 55], [20, 60]]},
        "settlements": {"columns": ["id", "auction_id", "bidder_id", "payout"], "rows": [[1, 10, 1, 4400], [2, 20, 2, 4500]]},
        "penalties": {"columns": ["id", "bidder_id", "fine"], "rows": [[1, 4, 300]]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-pwr-range-cum", family="wave12b-sql-win-power-auction", schema=s6, tables=t6,
            query=(
                "SELECT b.id, a.delivery_q, b.bid_price, b.mw, "
                "SUM(b.mw) OVER (PARTITION BY b.auction_id ORDER BY b.bid_price RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS stack_mw "
                "FROM bids b JOIN auctions a ON a.id = b.auction_id ORDER BY b.auction_id, b.bid_price, b.id;"
            ),
            bucket="window-edge", pair_id="w12b-pwr-range-rows", features=["window-range", "ties"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-pwr-rows-cum", family="wave12b-sql-win-power-auction", schema=s6, tables=t6,
            query=(
                "SELECT b.id, a.delivery_q, b.bid_price, b.mw, "
                "SUM(b.mw) OVER (PARTITION BY b.auction_id ORDER BY b.bid_price ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS stack_mw "
                "FROM bids b JOIN auctions a ON a.id = b.auction_id ORDER BY b.auction_id, b.bid_price, b.id;"
            ),
            bucket="window-edge", pair_id="w12b-pwr-range-rows", features=["window-rows", "ties"], tier=4,
        ),
        _mk_task(
            tid="w12b-sql-pwr-rank-multiwin", family="wave12b-sql-win-power-auction", schema=s6, tables=t6,
            query=(
                "SELECT b.id, b.auction_id, bd.code, b.bid_price, "
                "RANK() OVER w_price AS p_rank, "
                "NTH_VALUE(bd.code, 2) OVER w_vol AS second_by_mw "
                "FROM bids b JOIN bidders bd ON bd.id = b.bidder_id "
                "WINDOW w_price AS (PARTITION BY b.auction_id ORDER BY b.bid_price), "
                "w_vol AS (PARTITION BY b.auction_id ORDER BY b.mw DESC, b.id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) "
                "ORDER BY b.auction_id, b.id;"
            ),
            bucket="window-edge", pair_id="w12b-pwr-rank-dense", features=["multiple-window-clauses", "nth-value", "rank"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-pwr-denserank-multiwin", family="wave12b-sql-win-power-auction", schema=s6, tables=t6,
            query=(
                "SELECT b.id, b.auction_id, bd.code, b.bid_price, "
                "DENSE_RANK() OVER w_price AS p_rank, "
                "NTH_VALUE(bd.code, 2) OVER w_vol AS second_by_mw "
                "FROM bids b JOIN bidders bd ON bd.id = b.bidder_id "
                "WINDOW w_price AS (PARTITION BY b.auction_id ORDER BY b.bid_price), "
                "w_vol AS (PARTITION BY b.auction_id ORDER BY b.mw DESC, b.id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) "
                "ORDER BY b.auction_id, b.id;"
            ),
            bucket="window-edge", pair_id="w12b-pwr-rank-dense", features=["multiple-window-clauses", "nth-value", "dense-rank"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-pwr-grp-excl-group", family="wave12b-sql-win-power-auction", schema=s6, tables=t6,
            query=(
                "SELECT id, auction_id, bid_price, mw, "
                "COALESCE(SUM(mw) OVER (PARTITION BY auction_id ORDER BY bid_price GROUPS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE GROUP), 0) AS prior_mw "
                "FROM bids ORDER BY auction_id, bid_price, id;"
            ),
            bucket="window-edge", pair_id="w12b-pwr-excl-grp-cur", features=["window-groups", "window-exclude"], tier=5,
        ),
        _mk_task(
            tid="w12b-sql-pwr-grp-excl-cur", family="wave12b-sql-win-power-auction", schema=s6, tables=t6,
            query=(
                "SELECT id, auction_id, bid_price, mw, "
                "COALESCE(SUM(mw) OVER (PARTITION BY auction_id ORDER BY bid_price GROUPS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE CURRENT ROW), 0) AS prior_mw "
                "FROM bids ORDER BY auction_id, bid_price, id;"
            ),
            bucket="window-edge", pair_id="w12b-pwr-excl-grp-cur", features=["window-groups", "window-exclude"], tier=5,
        ),
    ])

    return tasks


# ===========================================================================
# Bucket 2: Hard Stateful DML, UPSERT, RETURNING, Triggers, FKs & Rollbacks
# (6 brand-new 6-7 table schemas x 6 tasks = 36 tasks, 18 counterfactual pairs)
# ===========================================================================

def build_stateful_edge_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Schema 7: Maritime Container Port (6 tables) ---
    s7 = (
        "CREATE TABLE terminals (id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL);\n"
        "CREATE TABLE berths (id INTEGER PRIMARY KEY, terminal_id INTEGER NOT NULL REFERENCES terminals(id), name TEXT NOT NULL, max_draft_dm INTEGER NOT NULL CHECK (max_draft_dm > 0));\n"
        "CREATE TABLE ships (imo TEXT PRIMARY KEY, berth_id INTEGER REFERENCES berths(id), draft_dm INTEGER NOT NULL CHECK (draft_dm >= 20 AND draft_dm <= 180), status TEXT NOT NULL);\n"
        "CREATE UNIQUE INDEX uq_docked_berth ON ships(berth_id) WHERE status = 'docked';\n"
        "CREATE TABLE manifests (id INTEGER PRIMARY KEY, ship_imo TEXT NOT NULL REFERENCES ships(imo) ON DELETE CASCADE, teu INTEGER NOT NULL);\n"
        "CREATE TABLE containers (code TEXT PRIMARY KEY, manifest_id INTEGER NOT NULL REFERENCES manifests(id) ON DELETE CASCADE, weight_t INTEGER NOT NULL);\n"
        "CREATE TABLE berth_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ship_imo TEXT NOT NULL, old_draft INTEGER NOT NULL, new_draft INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_ship_draft AFTER UPDATE OF draft_dm ON ships\n"
        "BEGIN\n"
        "  INSERT INTO berth_audit (ship_imo, old_draft, new_draft) VALUES (NEW.imo, OLD.draft_dm, NEW.draft_dm);\n"
        "END;"
    )
    t7 = {
        "terminals": {"columns": ["id", "code"], "rows": [[1, "T-EAST"], [2, "T-WEST"]]},
        "berths": {"columns": ["id", "terminal_id", "name", "max_draft_dm"], "rows": [[10, 1, "B1", 160], [11, 1, "B2", 140], [20, 2, "B3", 175]]},
        "ships": {"columns": ["imo", "berth_id", "draft_dm", "status"], "rows": [
            ["IMO-901", 10, 120, "docked"],
            ["IMO-902", 11, 105, "docked"],
            ["IMO-903", 20, 95, "departed"],
        ]},
        "manifests": {"columns": ["id", "ship_imo", "teu"], "rows": [[1, "IMO-901", 420], [2, "IMO-902", 310], [3, "IMO-903", 180]]},
        "containers": {"columns": ["code", "manifest_id", "weight_t"], "rows": [["C-01", 1, 24], ["C-02", 2, 19], ["C-03", 3, 21]]},
        "berth_audit": {"columns": ["id", "ship_imo", "old_draft", "new_draft"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-port-upsert-where-pass", family="wave12b-sql-st-maritime-port", schema=s7, tables=t7,
            query=(
                "BEGIN;\n"
                "INSERT INTO ships (imo, berth_id, draft_dm, status) VALUES ('IMO-901', 10, 145, 'docked') "
                "ON CONFLICT(imo) DO UPDATE SET draft_dm = excluded.draft_dm WHERE excluded.draft_dm <= 160;\n"
                "DELETE FROM ships WHERE imo = 'IMO-903';\n"
                "COMMIT;\n"
                "SELECT imo, berth_id, draft_dm, status FROM ships ORDER BY imo;"
            ),
            bucket="stateful-edge", pair_id="w12b-port-upsert-cond", features=["upsert-where", "on-delete-cascade", "trigger", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-port-upsert-where-skip", family="wave12b-sql-st-maritime-port", schema=s7, tables=t7,
            query=(
                "BEGIN;\n"
                "INSERT INTO ships (imo, berth_id, draft_dm, status) VALUES ('IMO-901', 10, 170, 'docked') "
                "ON CONFLICT(imo) DO UPDATE SET draft_dm = excluded.draft_dm WHERE excluded.draft_dm <= 160;\n"
                "DELETE FROM ships WHERE imo = 'IMO-903';\n"
                "COMMIT;\n"
                "SELECT imo, berth_id, draft_dm, status FROM ships ORDER BY imo;"
            ),
            bucket="stateful-edge", pair_id="w12b-port-upsert-cond", features=["upsert-where", "on-delete-cascade", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-port-check-ok", family="wave12b-sql-st-maritime-port", schema=s7, tables=t7,
            query=(
                "BEGIN;\n"
                "UPDATE ships SET draft_dm = draft_dm + 20 WHERE imo = 'IMO-902';\n"
                "UPDATE ships SET draft_dm = draft_dm + 40 WHERE imo = 'IMO-901';\n"
                "COMMIT;\n"
                "SELECT imo, draft_dm FROM ships ORDER BY imo;"
            ),
            bucket="stateful-edge", pair_id="w12b-port-check-tx", features=["check-constraint", "trigger", "transaction", "stateful"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-port-check-overflow", family="wave12b-sql-st-maritime-port", schema=s7, tables=t7,
            query=(
                "BEGIN;\n"
                "UPDATE ships SET draft_dm = draft_dm + 20 WHERE imo = 'IMO-902';\n"
                "UPDATE ships SET draft_dm = draft_dm + 70 WHERE imo = 'IMO-901';\n"
                "COMMIT;\n"
                "SELECT imo, draft_dm FROM ships ORDER BY imo;"
            ),
            bucket="stateful-edge", pair_id="w12b-port-check-tx", features=["check-constraint", "trigger", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-port-savepoint-recover", family="wave12b-sql-st-maritime-port", schema=s7, tables=t7,
            query=(
                "BEGIN;\n"
                "UPDATE ships SET draft_dm = 115 WHERE imo = 'IMO-902';\n"
                "SAVEPOINT sp_berth;\n"
                "INSERT OR IGNORE INTO ships (imo, berth_id, draft_dm, status) VALUES ('IMO-904', 10, 90, 'docked');\n"
                "UPDATE ships SET status = 'departed' WHERE imo = 'IMO-902';\n"
                "ROLLBACK TO sp_berth;\n"
                "RELEASE sp_berth;\n"
                "INSERT INTO ships (imo, berth_id, draft_dm, status) VALUES ('IMO-904', 20, 90, 'docked');\n"
                "COMMIT;\n"
                "SELECT imo, berth_id, draft_dm, status FROM ships ORDER BY imo;"
            ),
            bucket="stateful-edge", pair_id="w12b-port-partial-uq", features=["savepoint", "partial-unique-index", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-port-partial-uq-abort", family="wave12b-sql-st-maritime-port", schema=s7, tables=t7,
            query=(
                "BEGIN;\n"
                "UPDATE ships SET draft_dm = 115 WHERE imo = 'IMO-902';\n"
                "INSERT INTO ships (imo, berth_id, draft_dm, status) VALUES ('IMO-904', 10, 90, 'docked');\n"
                "COMMIT;\n"
                "SELECT imo, berth_id, draft_dm, status FROM ships ORDER BY imo;"
            ),
            bucket="stateful-edge", pair_id="w12b-port-partial-uq", features=["partial-unique-index", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
    ])

    # --- Schema 8: Pharma Cold-Chain Custody (6 tables) ---
    s8 = (
        "CREATE TABLE depots (id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL);\n"
        "CREATE TABLE chambers (id INTEGER PRIMARY KEY, depot_id INTEGER NOT NULL REFERENCES depots(id) ON DELETE CASCADE, target_c INTEGER NOT NULL);\n"
        "CREATE TABLE vaccine_lots (lot_code TEXT PRIMARY KEY, chamber_id INTEGER NOT NULL REFERENCES chambers(id) ON DELETE RESTRICT, qty INTEGER NOT NULL CHECK (qty >= 0));\n"
        "CREATE TABLE shipments (id INTEGER PRIMARY KEY, depot_id INTEGER REFERENCES depots(id) ON DELETE SET NULL, lot_code TEXT NOT NULL REFERENCES vaccine_lots(lot_code), boxes INTEGER NOT NULL);\n"
        "CREATE TABLE temp_readings (id INTEGER PRIMARY KEY, chamber_id INTEGER NOT NULL REFERENCES chambers(id) ON DELETE CASCADE, deg_c INTEGER NOT NULL);\n"
        "CREATE TABLE custody_log (id INTEGER PRIMARY KEY AUTOINCREMENT, depot_id INTEGER REFERENCES depots(id) ON DELETE CASCADE, note TEXT NOT NULL);\n"
        "CREATE TRIGGER trg_temp_guard BEFORE INSERT ON temp_readings\n"
        "WHEN NEW.deg_c > 8 OR NEW.deg_c < -80\n"
        "BEGIN\n"
        "  SELECT RAISE(ABORT, 'temp_out_of_range');\n"
        "END;\n"
        "CREATE TRIGGER trg_temp_log AFTER INSERT ON temp_readings\n"
        "BEGIN\n"
        "  INSERT INTO custody_log (depot_id, note) SELECT depot_id, 'temp:' || NEW.deg_c FROM chambers WHERE id = NEW.chamber_id;\n"
        "END;"
    )
    t8 = {
        "depots": {"columns": ["id", "code"], "rows": [[1, "DEP-ZRH"], [2, "DEP-AMS"], [3, "DEP-OSL"]]},
        "chambers": {"columns": ["id", "depot_id", "target_c"], "rows": [[10, 1, -20], [20, 2, 4], [30, 3, 2]]},
        "vaccine_lots": {"columns": ["lot_code", "chamber_id", "qty"], "rows": [["LOT-A1", 10, 50], ["LOT-B2", 20, 30]]},
        "shipments": {"columns": ["id", "depot_id", "lot_code", "boxes"], "rows": [[1, 1, "LOT-A1", 10], [2, 3, "LOT-B2", 5]]},
        "temp_readings": {"columns": ["id", "chamber_id", "deg_c"], "rows": [[1, 10, -19]]},
        "custody_log": {"columns": ["id", "depot_id", "note"], "rows": [[1, 3, "init"]]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-pharma-upsert-ret", family="wave12b-sql-st-pharma-coldchain", schema=s8, tables=t8,
            query=(
                "INSERT INTO vaccine_lots (lot_code, chamber_id, qty) VALUES ('LOT-A1', 10, 25), ('LOT-C3', 30, 40) "
                "ON CONFLICT(lot_code) DO UPDATE SET qty = vaccine_lots.qty + excluded.qty "
                "RETURNING lot_code, chamber_id, qty;"
            ),
            bucket="stateful-edge", pair_id="w12b-pharma-upsert", features=["upsert-do-update", "returning", "stateful"], tier=5, world_mode="stateful", ordered=False,
        ),
        _mk_task(
            tid="w12b-sql-pharma-donothing-ret", family="wave12b-sql-st-pharma-coldchain", schema=s8, tables=t8,
            query=(
                "INSERT INTO vaccine_lots (lot_code, chamber_id, qty) VALUES ('LOT-A1', 10, 25), ('LOT-C3', 30, 40) "
                "ON CONFLICT(lot_code) DO NOTHING "
                "RETURNING lot_code, chamber_id, qty;"
            ),
            bucket="stateful-edge", pair_id="w12b-pharma-upsert", features=["upsert-do-nothing", "returning", "stateful"], tier=5, world_mode="stateful", ordered=False,
        ),
        _mk_task(
            tid="w12b-sql-pharma-trigger-pass", family="wave12b-sql-st-pharma-coldchain", schema=s8, tables=t8,
            query=(
                "BEGIN;\n"
                "UPDATE vaccine_lots SET qty = qty + 5 WHERE lot_code = 'LOT-B2';\n"
                "INSERT INTO temp_readings (id, chamber_id, deg_c) VALUES (2, 20, 5);\n"
                "COMMIT;\n"
                "SELECT id, depot_id, note FROM custody_log ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-pharma-trigger-abort", features=["trigger-raise-abort", "transaction", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-pharma-trigger-abort", family="wave12b-sql-st-pharma-coldchain", schema=s8, tables=t8,
            query=(
                "BEGIN;\n"
                "UPDATE vaccine_lots SET qty = qty + 5 WHERE lot_code = 'LOT-B2';\n"
                "INSERT INTO temp_readings (id, chamber_id, deg_c) VALUES (2, 20, 14);\n"
                "COMMIT;\n"
                "SELECT id, depot_id, note FROM custody_log ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-pharma-trigger-abort", features=["trigger-raise-abort", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-pharma-fk-cascade-setnull", family="wave12b-sql-st-pharma-coldchain", schema=s8, tables=t8,
            query=(
                "BEGIN;\n"
                "DELETE FROM depots WHERE id = 3;\n"
                "COMMIT;\n"
                "SELECT id, depot_id, lot_code FROM shipments ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-pharma-fk-delete", features=["fk-cascade", "fk-set-null", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-pharma-fk-restrict", family="wave12b-sql-st-pharma-coldchain", schema=s8, tables=t8,
            query=(
                "BEGIN;\n"
                "DELETE FROM depots WHERE id = 1;\n"
                "COMMIT;\n"
                "SELECT id, depot_id, lot_code FROM shipments ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-pharma-fk-delete", features=["fk-restrict", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
    ])

    # --- Schema 9: Energy Trading Escrow Ledger (7 tables) ---
    s9 = (
        "CREATE TABLE participants (id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL);\n"
        "CREATE TABLE wallets (id INTEGER PRIMARY KEY, participant_id INTEGER NOT NULL REFERENCES participants(id), currency TEXT NOT NULL, balance INTEGER NOT NULL CHECK (balance >= 0), UNIQUE(participant_id, currency));\n"
        "CREATE TABLE contracts (id INTEGER PRIMARY KEY, buyer_id INTEGER NOT NULL REFERENCES participants(id), seller_id INTEGER NOT NULL REFERENCES participants(id), status TEXT NOT NULL);\n"
        "CREATE TABLE escrow_holds (id INTEGER PRIMARY KEY, contract_id INTEGER NOT NULL REFERENCES contracts(id) ON DELETE CASCADE, amount INTEGER NOT NULL);\n"
        "CREATE TABLE transfers (id INTEGER PRIMARY KEY, from_wallet INTEGER NOT NULL REFERENCES wallets(id), to_wallet INTEGER NOT NULL REFERENCES wallets(id), amount INTEGER NOT NULL CHECK (amount > 0));\n"
        "CREATE TABLE settlement_log (id INTEGER PRIMARY KEY AUTOINCREMENT, wallet_id INTEGER NOT NULL, delta INTEGER NOT NULL);\n"
        "CREATE TABLE disputes (id INTEGER PRIMARY KEY, contract_id INTEGER NOT NULL REFERENCES contracts(id), penalty INTEGER NOT NULL CHECK (penalty <= 500));\n"
        "CREATE TRIGGER trg_wallet_delta AFTER UPDATE OF balance ON wallets\n"
        "BEGIN\n"
        "  INSERT INTO settlement_log (wallet_id, delta) VALUES (NEW.id, NEW.balance - OLD.balance);\n"
        "END;"
    )
    t9 = {
        "participants": {"columns": ["id", "slug"], "rows": [[1, "nord-gen"], [2, "alps-grid"], [3, "rhine-cap"]]},
        "wallets": {"columns": ["id", "participant_id", "currency", "balance"], "rows": [[10, 1, "EUR", 900], [11, 2, "EUR", 400], [12, 3, "EUR", 250]]},
        "contracts": {"columns": ["id", "buyer_id", "seller_id", "status"], "rows": [[100, 1, 2, "open"], [101, 2, 3, "settled"]]},
        "escrow_holds": {"columns": ["id", "contract_id", "amount"], "rows": [[1, 100, 300], [2, 101, 150]]},
        "transfers": {"columns": ["id", "from_wallet", "to_wallet", "amount"], "rows": []},
        "settlement_log": {"columns": ["id", "wallet_id", "delta"], "rows": []},
        "disputes": {"columns": ["id", "contract_id", "penalty"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-escrow-upsert-del", family="wave12b-sql-st-energy-escrow", schema=s9, tables=t9,
            query=(
                "BEGIN;\n"
                "INSERT INTO wallets (id, participant_id, currency, balance) VALUES (99, 2, 'EUR', 300) "
                "ON CONFLICT(participant_id, currency) DO UPDATE SET balance = wallets.balance + excluded.balance;\n"
                "DELETE FROM escrow_holds WHERE contract_id = 101;\n"
                "COMMIT;\n"
                "SELECT participant_id, currency, balance FROM wallets ORDER BY participant_id;"
            ),
            bucket="stateful-edge", pair_id="w12b-escrow-upsert", features=["upsert-do-update", "trigger", "delete", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-escrow-donothing-del", family="wave12b-sql-st-energy-escrow", schema=s9, tables=t9,
            query=(
                "BEGIN;\n"
                "INSERT INTO wallets (id, participant_id, currency, balance) VALUES (99, 2, 'EUR', 300) "
                "ON CONFLICT(participant_id, currency) DO NOTHING;\n"
                "DELETE FROM escrow_holds WHERE contract_id = 101;\n"
                "COMMIT;\n"
                "SELECT participant_id, currency, balance FROM wallets ORDER BY participant_id;"
            ),
            bucket="stateful-edge", pair_id="w12b-escrow-upsert", features=["upsert-do-nothing", "delete", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-escrow-overdraft-ok", family="wave12b-sql-st-energy-escrow", schema=s9, tables=t9,
            query=(
                "BEGIN;\n"
                "UPDATE wallets SET balance = balance + 200 WHERE id = 11;\n"
                "UPDATE wallets SET balance = balance - 200 WHERE id = 12;\n"
                "COMMIT;\n"
                "SELECT id, balance FROM wallets ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-escrow-overdraft", features=["check-constraint", "trigger", "transaction", "stateful"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-escrow-overdraft-fail", family="wave12b-sql-st-energy-escrow", schema=s9, tables=t9,
            query=(
                "BEGIN;\n"
                "UPDATE wallets SET balance = balance + 300 WHERE id = 11;\n"
                "UPDATE wallets SET balance = balance - 300 WHERE id = 12;\n"
                "COMMIT;\n"
                "SELECT id, balance FROM wallets ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-escrow-overdraft", features=["check-constraint", "trigger", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-escrow-savepoint-partial", family="wave12b-sql-st-energy-escrow", schema=s9, tables=t9,
            query=(
                "BEGIN;\n"
                "UPDATE wallets SET balance = balance - 100 WHERE id = 10;\n"
                "UPDATE wallets SET balance = balance + 100 WHERE id = 11;\n"
                "SAVEPOINT sp_pen;\n"
                "INSERT INTO disputes (id, contract_id, penalty) VALUES (1, 100, 450);\n"
                "ROLLBACK TO sp_pen;\n"
                "RELEASE sp_pen;\n"
                "COMMIT;\n"
                "SELECT id, balance FROM wallets ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-escrow-sp", features=["savepoint", "trigger", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-escrow-savepoint-fail", family="wave12b-sql-st-energy-escrow", schema=s9, tables=t9,
            query=(
                "BEGIN;\n"
                "UPDATE wallets SET balance = balance - 100 WHERE id = 10;\n"
                "UPDATE wallets SET balance = balance + 100 WHERE id = 11;\n"
                "INSERT INTO disputes (id, contract_id, penalty) VALUES (1, 100, 750);\n"
                "COMMIT;\n"
                "SELECT id, balance FROM wallets ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-escrow-sp", features=["check-constraint", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
    ])

    # --- Schema 10: Airport Runway Slot Coordinator (6 tables) ---
    s10 = (
        "CREATE TABLE airports (id INTEGER PRIMARY KEY, iata TEXT UNIQUE NOT NULL);\n"
        "CREATE TABLE runways (id INTEGER PRIMARY KEY, airport_id INTEGER NOT NULL REFERENCES airports(id), ident TEXT NOT NULL, open_flag INTEGER NOT NULL);\n"
        "CREATE TABLE carriers (id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL);\n"
        "CREATE TABLE slots (id INTEGER PRIMARY KEY, runway_id INTEGER NOT NULL REFERENCES runways(id), slot_min INTEGER NOT NULL, state TEXT NOT NULL);\n"
        "CREATE UNIQUE INDEX uq_confirmed_slot ON slots(runway_id, slot_min) WHERE state = 'confirmed';\n"
        "CREATE TABLE flight_plans (code TEXT PRIMARY KEY, carrier_id INTEGER NOT NULL REFERENCES carriers(id), slot_id INTEGER NOT NULL REFERENCES slots(id), fuel_kg INTEGER NOT NULL);\n"
        "CREATE TABLE slot_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, slot_id INTEGER NOT NULL, new_state TEXT NOT NULL);\n"
        "CREATE TRIGGER trg_closed_runway BEFORE UPDATE OF state ON slots\n"
        "WHEN NEW.state = 'confirmed' AND (SELECT open_flag FROM runways WHERE id = NEW.runway_id) = 0\n"
        "BEGIN\n"
        "  SELECT RAISE(ABORT, 'runway_closed');\n"
        "END;\n"
        "CREATE TRIGGER trg_slot_log AFTER UPDATE OF state ON slots\n"
        "BEGIN\n"
        "  INSERT INTO slot_audit (slot_id, new_state) VALUES (NEW.id, NEW.state);\n"
        "END;"
    )
    t10 = {
        "airports": {"columns": ["id", "iata"], "rows": [[1, "FRA"], [2, "MUC"]]},
        "runways": {"columns": ["id", "airport_id", "ident", "open_flag"], "rows": [[10, 1, "07C", 1], [11, 1, "18", 0], [20, 2, "08L", 1]]},
        "carriers": {"columns": ["id", "code"], "rows": [[1, "LH"], [2, "SK"]]},
        "slots": {"columns": ["id", "runway_id", "slot_min", "state"], "rows": [
            [100, 10, 480, "confirmed"],
            [101, 10, 485, "released"],
            [102, 11, 490, "pending"],
            [103, 20, 495, "pending"],
        ]},
        "flight_plans": {"columns": ["code", "carrier_id", "slot_id", "fuel_kg"], "rows": [
            ["LH401", 1, 100, 14000],
            ["SK620", 2, 103, 9500],
        ]},
        "slot_audit": {"columns": ["id", "slot_id", "new_state"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-air-partial-uq-ok", family="wave12b-sql-st-aviation-slots", schema=s10, tables=t10,
            query=(
                "BEGIN;\n"
                "INSERT INTO slots (id, runway_id, slot_min, state) VALUES (104, 10, 485, 'confirmed');\n"
                "COMMIT;\n"
                "SELECT id, runway_id, slot_min, state FROM slots ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-air-partial-uq", features=["partial-unique-index", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-air-partial-uq-fail", family="wave12b-sql-st-aviation-slots", schema=s10, tables=t10,
            query=(
                "BEGIN;\n"
                "INSERT INTO slots (id, runway_id, slot_min, state) VALUES (104, 10, 480, 'confirmed');\n"
                "COMMIT;\n"
                "SELECT id, runway_id, slot_min, state FROM slots ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-air-partial-uq", features=["partial-unique-index", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-air-upsert-fuel-hi", family="wave12b-sql-st-aviation-slots", schema=s10, tables=t10,
            query=(
                "BEGIN;\n"
                "INSERT INTO flight_plans (code, carrier_id, slot_id, fuel_kg) VALUES ('LH401', 1, 100, 16200) "
                "ON CONFLICT(code) DO UPDATE SET fuel_kg = excluded.fuel_kg WHERE excluded.fuel_kg > flight_plans.fuel_kg;\n"
                "DELETE FROM flight_plans WHERE code = 'SK620';\n"
                "COMMIT;\n"
                "SELECT code, slot_id, fuel_kg FROM flight_plans ORDER BY code;"
            ),
            bucket="stateful-edge", pair_id="w12b-air-upsert-where", features=["upsert-where", "delete", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-air-upsert-fuel-lo", family="wave12b-sql-st-aviation-slots", schema=s10, tables=t10,
            query=(
                "BEGIN;\n"
                "INSERT INTO flight_plans (code, carrier_id, slot_id, fuel_kg) VALUES ('LH401', 1, 100, 12500) "
                "ON CONFLICT(code) DO UPDATE SET fuel_kg = excluded.fuel_kg WHERE excluded.fuel_kg > flight_plans.fuel_kg;\n"
                "DELETE FROM flight_plans WHERE code = 'SK620';\n"
                "COMMIT;\n"
                "SELECT code, slot_id, fuel_kg FROM flight_plans ORDER BY code;"
            ),
            bucket="stateful-edge", pair_id="w12b-air-upsert-where", features=["upsert-where", "delete", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-air-trigger-open", family="wave12b-sql-st-aviation-slots", schema=s10, tables=t10,
            query=(
                "BEGIN;\n"
                "UPDATE slots SET state = 'confirmed' WHERE id = 103;\n"
                "COMMIT;\n"
                "SELECT id, slot_id, new_state FROM slot_audit ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-air-trigger-rwy", features=["trigger-raise-abort", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-air-trigger-closed", family="wave12b-sql-st-aviation-slots", schema=s10, tables=t10,
            query=(
                "BEGIN;\n"
                "UPDATE slots SET state = 'confirmed' WHERE id = 103;\n"
                "UPDATE slots SET state = 'confirmed' WHERE id = 102;\n"
                "COMMIT;\n"
                "SELECT id, slot_id, new_state FROM slot_audit ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-air-trigger-rwy", features=["trigger-raise-abort", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
    ])

    # --- Schema 11: Museum Artifact Registry (6 tables) ---
    s11 = (
        "CREATE TABLE galleries (id INTEGER PRIMARY KEY, wing TEXT NOT NULL);\n"
        "CREATE TABLE curators (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "CREATE TABLE artifacts (accession_no TEXT PRIMARY KEY, gallery_id INTEGER REFERENCES galleries(id) ON DELETE SET NULL, curator_id INTEGER REFERENCES curators(id) ON DELETE SET NULL, insurance_usd INTEGER NOT NULL);\n"
        "CREATE TABLE loans (id INTEGER PRIMARY KEY, gallery_id INTEGER NOT NULL REFERENCES galleries(id) ON DELETE CASCADE, start_year INTEGER NOT NULL, end_year INTEGER NOT NULL CHECK (end_year >= start_year));\n"
        "CREATE TABLE restorations (id INTEGER PRIMARY KEY, accession_no TEXT NOT NULL REFERENCES artifacts(accession_no) ON DELETE RESTRICT, stage TEXT NOT NULL);\n"
        "CREATE TABLE provenance_log (id INTEGER PRIMARY KEY AUTOINCREMENT, accession_no TEXT NOT NULL, val_usd INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_ins_log AFTER UPDATE OF insurance_usd ON artifacts\n"
        "BEGIN\n"
        "  INSERT INTO provenance_log (accession_no, val_usd) VALUES (NEW.accession_no, NEW.insurance_usd);\n"
        "END;"
    )
    t11 = {
        "galleries": {"columns": ["id", "wing"], "rows": [[1, "Bronze"], [2, "Ceramics"]]},
        "curators": {"columns": ["id", "name"], "rows": [[10, "Dr. Lind"], [11, "Dr. Sato"]]},
        "artifacts": {"columns": ["accession_no", "gallery_id", "curator_id", "insurance_usd"], "rows": [
            ["ART-01", 1, 10, 45000],
            ["ART-02", 2, 11, 28000],
            ["ART-03", 2, 10, 19000],
        ]},
        "loans": {"columns": ["id", "gallery_id", "start_year", "end_year"], "rows": [[1, 2, 2025, 2026]]},
        "restorations": {"columns": ["id", "accession_no", "stage"], "rows": [[1, "ART-01", "active"]]},
        "provenance_log": {"columns": ["id", "accession_no", "val_usd"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-mus-fk-setnull-casc", family="wave12b-sql-st-museum-registry", schema=s11, tables=t11,
            query=(
                "BEGIN;\n"
                "DELETE FROM curators WHERE id = 10;\n"
                "DELETE FROM galleries WHERE id = 2;\n"
                "COMMIT;\n"
                "SELECT accession_no, gallery_id, curator_id FROM artifacts ORDER BY accession_no;"
            ),
            bucket="stateful-edge", pair_id="w12b-mus-fk", features=["fk-set-null", "fk-cascade", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-mus-fk-restrict", family="wave12b-sql-st-museum-registry", schema=s11, tables=t11,
            query=(
                "BEGIN;\n"
                "DELETE FROM curators WHERE id = 10;\n"
                "DELETE FROM artifacts WHERE accession_no = 'ART-01';\n"
                "COMMIT;\n"
                "SELECT accession_no, gallery_id, curator_id FROM artifacts ORDER BY accession_no;"
            ),
            bucket="stateful-edge", pair_id="w12b-mus-fk", features=["fk-restrict", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-mus-upsert-max-ret", family="wave12b-sql-st-museum-registry", schema=s11, tables=t11,
            query=(
                "INSERT INTO artifacts (accession_no, gallery_id, curator_id, insurance_usd) "
                "VALUES ('ART-01', 1, 10, 60000), ('ART-02', 2, 11, 20000), ('ART-04', 1, 11, 33000) "
                "ON CONFLICT(accession_no) DO UPDATE SET insurance_usd = MAX(artifacts.insurance_usd, excluded.insurance_usd) "
                "RETURNING accession_no, insurance_usd;"
            ),
            bucket="stateful-edge", pair_id="w12b-mus-upsert", features=["upsert-do-update", "returning", "trigger", "stateful"], tier=5, world_mode="stateful", ordered=False,
        ),
        _mk_task(
            tid="w12b-sql-mus-donothing-ret", family="wave12b-sql-st-museum-registry", schema=s11, tables=t11,
            query=(
                "INSERT INTO artifacts (accession_no, gallery_id, curator_id, insurance_usd) "
                "VALUES ('ART-01', 1, 10, 60000), ('ART-02', 2, 11, 20000), ('ART-04', 1, 11, 33000) "
                "ON CONFLICT(accession_no) DO NOTHING "
                "RETURNING accession_no, insurance_usd;"
            ),
            bucket="stateful-edge", pair_id="w12b-mus-upsert", features=["upsert-do-nothing", "returning", "stateful"], tier=5, world_mode="stateful", ordered=False,
        ),
        _mk_task(
            tid="w12b-sql-mus-sp-recover", family="wave12b-sql-st-museum-registry", schema=s11, tables=t11,
            query=(
                "BEGIN;\n"
                "UPDATE artifacts SET insurance_usd = 52000 WHERE accession_no = 'ART-01';\n"
                "SAVEPOINT sp_loan;\n"
                "INSERT INTO loans (id, gallery_id, start_year, end_year) VALUES (2, 1, 2026, 2027);\n"
                "ROLLBACK TO sp_loan;\n"
                "RELEASE sp_loan;\n"
                "COMMIT;\n"
                "SELECT id, gallery_id, start_year, end_year FROM loans ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-mus-sp", features=["savepoint", "trigger", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-mus-check-abort", family="wave12b-sql-st-museum-registry", schema=s11, tables=t11,
            query=(
                "BEGIN;\n"
                "UPDATE artifacts SET insurance_usd = 52000 WHERE accession_no = 'ART-01';\n"
                "INSERT INTO loans (id, gallery_id, start_year, end_year) VALUES (2, 1, 2027, 2025);\n"
                "COMMIT;\n"
                "SELECT id, gallery_id, start_year, end_year FROM loans ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-mus-sp", features=["check-constraint", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
    ])

    # --- Schema 12: Datacenter Rack Power & IPAM (7 tables) ---
    s12 = (
        "CREATE TABLE clusters (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);\n"
        "CREATE TABLE racks (id INTEGER PRIMARY KEY, cluster_id INTEGER NOT NULL REFERENCES clusters(id) ON DELETE RESTRICT, label TEXT NOT NULL, max_kw INTEGER NOT NULL);\n"
        "CREATE TABLE nodes (id INTEGER PRIMARY KEY, rack_id INTEGER NOT NULL REFERENCES racks(id) ON DELETE CASCADE, host TEXT UNIQUE NOT NULL, draw_kw INTEGER NOT NULL CHECK (draw_kw > 0));\n"
        "CREATE TABLE workloads (id INTEGER PRIMARY KEY, node_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE, state TEXT NOT NULL);\n"
        "CREATE TABLE ip_leases (cidr_ip TEXT PRIMARY KEY, node_id INTEGER REFERENCES nodes(id) ON DELETE SET NULL, lease_gen INTEGER NOT NULL);\n"
        "CREATE TABLE power_alerts (id INTEGER PRIMARY KEY, rack_id INTEGER NOT NULL REFERENCES racks(id) ON DELETE CASCADE, msg TEXT NOT NULL);\n"
        "CREATE TABLE rack_events (id INTEGER PRIMARY KEY AUTOINCREMENT, node_id INTEGER NOT NULL, new_kw INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_rack_power BEFORE UPDATE OF draw_kw ON nodes\n"
        "WHEN ((SELECT COALESCE(SUM(draw_kw), 0) FROM nodes WHERE rack_id = NEW.rack_id AND id != NEW.id) + NEW.draw_kw) > (SELECT max_kw FROM racks WHERE id = NEW.rack_id)\n"
        "BEGIN\n"
        "  SELECT RAISE(ABORT, 'rack_power_exceeded');\n"
        "END;\n"
        "CREATE TRIGGER trg_node_kw_log AFTER UPDATE OF draw_kw ON nodes\n"
        "BEGIN\n"
        "  INSERT INTO rack_events (node_id, new_kw) VALUES (NEW.id, NEW.draw_kw);\n"
        "END;"
    )
    t12 = {
        "clusters": {"columns": ["id", "name"], "rows": [[1, "eu-central-a"], [2, "eu-central-b"]]},
        "racks": {"columns": ["id", "cluster_id", "label", "max_kw"], "rows": [[10, 1, "R01", 20], [11, 2, "R02", 18]]},
        "nodes": {"columns": ["id", "rack_id", "host", "draw_kw"], "rows": [[100, 10, "n01", 8], [101, 10, "n02", 7], [102, 11, "n03", 9]]},
        "workloads": {"columns": ["id", "node_id", "state"], "rows": [[1, 100, "running"], [2, 101, "terminated"], [3, 102, "running"]]},
        "ip_leases": {"columns": ["cidr_ip", "node_id", "lease_gen"], "rows": [["10.4.0.10", 100, 1], ["10.4.0.11", 102, 2]]},
        "power_alerts": {"columns": ["id", "rack_id", "msg"], "rows": [[1, 11, "fan_warn"]]},
        "rack_events": {"columns": ["id", "node_id", "new_kw"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-dc-upsert-del", family="wave12b-sql-st-datacenter-racks", schema=s12, tables=t12,
            query=(
                "BEGIN;\n"
                "INSERT INTO ip_leases (cidr_ip, node_id, lease_gen) VALUES ('10.4.0.10', 101, 1), ('10.4.0.12', 100, 1) "
                "ON CONFLICT(cidr_ip) DO UPDATE SET node_id = excluded.node_id, lease_gen = ip_leases.lease_gen + 1;\n"
                "DELETE FROM workloads WHERE state = 'terminated';\n"
                "COMMIT;\n"
                "SELECT cidr_ip, node_id, lease_gen FROM ip_leases ORDER BY cidr_ip;"
            ),
            bucket="stateful-edge", pair_id="w12b-dc-upsert", features=["upsert-do-update", "delete", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-dc-donothing-del", family="wave12b-sql-st-datacenter-racks", schema=s12, tables=t12,
            query=(
                "BEGIN;\n"
                "INSERT INTO ip_leases (cidr_ip, node_id, lease_gen) VALUES ('10.4.0.10', 101, 1), ('10.4.0.12', 100, 1) "
                "ON CONFLICT(cidr_ip) DO NOTHING;\n"
                "DELETE FROM workloads WHERE state = 'terminated';\n"
                "COMMIT;\n"
                "SELECT cidr_ip, node_id, lease_gen FROM ip_leases ORDER BY cidr_ip;"
            ),
            bucket="stateful-edge", pair_id="w12b-dc-upsert", features=["upsert-do-nothing", "delete", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-dc-power-ok", family="wave12b-sql-st-datacenter-racks", schema=s12, tables=t12,
            query=(
                "BEGIN;\n"
                "UPDATE nodes SET draw_kw = 12 WHERE id = 100;\n"
                "COMMIT;\n"
                "SELECT id, node_id, new_kw FROM rack_events ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-dc-power-trg", features=["trigger-raise-abort", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-dc-power-exceed", family="wave12b-sql-st-datacenter-racks", schema=s12, tables=t12,
            query=(
                "BEGIN;\n"
                "UPDATE nodes SET draw_kw = 11 WHERE id = 102;\n"
                "UPDATE nodes SET draw_kw = 15 WHERE id = 100;\n"
                "COMMIT;\n"
                "SELECT id, node_id, new_kw FROM rack_events ORDER BY id;"
            ),
            bucket="stateful-edge", pair_id="w12b-dc-power-trg", features=["trigger-raise-abort", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-dc-fk-cascade-setnull", family="wave12b-sql-st-datacenter-racks", schema=s12, tables=t12,
            query=(
                "BEGIN;\n"
                "DELETE FROM racks WHERE id = 11;\n"
                "COMMIT;\n"
                "SELECT cidr_ip, node_id, lease_gen FROM ip_leases ORDER BY cidr_ip;"
            ),
            bucket="stateful-edge", pair_id="w12b-dc-fk", features=["fk-cascade", "fk-set-null", "stateful"], tier=5, world_mode="stateful",
        ),
        _mk_task(
            tid="w12b-sql-dc-fk-restrict", family="wave12b-sql-st-datacenter-racks", schema=s12, tables=t12,
            query=(
                "BEGIN;\n"
                "DELETE FROM clusters WHERE id = 2;\n"
                "COMMIT;\n"
                "SELECT cidr_ip, node_id, lease_gen FROM ip_leases ORDER BY cidr_ip;"
            ),
            bucket="stateful-edge", pair_id="w12b-dc-fk", features=["fk-restrict", "rollback", "stateful"], tier=5, world_mode="stateful",
        ),
    ])

    return tasks


# ===========================================================================
# Bucket 3: Large-DB On-Demand Multi-Table Queries (5 schemas, 8-10 tables,
# 150-600 rows/table, batched parallel db.* calls grounded in EQP)
# ===========================================================================

def build_ondemand_large_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Schema 13: Hydroelectric Grid Operations (8 tables, 150-500 rows/table) ---
    s13 = (
        "CREATE TABLE basins (id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL);\n"
        "CREATE INDEX idx_basins_region ON basins(region);\n"
        "CREATE TABLE reservoirs (id INTEGER PRIMARY KEY, basin_id INTEGER NOT NULL REFERENCES basins(id), name TEXT NOT NULL, cap_mcm INTEGER NOT NULL);\n"
        "CREATE INDEX idx_res_basin ON reservoirs(basin_id);\n"
        "CREATE TABLE dams (id INTEGER PRIMARY KEY, reservoir_id INTEGER NOT NULL REFERENCES reservoirs(id), code TEXT NOT NULL, status TEXT NOT NULL);\n"
        "CREATE INDEX idx_dams_status ON dams(status);\n"
        "CREATE INDEX idx_dams_res ON dams(reservoir_id);\n"
        "CREATE TABLE turbines (id INTEGER PRIMARY KEY, dam_id INTEGER NOT NULL REFERENCES dams(id), rated_mw INTEGER NOT NULL, tier TEXT NOT NULL);\n"
        "CREATE INDEX idx_turb_dam ON turbines(dam_id);\n"
        "CREATE TABLE hydro_readings (id INTEGER PRIMARY KEY, dam_id INTEGER NOT NULL REFERENCES dams(id), epoch_hr INTEGER NOT NULL, flow_cms INTEGER NOT NULL);\n"
        "CREATE INDEX idx_hread_dam ON hydro_readings(dam_id);\n"
        "CREATE TABLE spill_events (id INTEGER PRIMARY KEY, dam_id INTEGER NOT NULL REFERENCES dams(id), spill_cms INTEGER NOT NULL, reason TEXT NOT NULL);\n"
        "CREATE INDEX idx_spill_dam ON spill_events(dam_id);\n"
        "CREATE TABLE grid_contracts (id INTEGER PRIMARY KEY, basin_id INTEGER NOT NULL REFERENCES basins(id), buyer TEXT NOT NULL, price_mwh INTEGER NOT NULL);\n"
        "CREATE INDEX idx_gc_basin ON grid_contracts(basin_id);\n"
        "CREATE TABLE outages (id INTEGER PRIMARY KEY, turbine_id INTEGER NOT NULL REFERENCES turbines(id), minutes INTEGER NOT NULL);\n"
        "CREATE INDEX idx_out_turb ON outages(turbine_id);"
    )
    t13 = {
        "basins": {"columns": ["id", "name", "region"], "rows": [[i, f"Basin-{i:03d}", ["north", "alpine", "fjords", "andes"][i % 4]] for i in range(1, 151)]},
        "reservoirs": {"columns": ["id", "basin_id", "name", "cap_mcm"], "rows": [[i, ((i - 1) % 150) + 1, f"Res-{i:03d}", 120 + (i * 13) % 400] for i in range(1, 181)]},
        "dams": {"columns": ["id", "reservoir_id", "code", "status"], "rows": [
            [i, ((i - 1) % 180) + 1, f"DAM-{i:03d}",
             "critical" if i in (12, 57, 104, 149, 193) else ("watch" if i in (25, 68, 117, 162, 205) else "normal")]
            for i in range(1, 221)
        ]},
        "turbines": {"columns": ["id", "dam_id", "rated_mw", "tier"], "rows": [[i, ((i - 1) % 220) + 1, 30 + (i * 7) % 90, "peak" if i % 3 == 0 else "base"] for i in range(1, 321)]},
        "hydro_readings": {"columns": ["id", "dam_id", "epoch_hr", "flow_cms"], "rows": [
            # Ensure dam_id=12 and dam_id=25 have tied epoch_hr values for ROWS vs RANGE!
            [i,
             12 if i <= 6 else (25 if i <= 12 else ((i * 7) % 220) + 1),
             [10, 10, 12, 15, 15, 18][(i - 1) % 6] if i <= 12 else (100 + (i % 40)),
             40 + (i * 11) % 120]
            for i in range(1, 481)
        ]},
        "spill_events": {"columns": ["id", "dam_id", "spill_cms", "reason"], "rows": [
            [i,
             12 if i == 1 else (104 if i == 2 else (193 if i == 3 else (25 if i == 4 else ((i * 5) % 180) + 30))),
             20 + (i * 3) % 80,
             "snowmelt" if i % 2 == 0 else "gate_test"]
            for i in range(1, 161)
        ]},
        "grid_contracts": {"columns": ["id", "basin_id", "buyer", "price_mwh"], "rows": [[i, ((i - 1) % 150) + 1, f"Util-{i % 12}", 45 + (i * 5) % 55] for i in range(1, 161)]},
        "outages": {"columns": ["id", "turbine_id", "minutes"], "rows": [[i, ((i * 3) % 320) + 1, 15 + (i * 7) % 180] for i in range(1, 156)]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-od-hydro-critical", family="wave12b-sql-od-hydro-grid", schema=s13, tables=t13,
            query=(
                "SELECT d.code, r.name AS reservoir, b.region, SUM(t.rated_mw) AS total_mw "
                "FROM dams d JOIN reservoirs r ON r.id = d.reservoir_id JOIN basins b ON b.id = r.basin_id "
                "JOIN turbines t ON t.dam_id = d.id WHERE d.status = 'critical' "
                "GROUP BY d.id, d.code, r.name, b.region ORDER BY d.code;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-hydro-status", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["dams", "idx_dams_status", {"status": "critical"}]},
                    {"operation": "db.table_stats", "arguments": ["reservoirs"]},
                    {"operation": "db.table_stats", "arguments": ["turbines"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["reservoirs", "PRIMARY", {"id": {"$from_prev_values": {"table": "dams", "column": "reservoir_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["turbines", "idx_turb_dam", {"dam_id": {"$from_prev_values": {"table": "dams", "column": "id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["basins", "PRIMARY", {"id": {"$from_prev_values": {"table": "reservoirs", "column": "basin_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-hydro-watch", family="wave12b-sql-od-hydro-grid", schema=s13, tables=t13,
            query=(
                "SELECT d.code, r.name AS reservoir, b.region, SUM(t.rated_mw) AS total_mw "
                "FROM dams d JOIN reservoirs r ON r.id = d.reservoir_id JOIN basins b ON b.id = r.basin_id "
                "JOIN turbines t ON t.dam_id = d.id WHERE d.status = 'watch' "
                "GROUP BY d.id, d.code, r.name, b.region ORDER BY d.code;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-hydro-status", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["dams", "idx_dams_status", {"status": "watch"}]},
                    {"operation": "db.table_stats", "arguments": ["reservoirs"]},
                    {"operation": "db.table_stats", "arguments": ["turbines"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["reservoirs", "PRIMARY", {"id": {"$from_prev_values": {"table": "dams", "column": "reservoir_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["turbines", "idx_turb_dam", {"dam_id": {"$from_prev_values": {"table": "dams", "column": "id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["basins", "PRIMARY", {"id": {"$from_prev_values": {"table": "reservoirs", "column": "basin_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-hydro-win-rows", family="wave12b-sql-od-hydro-grid", schema=s13, tables=t13,
            query=(
                "SELECT h.id, d.code, h.epoch_hr, h.flow_cms, "
                "SUM(h.flow_cms) OVER (PARTITION BY h.dam_id ORDER BY h.epoch_hr ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_flow "
                "FROM hydro_readings h JOIN dams d ON d.id = h.dam_id WHERE h.dam_id = 12 ORDER BY h.epoch_hr, h.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-hydro-win", features=["ondemand-db", "batched-tool-calls", "window-rows", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["hydro_readings", "idx_hread_dam", {"dam_id": 12}]},
                    {"operation": "db.index_lookup", "arguments": ["dams", "PRIMARY", {"id": 12}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-hydro-win-range", family="wave12b-sql-od-hydro-grid", schema=s13, tables=t13,
            query=(
                "SELECT h.id, d.code, h.epoch_hr, h.flow_cms, "
                "SUM(h.flow_cms) OVER (PARTITION BY h.dam_id ORDER BY h.epoch_hr RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_flow "
                "FROM hydro_readings h JOIN dams d ON d.id = h.dam_id WHERE h.dam_id = 12 ORDER BY h.epoch_hr, h.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-hydro-win", features=["ondemand-db", "batched-tool-calls", "window-range", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["hydro_readings", "idx_hread_dam", {"dam_id": 12}]},
                    {"operation": "db.index_lookup", "arguments": ["dams", "PRIMARY", {"id": 12}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-hydro-spill-inner", family="wave12b-sql-od-hydro-grid", schema=s13, tables=t13,
            query=(
                "SELECT d.code, COALESCE(SUM(s.spill_cms), 0) AS total_spill "
                "FROM dams d INNER JOIN spill_events s ON s.dam_id = d.id WHERE d.status = 'critical' "
                "GROUP BY d.id, d.code ORDER BY d.code;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-hydro-join", features=["ondemand-db", "batched-tool-calls", "join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["dams", "idx_dams_status", {"status": "critical"}]},
                    {"operation": "db.table_stats", "arguments": ["spill_events"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["spill_events", "idx_spill_dam", {"dam_id": {"$from_prev_values": {"table": "dams", "column": "id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-hydro-spill-left", family="wave12b-sql-od-hydro-grid", schema=s13, tables=t13,
            query=(
                "SELECT d.code, COALESCE(SUM(s.spill_cms), 0) AS total_spill "
                "FROM dams d LEFT JOIN spill_events s ON s.dam_id = d.id WHERE d.status = 'critical' "
                "GROUP BY d.id, d.code ORDER BY d.code;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-hydro-join", features=["ondemand-db", "batched-tool-calls", "left-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["dams", "idx_dams_status", {"status": "critical"}]},
                    {"operation": "db.table_stats", "arguments": ["spill_events"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["spill_events", "idx_spill_dam", {"dam_id": {"$from_prev_values": {"table": "dams", "column": "id"}}}]},
                ],
            ],
        ),
    ])

    # --- Schema 14: Biotech Clinical Trials (8 tables, 150-520 rows/table) ---
    s14 = (
        "CREATE TABLE sponsors (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT NOT NULL);\n"
        "CREATE TABLE sites (id INTEGER PRIMARY KEY, sponsor_id INTEGER NOT NULL REFERENCES sponsors(id), code TEXT NOT NULL, region TEXT NOT NULL);\n"
        "CREATE INDEX idx_sites_sponsor ON sites(sponsor_id);\n"
        "CREATE TABLE cohorts (id INTEGER PRIMARY KEY, site_id INTEGER NOT NULL REFERENCES sites(id), arm TEXT NOT NULL, dose_mg INTEGER NOT NULL);\n"
        "CREATE INDEX idx_coh_site ON cohorts(site_id);\n"
        "CREATE TABLE patients (id INTEGER PRIMARY KEY, cohort_id INTEGER NOT NULL REFERENCES cohorts(id), subj_code TEXT NOT NULL, age_yr INTEGER NOT NULL);\n"
        "CREATE INDEX idx_pat_coh ON patients(cohort_id);\n"
        "CREATE TABLE doses (id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL REFERENCES patients(id), visit_day INTEGER NOT NULL, given_mg INTEGER NOT NULL);\n"
        "CREATE INDEX idx_dose_pat ON doses(patient_id);\n"
        "CREATE TABLE lab_panels (id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL REFERENCES patients(id), visit_day INTEGER NOT NULL, marker_val INTEGER NOT NULL);\n"
        "CREATE INDEX idx_lab_pat ON lab_panels(patient_id);\n"
        "CREATE TABLE adverse_events (id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL REFERENCES patients(id), grade TEXT NOT NULL, term TEXT NOT NULL);\n"
        "CREATE INDEX idx_ae_grade ON adverse_events(grade);\n"
        "CREATE INDEX idx_ae_pat ON adverse_events(patient_id);\n"
        "CREATE TABLE protocol_exclusions (id INTEGER PRIMARY KEY, cohort_id INTEGER NOT NULL REFERENCES cohorts(id), excluded_term TEXT);\n"
        "CREATE INDEX idx_pex_coh ON protocol_exclusions(cohort_id);"
    )
    t14 = {
        "sponsors": {"columns": ["id", "name", "country"], "rows": [[i, f"BioSp-{i:03d}", ["CH", "US", "JP", "DE"][i % 4]] for i in range(1, 151)]},
        "sites": {"columns": ["id", "sponsor_id", "code", "region"], "rows": [[i, ((i - 1) % 150) + 1, f"SITE-{i:03d}", ["EU", "NA", "AP"][i % 3]] for i in range(1, 171)]},
        "cohorts": {"columns": ["id", "site_id", "arm", "dose_mg"], "rows": [[i, ((i - 1) % 170) + 1, "active" if i % 2 == 0 else "placebo", 50 + (i % 4) * 25] for i in range(1, 201)]},
        "patients": {"columns": ["id", "cohort_id", "subj_code", "age_yr"], "rows": [[i, ((i - 1) % 200) + 1, f"SUBJ-{i:04d}", 25 + (i * 3) % 50] for i in range(1, 321)]},
        "doses": {"columns": ["id", "patient_id", "visit_day", "given_mg"], "rows": [[i, ((i - 1) % 320) + 1, (i % 6) * 7, 50 + (i % 3) * 25] for i in range(1, 421)]},
        "lab_panels": {"columns": ["id", "patient_id", "visit_day", "marker_val"], "rows": [
            [i,
             7 if i <= 5 else (((i * 7) % 310) + 10),
             [1, 7, 14, 21, 28][i - 1] if i <= 5 else ((i % 5) * 7),
             [110, 95, 130, 88, 102][i - 1] if i <= 5 else (60 + (i * 9) % 90)]
            for i in range(1, 501)
        ]},
        "adverse_events": {"columns": ["id", "patient_id", "grade", "term"], "rows": [
            [i,
             [7, 41, 89, 134, 212][(i - 1) % 5] if i <= 5 else ([14, 52, 98, 177, 250][(i - 6) % 5] if i <= 10 else ((i * 5) % 300) + 20),
             "severe" if i <= 5 else ("moderate" if i <= 10 else "mild"),
             ["rash", "fever", "nausea", "fatigue", "headache"][i % 5]]
            for i in range(1, 261)
        ]},
        "protocol_exclusions": {"columns": ["id", "cohort_id", "excluded_term"], "rows": [
            [i,
             1 if i == 1 else (2 if i in (2, 3) else ((i - 1) % 197) + 4),
             "rash" if i in (1, 2) else (None if i == 3 else "dizziness")]
            for i in range(1, 161)
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-od-bio-ae-severe", family="wave12b-sql-od-biotech-trials", schema=s14, tables=t14,
            query=(
                "SELECT ae.id, p.subj_code, c.arm, s.code AS site_code, ae.term "
                "FROM adverse_events ae JOIN patients p ON p.id = ae.patient_id "
                "JOIN cohorts c ON c.id = p.cohort_id JOIN sites s ON s.id = c.site_id "
                "WHERE ae.grade = 'severe' ORDER BY ae.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-bio-grade", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["adverse_events", "idx_ae_grade", {"grade": "severe"}]},
                    {"operation": "db.table_stats", "arguments": ["patients"]},
                    {"operation": "db.table_stats", "arguments": ["cohorts"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["patients", "PRIMARY", {"id": {"$from_prev_values": {"table": "adverse_events", "column": "patient_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["cohorts", "PRIMARY", {"id": {"$from_prev_values": {"table": "patients", "column": "cohort_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["sites", "PRIMARY", {"id": {"$from_prev_values": {"table": "cohorts", "column": "site_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-bio-ae-moderate", family="wave12b-sql-od-biotech-trials", schema=s14, tables=t14,
            query=(
                "SELECT ae.id, p.subj_code, c.arm, s.code AS site_code, ae.term "
                "FROM adverse_events ae JOIN patients p ON p.id = ae.patient_id "
                "JOIN cohorts c ON c.id = p.cohort_id JOIN sites s ON s.id = c.site_id "
                "WHERE ae.grade = 'moderate' ORDER BY ae.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-bio-grade", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["adverse_events", "idx_ae_grade", {"grade": "moderate"}]},
                    {"operation": "db.table_stats", "arguments": ["patients"]},
                    {"operation": "db.table_stats", "arguments": ["cohorts"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["patients", "PRIMARY", {"id": {"$from_prev_values": {"table": "adverse_events", "column": "patient_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["cohorts", "PRIMARY", {"id": {"$from_prev_values": {"table": "patients", "column": "cohort_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["sites", "PRIMARY", {"id": {"$from_prev_values": {"table": "cohorts", "column": "site_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-bio-notin-clean", family="wave12b-sql-od-biotech-trials", schema=s14, tables=t14,
            query=(
                "SELECT ae.id, ae.patient_id, ae.term "
                "FROM adverse_events ae WHERE ae.grade = 'severe' "
                "AND ae.term NOT IN (SELECT excluded_term FROM protocol_exclusions WHERE cohort_id = 1) "
                "ORDER BY ae.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-bio-notin", features=["ondemand-db", "batched-tool-calls", "null-3vl"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["adverse_events", "idx_ae_grade", {"grade": "severe"}]},
                    {"operation": "db.index_lookup", "arguments": ["protocol_exclusions", "idx_pex_coh", {"cohort_id": 1}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-bio-notin-nulltrap", family="wave12b-sql-od-biotech-trials", schema=s14, tables=t14,
            query=(
                "SELECT ae.id, ae.patient_id, ae.term "
                "FROM adverse_events ae WHERE ae.grade = 'severe' "
                "AND ae.term NOT IN (SELECT excluded_term FROM protocol_exclusions WHERE cohort_id = 2) "
                "ORDER BY ae.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-bio-notin", features=["ondemand-db", "batched-tool-calls", "null-3vl"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["adverse_events", "idx_ae_grade", {"grade": "severe"}]},
                    {"operation": "db.index_lookup", "arguments": ["protocol_exclusions", "idx_pex_coh", {"cohort_id": 2}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-bio-lastval-default", family="wave12b-sql-od-biotech-trials", schema=s14, tables=t14,
            query=(
                "SELECT l.visit_day, l.marker_val, "
                "LAST_VALUE(l.marker_val) OVER (ORDER BY l.visit_day) AS lv "
                "FROM lab_panels l WHERE l.patient_id = 7 ORDER BY l.visit_day;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-bio-lastval", features=["ondemand-db", "batched-tool-calls", "first-last-value", "default-frame-trap"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["lab_panels", "idx_lab_pat", {"patient_id": 7}]},
                    {"operation": "db.index_lookup", "arguments": ["patients", "PRIMARY", {"id": 7}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-bio-lastval-full", family="wave12b-sql-od-biotech-trials", schema=s14, tables=t14,
            query=(
                "SELECT l.visit_day, l.marker_val, "
                "LAST_VALUE(l.marker_val) OVER (ORDER BY l.visit_day ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS lv "
                "FROM lab_panels l WHERE l.patient_id = 7 ORDER BY l.visit_day;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-bio-lastval", features=["ondemand-db", "batched-tool-calls", "first-last-value", "window-rows"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["lab_panels", "idx_lab_pat", {"patient_id": 7}]},
                    {"operation": "db.index_lookup", "arguments": ["patients", "PRIMARY", {"id": 7}]},
                ],
            ],
        ),
    ])

    # --- Schema 15: Port Customs & Tariff Clearance (9 tables, 150-550 rows/table) ---
    s15 = (
        "CREATE TABLE ports (id INTEGER PRIMARY KEY, unlocode TEXT NOT NULL, country TEXT NOT NULL);\n"
        "CREATE TABLE vessels (id INTEGER PRIMARY KEY, name TEXT NOT NULL, flag TEXT NOT NULL);\n"
        "CREATE TABLE voyages (id INTEGER PRIMARY KEY, vessel_id INTEGER NOT NULL REFERENCES vessels(id), dest_port_id INTEGER NOT NULL REFERENCES ports(id), eta_day INTEGER NOT NULL);\n"
        "CREATE INDEX idx_voy_port ON voyages(dest_port_id);\n"
        "CREATE TABLE brokers (id INTEGER PRIMARY KEY, license TEXT NOT NULL, tier TEXT NOT NULL);\n"
        "CREATE TABLE bills_of_lading (id INTEGER PRIMARY KEY, voyage_id INTEGER NOT NULL REFERENCES voyages(id), broker_id INTEGER NOT NULL REFERENCES brokers(id), bol_no TEXT NOT NULL);\n"
        "CREATE INDEX idx_bol_voy ON bills_of_lading(voyage_id);\n"
        "CREATE TABLE containers (id INTEGER PRIMARY KEY, bol_id INTEGER NOT NULL REFERENCES bills_of_lading(id), box_code TEXT NOT NULL, tariff_band INTEGER NOT NULL, value_kusd INTEGER NOT NULL);\n"
        "CREATE INDEX idx_cnt_bol ON containers(bol_id);\n"
        "CREATE TABLE tariffs (id INTEGER PRIMARY KEY, band INTEGER NOT NULL, rate_bps INTEGER NOT NULL);\n"
        "CREATE INDEX idx_tar_band ON tariffs(band);\n"
        "CREATE TABLE holds (id INTEGER PRIMARY KEY, container_id INTEGER NOT NULL REFERENCES containers(id), hold_type TEXT NOT NULL, cleared INTEGER NOT NULL);\n"
        "CREATE INDEX idx_hold_type ON holds(hold_type);\n"
        "CREATE TABLE inspections (id INTEGER PRIMARY KEY, container_id INTEGER NOT NULL REFERENCES containers(id), fee_usd INTEGER NOT NULL);\n"
        "CREATE INDEX idx_insp_cnt ON inspections(container_id);"
    )
    t15 = {
        "ports": {"columns": ["id", "unlocode", "country"], "rows": [[i, f"UN{i:03d}", ["NL", "SG", "US", "DE"][i % 4]] for i in range(1, 151)]},
        "vessels": {"columns": ["id", "name", "flag"], "rows": [[i, f"MV-Ship-{i:03d}", ["PA", "LR", "NO", "SG"][i % 4]] for i in range(1, 161)]},
        "voyages": {"columns": ["id", "vessel_id", "dest_port_id", "eta_day"], "rows": [[i, ((i - 1) % 160) + 1, ((i - 1) % 150) + 1, 1 + (i % 30)] for i in range(1, 201)]},
        "brokers": {"columns": ["id", "license", "tier"], "rows": [[i, f"BRK-{i:03d}", "gold" if i % 5 == 0 else "std"] for i in range(1, 155)]},
        "bills_of_lading": {"columns": ["id", "voyage_id", "broker_id", "bol_no"], "rows": [[i, ((i - 1) % 200) + 1, ((i - 1) % 154) + 1, f"BOL-{i:04d}"] for i in range(1, 261)]},
        "containers": {"columns": ["id", "bol_id", "box_code", "tariff_band", "value_kusd"], "rows": [
            [i,
             11 if i <= 6 else (((i * 3) % 240) + 20),
             f"MSCU{i:05d}",
             [1, 1, 2, 2, 3, 3][i - 1] if i <= 6 else ((i % 5) + 1),
             [30, 45, 25, 50, 60, 40][i - 1] if i <= 6 else (15 + (i * 7) % 90)]
            for i in range(1, 541)
        ]},
        "tariffs": {"columns": ["id", "band", "rate_bps"], "rows": [[i, (i % 5) + 1, 100 + (i % 5) * 75] for i in range(1, 155)]},
        "holds": {"columns": ["id", "container_id", "hold_type", "cleared"], "rows": [
            [i,
             [15, 72, 144, 219, 310][(i - 1) % 5] if i <= 5 else ([28, 91, 165, 240, 355][(i - 6) % 5] if i <= 10 else ((i * 5) % 480) + 40),
             "quarantine" if i <= 5 else ("x_ray" if i <= 10 else "doc_check"),
             0 if i <= 10 else (i % 2)]
            for i in range(1, 221)
        ]},
        "inspections": {"columns": ["id", "container_id", "fee_usd"], "rows": [
            [i,
             15 if i == 1 else (144 if i == 2 else (310 if i == 3 else ((i * 7) % 460) + 50)),
             120 + (i % 4) * 40]
            for i in range(1, 165)
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-od-cust-quarantine", family="wave12b-sql-od-port-customs", schema=s15, tables=t15,
            query=(
                "SELECT h.id, c.box_code, b.bol_no, br.license, c.value_kusd "
                "FROM holds h JOIN containers c ON c.id = h.container_id "
                "JOIN bills_of_lading b ON b.id = c.bol_id JOIN brokers br ON br.id = b.broker_id "
                "WHERE h.hold_type = 'quarantine' ORDER BY h.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-cust-hold", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["holds", "idx_hold_type", {"hold_type": "quarantine"}]},
                    {"operation": "db.table_stats", "arguments": ["containers"]},
                    {"operation": "db.table_stats", "arguments": ["bills_of_lading"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["containers", "PRIMARY", {"id": {"$from_prev_values": {"table": "holds", "column": "container_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["bills_of_lading", "PRIMARY", {"id": {"$from_prev_values": {"table": "containers", "column": "bol_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["brokers", "PRIMARY", {"id": {"$from_prev_values": {"table": "bills_of_lading", "column": "broker_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-cust-xray", family="wave12b-sql-od-port-customs", schema=s15, tables=t15,
            query=(
                "SELECT h.id, c.box_code, b.bol_no, br.license, c.value_kusd "
                "FROM holds h JOIN containers c ON c.id = h.container_id "
                "JOIN bills_of_lading b ON b.id = c.bol_id JOIN brokers br ON br.id = b.broker_id "
                "WHERE h.hold_type = 'x_ray' ORDER BY h.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-cust-hold", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["holds", "idx_hold_type", {"hold_type": "x_ray"}]},
                    {"operation": "db.table_stats", "arguments": ["containers"]},
                    {"operation": "db.table_stats", "arguments": ["bills_of_lading"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["containers", "PRIMARY", {"id": {"$from_prev_values": {"table": "holds", "column": "container_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["bills_of_lading", "PRIMARY", {"id": {"$from_prev_values": {"table": "containers", "column": "bol_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["brokers", "PRIMARY", {"id": {"$from_prev_values": {"table": "bills_of_lading", "column": "broker_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-cust-groups", family="wave12b-sql-od-port-customs", schema=s15, tables=t15,
            query=(
                "SELECT c.id, c.tariff_band, c.value_kusd, "
                "SUM(c.value_kusd) OVER (ORDER BY c.tariff_band GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW) AS band_val "
                "FROM containers c WHERE c.bol_id = 11 ORDER BY c.tariff_band, c.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-cust-win", features=["ondemand-db", "batched-tool-calls", "window-groups", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["containers", "idx_cnt_bol", {"bol_id": 11}]},
                    {"operation": "db.index_lookup", "arguments": ["bills_of_lading", "PRIMARY", {"id": 11}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-cust-rows", family="wave12b-sql-od-port-customs", schema=s15, tables=t15,
            query=(
                "SELECT c.id, c.tariff_band, c.value_kusd, "
                "SUM(c.value_kusd) OVER (ORDER BY c.tariff_band ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS band_val "
                "FROM containers c WHERE c.bol_id = 11 ORDER BY c.tariff_band, c.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-cust-win", features=["ondemand-db", "batched-tool-calls", "window-rows", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["containers", "idx_cnt_bol", {"bol_id": 11}]},
                    {"operation": "db.index_lookup", "arguments": ["bills_of_lading", "PRIMARY", {"id": 11}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-cust-insp-inner", family="wave12b-sql-od-port-customs", schema=s15, tables=t15,
            query=(
                "SELECT h.container_id, COALESCE(SUM(i.fee_usd), 0) AS fees "
                "FROM holds h INNER JOIN inspections i ON i.container_id = h.container_id "
                "WHERE h.hold_type = 'quarantine' GROUP BY h.container_id ORDER BY h.container_id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-cust-join", features=["ondemand-db", "batched-tool-calls", "join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["holds", "idx_hold_type", {"hold_type": "quarantine"}]},
                    {"operation": "db.table_stats", "arguments": ["inspections"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["inspections", "idx_insp_cnt", {"container_id": {"$from_prev_values": {"table": "holds", "column": "container_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-cust-insp-left", family="wave12b-sql-od-port-customs", schema=s15, tables=t15,
            query=(
                "SELECT h.container_id, COALESCE(SUM(i.fee_usd), 0) AS fees "
                "FROM holds h LEFT JOIN inspections i ON i.container_id = h.container_id "
                "WHERE h.hold_type = 'quarantine' GROUP BY h.container_id ORDER BY h.container_id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-cust-join", features=["ondemand-db", "batched-tool-calls", "left-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["holds", "idx_hold_type", {"hold_type": "quarantine"}]},
                    {"operation": "db.table_stats", "arguments": ["inspections"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["inspections", "idx_insp_cnt", {"container_id": {"$from_prev_values": {"table": "holds", "column": "container_id"}}}]},
                ],
            ],
        ),
    ])

    # --- Schema 16: Cloud FinOps Cost Attribution (9 tables, 150-580 rows/table) ---
    s16 = (
        "CREATE TABLE orgs (id INTEGER PRIMARY KEY, slug TEXT NOT NULL, segment TEXT NOT NULL);\n"
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id), env TEXT NOT NULL);\n"
        "CREATE INDEX idx_acc_org ON accounts(org_id);\n"
        "CREATE TABLE regions (id INTEGER PRIMARY KEY, code TEXT NOT NULL);\n"
        "CREATE TABLE services (id INTEGER PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL);\n"
        "CREATE TABLE resources (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id), service_id INTEGER NOT NULL REFERENCES services(id), region_id INTEGER NOT NULL REFERENCES regions(id), sku TEXT NOT NULL);\n"
        "CREATE INDEX idx_res_acc ON resources(account_id);\n"
        "CREATE TABLE usage_records (id INTEGER PRIMARY KEY, resource_id INTEGER NOT NULL REFERENCES resources(id), bill_hr INTEGER NOT NULL, cents INTEGER NOT NULL);\n"
        "CREATE INDEX idx_use_res ON usage_records(resource_id);\n"
        "CREATE TABLE budgets (id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id), cap_cents INTEGER NOT NULL);\n"
        "CREATE INDEX idx_bdg_org ON budgets(org_id);\n"
        "CREATE TABLE anomalies (id INTEGER PRIMARY KEY, resource_id INTEGER NOT NULL REFERENCES resources(id), severity TEXT NOT NULL, spike_cents INTEGER NOT NULL);\n"
        "CREATE INDEX idx_anom_sev ON anomalies(severity);\n"
        "CREATE TABLE cost_tags (id INTEGER PRIMARY KEY, resource_id INTEGER NOT NULL REFERENCES resources(id), tag_val TEXT NOT NULL);\n"
        "CREATE INDEX idx_tag_res ON cost_tags(resource_id);"
    )
    t16 = {
        "orgs": {"columns": ["id", "slug", "segment"], "rows": [[i, f"org-{i:03d}", ["ent", "mid", "smb"][i % 3]] for i in range(1, 151)]},
        "accounts": {"columns": ["id", "org_id", "env"], "rows": [[i, ((i - 1) % 150) + 1, "prod" if i % 2 == 0 else "stage"] for i in range(1, 181)]},
        "regions": {"columns": ["id", "code"], "rows": [[i, f"reg-{i:03d}"] for i in range(1, 151)]},
        "services": {"columns": ["id", "name", "unit"], "rows": [[i, f"svc-{i:03d}", ["vcpu", "gb", "req"][i % 3]] for i in range(1, 151)]},
        "resources": {"columns": ["id", "account_id", "service_id", "region_id", "sku"], "rows": [[i, ((i - 1) % 180) + 1, ((i - 1) % 150) + 1, ((i - 1) % 150) + 1, f"SKU-{i:04d}"] for i in range(1, 341)]},
        "usage_records": {"columns": ["id", "resource_id", "bill_hr", "cents"], "rows": [
            [i,
             18 if i <= 6 else (((i * 5) % 310) + 25),
             [1, 1, 2, 2, 3, 4][i - 1] if i <= 6 else ((i % 24) + 1),
             [150, 220, 180, 260, 140, 310][i - 1] if i <= 6 else (50 + (i * 13) % 400)]
            for i in range(1, 561)
        ]},
        "budgets": {"columns": ["id", "org_id", "cap_cents"], "rows": [[i, ((i - 1) % 150) + 1, 5000 + (i % 5) * 1000] for i in range(1, 151)]},
        "anomalies": {"columns": ["id", "resource_id", "severity", "spike_cents"], "rows": [
            [i,
             [18, 63, 121, 188, 254][(i - 1) % 5] if i <= 5 else ([29, 77, 142, 209, 275][(i - 6) % 5] if i <= 10 else ((i * 7) % 300) + 30),
             "p0" if i <= 5 else ("p1" if i <= 10 else "p2"),
             800 + (i * 95) % 900]
            for i in range(1, 241)
        ]},
        "cost_tags": {"columns": ["id", "resource_id", "tag_val"], "rows": [[i, ((i - 1) % 340) + 1, f"team-{i % 8}"] for i in range(1, 191)]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-od-fin-anom-p0", family="wave12b-sql-od-cloud-finops", schema=s16, tables=t16,
            query=(
                "SELECT a.id, r.sku, s.name AS svc, acc.env, a.spike_cents "
                "FROM anomalies a JOIN resources r ON r.id = a.resource_id "
                "JOIN services s ON s.id = r.service_id JOIN accounts acc ON acc.id = r.account_id "
                "WHERE a.severity = 'p0' ORDER BY a.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-fin-sev", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["anomalies", "idx_anom_sev", {"severity": "p0"}]},
                    {"operation": "db.table_stats", "arguments": ["resources"]},
                    {"operation": "db.table_stats", "arguments": ["services"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["resources", "PRIMARY", {"id": {"$from_prev_values": {"table": "anomalies", "column": "resource_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["services", "PRIMARY", {"id": {"$from_prev_values": {"table": "resources", "column": "service_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["accounts", "PRIMARY", {"id": {"$from_prev_values": {"table": "resources", "column": "account_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-fin-anom-p1", family="wave12b-sql-od-cloud-finops", schema=s16, tables=t16,
            query=(
                "SELECT a.id, r.sku, s.name AS svc, acc.env, a.spike_cents "
                "FROM anomalies a JOIN resources r ON r.id = a.resource_id "
                "JOIN services s ON s.id = r.service_id JOIN accounts acc ON acc.id = r.account_id "
                "WHERE a.severity = 'p1' ORDER BY a.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-fin-sev", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["anomalies", "idx_anom_sev", {"severity": "p1"}]},
                    {"operation": "db.table_stats", "arguments": ["resources"]},
                    {"operation": "db.table_stats", "arguments": ["services"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["resources", "PRIMARY", {"id": {"$from_prev_values": {"table": "anomalies", "column": "resource_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["services", "PRIMARY", {"id": {"$from_prev_values": {"table": "resources", "column": "service_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["accounts", "PRIMARY", {"id": {"$from_prev_values": {"table": "resources", "column": "account_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-fin-excl-cur", family="wave12b-sql-od-cloud-finops", schema=s16, tables=t16,
            query=(
                "SELECT u.id, u.bill_hr, u.cents, "
                "COALESCE(SUM(u.cents) OVER (ORDER BY u.bill_hr RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE CURRENT ROW), 0) AS other_cents "
                "FROM usage_records u WHERE u.resource_id = 18 ORDER BY u.bill_hr, u.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-fin-excl", features=["ondemand-db", "batched-tool-calls", "window-exclude", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["usage_records", "idx_use_res", {"resource_id": 18}]},
                    {"operation": "db.index_lookup", "arguments": ["resources", "PRIMARY", {"id": 18}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-fin-excl-grp", family="wave12b-sql-od-cloud-finops", schema=s16, tables=t16,
            query=(
                "SELECT u.id, u.bill_hr, u.cents, "
                "COALESCE(SUM(u.cents) OVER (ORDER BY u.bill_hr RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE GROUP), 0) AS other_cents "
                "FROM usage_records u WHERE u.resource_id = 18 ORDER BY u.bill_hr, u.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-fin-excl", features=["ondemand-db", "batched-tool-calls", "window-exclude", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["usage_records", "idx_use_res", {"resource_id": 18}]},
                    {"operation": "db.index_lookup", "arguments": ["resources", "PRIMARY", {"id": 18}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-fin-having-lo", family="wave12b-sql-od-cloud-finops", schema=s16, tables=t16,
            query=(
                "SELECT u.bill_hr, COUNT(*) AS rows_cnt, SUM(u.cents) AS hr_cents "
                "FROM usage_records u WHERE u.resource_id = 18 "
                "GROUP BY u.bill_hr HAVING SUM(u.cents) >= 200 ORDER BY u.bill_hr;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-fin-having", features=["ondemand-db", "batched-tool-calls", "having"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["usage_records", "idx_use_res", {"resource_id": 18}]},
                    {"operation": "db.table_stats", "arguments": ["usage_records"]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-fin-having-hi", family="wave12b-sql-od-cloud-finops", schema=s16, tables=t16,
            query=(
                "SELECT u.bill_hr, COUNT(*) AS rows_cnt, SUM(u.cents) AS hr_cents "
                "FROM usage_records u WHERE u.resource_id = 18 "
                "GROUP BY u.bill_hr HAVING SUM(u.cents) >= 350 ORDER BY u.bill_hr;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-fin-having", features=["ondemand-db", "batched-tool-calls", "having"], tier=4, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["usage_records", "idx_use_res", {"resource_id": 18}]},
                    {"operation": "db.table_stats", "arguments": ["usage_records"]},
                ],
            ],
        ),
    ])

    # --- Schema 17: Agricultural Supply & Quality Traceability (10 tables, 150-600 rows/table) ---
    s17 = (
        "CREATE TABLE coops (id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL);\n"
        "CREATE TABLE farms (id INTEGER PRIMARY KEY, coop_id INTEGER NOT NULL REFERENCES coops(id), name TEXT NOT NULL);\n"
        "CREATE INDEX idx_farms_coop ON farms(coop_id);\n"
        "CREATE TABLE fields (id INTEGER PRIMARY KEY, farm_id INTEGER NOT NULL REFERENCES farms(id), acres INTEGER NOT NULL);\n"
        "CREATE INDEX idx_fields_farm ON fields(farm_id);\n"
        "CREATE TABLE crops (id INTEGER PRIMARY KEY, variety TEXT NOT NULL, base_price INTEGER NOT NULL);\n"
        "CREATE TABLE harvest_lots (id INTEGER PRIMARY KEY, field_id INTEGER NOT NULL REFERENCES fields(id), crop_id INTEGER NOT NULL REFERENCES crops(id), harvest_day INTEGER NOT NULL, tons INTEGER NOT NULL);\n"
        "CREATE INDEX idx_hlot_field ON harvest_lots(field_id);\n"
        "CREATE TABLE silos (id INTEGER PRIMARY KEY, coop_id INTEGER NOT NULL REFERENCES coops(id), cap_tons INTEGER NOT NULL);\n"
        "CREATE TABLE buyers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, tier TEXT NOT NULL);\n"
        "CREATE TABLE agri_shipments (id INTEGER PRIMARY KEY, lot_id INTEGER NOT NULL REFERENCES harvest_lots(id), buyer_id INTEGER NOT NULL REFERENCES buyers(id), silo_id INTEGER NOT NULL REFERENCES silos(id), tons INTEGER NOT NULL);\n"
        "CREATE INDEX idx_aship_lot ON agri_shipments(lot_id);\n"
        "CREATE TABLE quality_tests (id INTEGER PRIMARY KEY, lot_id INTEGER NOT NULL REFERENCES harvest_lots(id), outcome TEXT NOT NULL, moisture_pct INTEGER NOT NULL);\n"
        "CREATE INDEX idx_qtest_out ON quality_tests(outcome);\n"
        "CREATE TABLE certifications (id INTEGER PRIMARY KEY, farm_id INTEGER NOT NULL REFERENCES farms(id), std_code TEXT NOT NULL);\n"
        "CREATE INDEX idx_cert_farm ON certifications(farm_id);"
    )
    t17 = {
        "coops": {"columns": ["id", "name", "region"], "rows": [[i, f"Coop-{i:03d}", ["midwest", "plains", "valley"][i % 3]] for i in range(1, 151)]},
        "farms": {"columns": ["id", "coop_id", "name"], "rows": [[i, ((i - 1) % 150) + 1, f"Farm-{i:03d}"] for i in range(1, 191)]},
        "fields": {"columns": ["id", "farm_id", "acres"], "rows": [[i, ((i - 1) % 190) + 1, 20 + (i * 7) % 180] for i in range(1, 241)]},
        "crops": {"columns": ["id", "variety", "base_price"], "rows": [[i, f"Var-{i:03d}", 180 + (i * 11) % 140] for i in range(1, 151)]},
        "harvest_lots": {"columns": ["id", "field_id", "crop_id", "harvest_day", "tons"], "rows": [
            [i,
             9 if i <= 6 else (((i * 3) % 220) + 15),
             ((i - 1) % 150) + 1,
             [5, 5, 7, 10, 10, 14][i - 1] if i <= 6 else ((i % 30) + 1),
             [35, 42, 28, 50, 38, 45][i - 1] if i <= 6 else (20 + (i * 5) % 80)]
            for i in range(1, 591)
        ]},
        "silos": {"columns": ["id", "coop_id", "cap_tons"], "rows": [[i, ((i - 1) % 150) + 1, 500 + (i % 5) * 100] for i in range(1, 161)]},
        "buyers": {"columns": ["id", "name", "tier"], "rows": [[i, f"Mill-{i:03d}", "tier1" if i % 4 == 0 else "tier2"] for i in range(1, 155)]},
        "agri_shipments": {"columns": ["id", "lot_id", "buyer_id", "silo_id", "tons"], "rows": [[i, ((i - 1) % 590) + 1, ((i - 1) % 154) + 1, ((i - 1) % 160) + 1, 10 + (i % 30)] for i in range(1, 311)]},
        "quality_tests": {"columns": ["id", "lot_id", "outcome", "moisture_pct"], "rows": [
            [i,
             [12, 68, 133, 215, 340][(i - 1) % 5] if i <= 5 else ([22, 85, 160, 260, 380][(i - 6) % 5] if i <= 10 else ((i * 5) % 520) + 50),
             "rejected" if i <= 5 else ("retest" if i <= 10 else "passed"),
             22 + (i % 5) if i <= 5 else (17 + (i % 3) if i <= 10 else 12 + (i % 4))]
            for i in range(1, 281)
        ]},
        "certifications": {"columns": ["id", "farm_id", "std_code"], "rows": [
            [i,
             51 if i == 1 else (143 if i == 2 else ((i * 3) % 140) + 50),
             "ORG-2026" if i % 2 == 0 else "GAP-2026"]
            for i in range(1, 165)
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="w12b-sql-od-agri-rejected", family="wave12b-sql-od-agri-supply", schema=s17, tables=t17,
            query=(
                "SELECT qt.id, f.name AS farm, cr.variety, hl.tons, qt.moisture_pct "
                "FROM quality_tests qt JOIN harvest_lots hl ON hl.id = qt.lot_id "
                "JOIN fields fl ON fl.id = hl.field_id JOIN farms f ON f.id = fl.farm_id "
                "JOIN crops cr ON cr.id = hl.crop_id "
                "WHERE qt.outcome = 'rejected' ORDER BY qt.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-agri-outcome", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["quality_tests", "idx_qtest_out", {"outcome": "rejected"}]},
                    {"operation": "db.table_stats", "arguments": ["harvest_lots"]},
                    {"operation": "db.table_stats", "arguments": ["fields"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["harvest_lots", "PRIMARY", {"id": {"$from_prev_values": {"table": "quality_tests", "column": "lot_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["fields", "PRIMARY", {"id": {"$from_prev_values": {"table": "harvest_lots", "column": "field_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["crops", "PRIMARY", {"id": {"$from_prev_values": {"table": "harvest_lots", "column": "crop_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["farms", "PRIMARY", {"id": {"$from_prev_values": {"table": "fields", "column": "farm_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-agri-retest", family="wave12b-sql-od-agri-supply", schema=s17, tables=t17,
            query=(
                "SELECT qt.id, f.name AS farm, cr.variety, hl.tons, qt.moisture_pct "
                "FROM quality_tests qt JOIN harvest_lots hl ON hl.id = qt.lot_id "
                "JOIN fields fl ON fl.id = hl.field_id JOIN farms f ON f.id = fl.farm_id "
                "JOIN crops cr ON cr.id = hl.crop_id "
                "WHERE qt.outcome = 'retest' ORDER BY qt.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-agri-outcome", features=["ondemand-db", "batched-tool-calls", "multi-join"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["quality_tests", "idx_qtest_out", {"outcome": "retest"}]},
                    {"operation": "db.table_stats", "arguments": ["harvest_lots"]},
                    {"operation": "db.table_stats", "arguments": ["fields"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["harvest_lots", "PRIMARY", {"id": {"$from_prev_values": {"table": "quality_tests", "column": "lot_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["fields", "PRIMARY", {"id": {"$from_prev_values": {"table": "harvest_lots", "column": "field_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["crops", "PRIMARY", {"id": {"$from_prev_values": {"table": "harvest_lots", "column": "crop_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["farms", "PRIMARY", {"id": {"$from_prev_values": {"table": "fields", "column": "farm_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-agri-win-rows", family="wave12b-sql-od-agri-supply", schema=s17, tables=t17,
            query=(
                "SELECT hl.id, hl.harvest_day, hl.tons, "
                "SUM(hl.tons) OVER (ORDER BY hl.harvest_day ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_tons "
                "FROM harvest_lots hl WHERE hl.field_id = 9 ORDER BY hl.harvest_day, hl.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-agri-win", features=["ondemand-db", "batched-tool-calls", "window-rows", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["harvest_lots", "idx_hlot_field", {"field_id": 9}]},
                    {"operation": "db.index_lookup", "arguments": ["fields", "PRIMARY", {"id": 9}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-agri-win-range", family="wave12b-sql-od-agri-supply", schema=s17, tables=t17,
            query=(
                "SELECT hl.id, hl.harvest_day, hl.tons, "
                "SUM(hl.tons) OVER (ORDER BY hl.harvest_day RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_tons "
                "FROM harvest_lots hl WHERE hl.field_id = 9 ORDER BY hl.harvest_day, hl.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-agri-win", features=["ondemand-db", "batched-tool-calls", "window-range", "ties"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["harvest_lots", "idx_hlot_field", {"field_id": 9}]},
                    {"operation": "db.index_lookup", "arguments": ["fields", "PRIMARY", {"id": 9}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-agri-cert-inner", family="wave12b-sql-od-agri-supply", schema=s17, tables=t17,
            query=(
                "SELECT f.id AS farm_id, f.name, COUNT(DISTINCT c.std_code) AS cert_cnt "
                "FROM quality_tests qt JOIN harvest_lots hl ON hl.id = qt.lot_id "
                "JOIN fields fl ON fl.id = hl.field_id JOIN farms f ON f.id = fl.farm_id "
                "INNER JOIN certifications c ON c.farm_id = f.id "
                "WHERE qt.outcome = 'rejected' GROUP BY f.id, f.name ORDER BY f.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-agri-cert", features=["ondemand-db", "batched-tool-calls", "join", "count-distinct"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["quality_tests", "idx_qtest_out", {"outcome": "rejected"}]},
                    {"operation": "db.table_stats", "arguments": ["certifications"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["harvest_lots", "PRIMARY", {"id": {"$from_prev_values": {"table": "quality_tests", "column": "lot_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["fields", "PRIMARY", {"id": {"$from_prev_values": {"table": "harvest_lots", "column": "field_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["farms", "PRIMARY", {"id": {"$from_prev_values": {"table": "fields", "column": "farm_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["certifications", "idx_cert_farm", {"farm_id": {"$from_prev_values": {"table": "fields", "column": "farm_id"}}}]},
                ],
            ],
        ),
        _mk_task(
            tid="w12b-sql-od-agri-cert-left", family="wave12b-sql-od-agri-supply", schema=s17, tables=t17,
            query=(
                "SELECT f.id AS farm_id, f.name, COUNT(DISTINCT c.std_code) AS cert_cnt "
                "FROM quality_tests qt JOIN harvest_lots hl ON hl.id = qt.lot_id "
                "JOIN fields fl ON fl.id = hl.field_id JOIN farms f ON f.id = fl.farm_id "
                "LEFT JOIN certifications c ON c.farm_id = f.id "
                "WHERE qt.outcome = 'rejected' GROUP BY f.id, f.name ORDER BY f.id;"
            ),
            bucket="ondemand-large", pair_id="w12b-od-agri-cert", features=["ondemand-db", "batched-tool-calls", "left-join", "count-distinct"], tier=5, sql_mode="ondemand",
            teacher_batches=[
                [
                    {"operation": "db.index_lookup", "arguments": ["quality_tests", "idx_qtest_out", {"outcome": "rejected"}]},
                    {"operation": "db.table_stats", "arguments": ["certifications"]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["harvest_lots", "PRIMARY", {"id": {"$from_prev_values": {"table": "quality_tests", "column": "lot_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["fields", "PRIMARY", {"id": {"$from_prev_values": {"table": "harvest_lots", "column": "field_id"}}}]},
                ],
                [
                    {"operation": "db.index_lookup", "arguments": ["farms", "PRIMARY", {"id": {"$from_prev_values": {"table": "fields", "column": "farm_id"}}}]},
                    {"operation": "db.index_lookup", "arguments": ["certifications", "idx_cert_farm", {"farm_id": {"$from_prev_values": {"table": "fields", "column": "farm_id"}}}]},
                ],
            ],
        ),
    ])

    return tasks


def build_all_wave12b_sql_tasks() -> list[dict[str, Any]]:
    return [
        *build_window_edge_tasks(),
        *build_stateful_edge_tasks(),
        *build_ondemand_large_tasks(),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Run audit_sql_supervision without writing files.")
    args = parser.parse_args(argv)

    from tinker_sql.execution import audit_sql_supervision

    tasks = build_all_wave12b_sql_tasks()
    res = audit_sql_supervision(tasks, {"formats": ["compact"]})
    non_outcome_div = [p for p in res["causalPairs"] if not p["outcomeDiverged"]]
    summary = {
        "totalTasks": len(tasks),
        "uniqueFamilies": len({t["family"] for t in tasks}),
        "buckets": {
            b: sum(1 for t in tasks if t["metadata"]["bucket"] == b)
            for b in ("window-edge", "stateful-edge", "ondemand-large")
        },
        "valid": res["valid"],
        "allReplayed": res["allReplayed"],
        "causalPairsTotal": len(res["causalPairs"]),
        "causalPairsOutcomeDiverged": sum(1 for p in res["causalPairs"] if p["outcomeDiverged"]),
        "nonOutcomeDiverged": non_outcome_div,
    }
    print(json.dumps(summary, indent=2))
    if not res["valid"] or non_outcome_div:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
