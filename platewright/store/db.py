"""The database: one SQLite file, migrated on open."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from platewright.core.mix import ANY, UNLINKED, fit_mix, good_by_model
from platewright.core.plan import ActivePlate, Demand, RunTotals
from platewright.core.plates import Model, PlateCheck
from platewright.core.runs import SyncedRun, VersionRef
from platewright.core.settings import Settings

MIGRATIONS = ["schema_001.sql", "schema_002.sql", "schema_003.sql"]


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class PlateRow:
    id: int
    code: str
    description: str
    active: bool
    version_id: int
    version: int
    sha256: str
    bambuddy_file_id: int | None
    units: int
    objects: int
    hours: float
    grams: float
    color_changes: int
    filaments: dict
    printer_model: str
    nozzle: str
    warnings: list
    registered_at: str
    registered_by: str
    mix: dict  # model slug (UNLINKED) -> parts

    @property
    def min_per_unit(self) -> float:
        return round(self.hours * 60 / self.units, 1) if self.units else 0.0

    @property
    def g_per_unit(self) -> float:
        return round(self.grams / self.units, 2) if self.units else 0.0


@dataclass(frozen=True)
class RunRow:
    id: int
    bambuddy_run_id: str | None
    archive_id: int | None
    plate_code: str
    version: int
    date: str
    printer: str
    outcome: str
    source: str
    verdict: str
    hours: float
    grams: float
    planned: int
    good_by_model: dict
    matched_by_name: bool
    notes: str
    planned_by_model: dict = None  # type: ignore[assignment]
    failures: dict = None  # type: ignore[assignment]
    reviewed_at: str | None = None
    reviewed_by: str = ""
    aborted_pct: int | None = None
    version_id: int = 0

    @property
    def good(self) -> int:
        return sum(self.good_by_model.values())


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._db.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        self.migrate()

    def close(self) -> None:
        self._db.close()

    # -- plumbing ---------------------------------------------------------------------------

    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def tx(self):
        store = self

        class _Tx:
            def __enter__(self):
                store._lock.acquire()
                try:
                    store._db.execute("BEGIN IMMEDIATE")
                except BaseException:
                    store._lock.release()
                    raise
                return store._db

            def __exit__(self, exc_type, *_):
                try:
                    if exc_type:
                        store._db.execute("ROLLBACK")
                    else:
                        try:
                            store._db.execute("COMMIT")
                        except BaseException:
                            if store._db.in_transaction:
                                store._db.execute("ROLLBACK")
                            raise
                finally:
                    store._lock.release()

        return _Tx()

    def migrate(self) -> None:
        with self._lock:
            current = self._db.execute("PRAGMA user_version").fetchone()[0]
            for n, name in enumerate(MIGRATIONS, start=1):
                if n <= current:
                    continue
                sql = resources.files("platewright.store").joinpath(name).read_text()
                self._db.executescript(f"BEGIN; {sql}; PRAGMA user_version = {n}; COMMIT;")

    # -- settings and sync state ------------------------------------------------------------

    def settings_values(self) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in self.q("SELECT key, value FROM settings")}

    def settings(self) -> Settings:
        return Settings.from_values(self.settings_values())

    def set_settings(self, values: dict) -> None:
        with self.tx() as db:
            for k, v in values.items():
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                           "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (k, json.dumps(v)))

    def seed_settings(self, values: dict) -> bool:
        """Settings from a seed file, only into an empty table (the Settings page owns them after)."""
        if self.one("SELECT 1 FROM settings LIMIT 1"):
            return False
        self.set_settings(values)
        return True

    def state(self, key: str, default=None):
        r = self.one("SELECT value FROM sync_state WHERE key = ?", key)
        return json.loads(r["value"]) if r else default

    def set_state(self, key: str, value) -> None:
        self.q("INSERT INTO sync_state (key, value) VALUES (?, ?) "
               "ON CONFLICT (key) DO UPDATE SET value = excluded.value", key, json.dumps(value))

    # -- models -------------------------------------------------------------------------------

    def models(self) -> list[sqlite3.Row]:
        return self.q("SELECT m.*, (SELECT group_concat(alias, char(31)) FROM model_aliases a "
                      "WHERE a.model_id = m.id) AS aliases FROM models m ORDER BY lower(m.name)")

    def core_models(self) -> list[Model]:
        return [Model(slug=r["slug"], name=r["name"], status=r["status"], distribution_ok=r["distribution_ok"],
                      parts_per_unit=r["parts_per_unit"], ref=r["ref"],
                      aliases=tuple((r["aliases"] or "").split("\x1f")) if r["aliases"] else ())
                for r in self.models()]

    def add_model(self, slug: str, name: str, *, by: str = "", aliases: tuple[str, ...] = (), **fields) -> int:
        cols = ["slug", "name", "created_at", "created_by", *fields]
        with self.tx() as db:
            cur = db.execute(f"INSERT INTO models ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                             (slug, name, now(), by, *fields.values()))
            for a in dict.fromkeys(a.strip() for a in aliases if a.strip()):
                db.execute("INSERT INTO model_aliases (model_id, alias) VALUES (?, ?)", (cur.lastrowid, a))
            return cur.lastrowid

    # -- plates -------------------------------------------------------------------------------

    def _mix(self, version_id: int) -> dict:
        rows = self.q("SELECT m.slug, x.units FROM plate_mix x LEFT JOIN models m ON m.id = x.model_id "
                      "WHERE x.plate_version_id = ?", version_id)
        mix: dict[str, int] = {}
        for r in rows:
            k = r["slug"] or UNLINKED
            mix[k] = mix.get(k, 0) + r["units"]
        return mix

    def _plate_row(self, r: sqlite3.Row) -> PlateRow:
        return PlateRow(
            id=r["plate_id"], code=r["code"], description=r["description"], active=bool(r["active"]),
            version_id=r["id"], version=r["version"], sha256=r["sha256"], bambuddy_file_id=r["bambuddy_file_id"],
            units=r["units"], objects=r["objects"], hours=r["hours"], grams=r["grams"],
            color_changes=r["color_changes"], filaments=json.loads(r["filaments"]),
            printer_model=r["printer_model"], nozzle=r["nozzle"], warnings=json.loads(r["warnings"]),
            registered_at=r["registered_at"], registered_by=r["registered_by"],
            mix=fit_mix(self._mix(r["id"]), r["units"]))

    def plates(self, active_only: bool = False) -> list[PlateRow]:
        rows = self.q("SELECT v.*, p.code, p.description, p.active FROM plates p "
                      "JOIN plate_versions v ON v.id = p.current_version_id "
                      + ("WHERE p.active = 1 " if active_only else "") + "ORDER BY p.active DESC, p.code")
        return [self._plate_row(r) for r in rows]

    def plate_versions(self, code: str) -> list[PlateRow]:
        rows = self.q("SELECT v.*, p.code, p.description, p.active FROM plates p "
                      "JOIN plate_versions v ON v.plate_id = p.id WHERE p.code = ? ORDER BY v.version DESC", code)
        return [self._plate_row(r) for r in rows]

    def register_plate(self, code: str, check: PlateCheck, *, sha256: str, printer_model: str = "",
                       printer_model_id: str = "", nozzle: str = "", objects: int | None = None,
                       file_path: str = "", bambuddy_file_id: int | None = None, description: str | None = None,
                       by: str = "") -> int:
        """Lock a checked plate as the next version of ``code``. Returns the version id."""
        if not check.ok:
            raise ValueError("a plate with blockers can't be locked")
        model_ids = {r["slug"]: r["id"] for r in self.q("SELECT id, slug FROM models")}
        with self.tx() as db:
            p = db.execute("SELECT id FROM plates WHERE code = ?", (code,)).fetchone()
            if p is None:
                pid = db.execute("INSERT INTO plates (code, description) VALUES (?, ?)",
                                 (code, description or "")).lastrowid
            else:
                pid = p["id"]
                if description is not None:
                    db.execute("UPDATE plates SET description = ? WHERE id = ?", (description, pid))
            version = db.execute("SELECT coalesce(max(version), 0) + 1 FROM plate_versions WHERE plate_id = ?",
                                 (pid,)).fetchone()[0]
            vid = db.execute(
                "INSERT INTO plate_versions (plate_id, version, sha256, bambuddy_file_id, file_path, units, "
                "objects, hours, grams, color_changes, filaments, printer_model, printer_model_id, nozzle, "
                "warnings, registered_at, registered_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, version, sha256, bambuddy_file_id, file_path, check.units,
                 objects if objects is not None else sum(check.objects_by_model.values()) + sum(check.unmatched.values()),
                 check.hours, check.grams, check.color_changes, json.dumps(check.filaments), printer_model,
                 printer_model_id, nozzle, json.dumps(check.warnings), now(), by)).lastrowid
            for slug, units in check.model_units.items():
                objs = check.objects_by_model.get(slug, 0) if slug != UNLINKED else sum(check.unmatched.values())
                db.execute("INSERT INTO plate_mix (plate_version_id, model_id, units, objects) VALUES (?, ?, ?, ?)",
                           (vid, model_ids.get(slug), units, objs))
            db.execute("UPDATE plates SET current_version_id = ?, active = 1 WHERE id = ?", (vid, pid))
            return vid

    def version_refs(self) -> tuple[dict[str, VersionRef], dict[str, VersionRef]]:
        """For sync: every version by fingerprint, and each active plate's current version by code."""
        rows = self.q("SELECT v.*, p.code, p.active, p.current_version_id FROM plate_versions v "
                      "JOIN plates p ON p.id = v.plate_id")
        by_hash, current = {}, {}
        for r in rows:
            ref = VersionRef(version_id=r["id"], plate_code=r["code"], version=r["version"], sha256=r["sha256"],
                             hours=r["hours"], grams=r["grams"], filaments=json.loads(r["filaments"]))
            by_hash[r["sha256"]] = ref
            if r["active"] and r["current_version_id"] == r["id"]:
                current[r["code"]] = ref
        return by_hash, current

    def first_registration(self) -> str | None:
        r = self.one("SELECT min(registered_at) AS d FROM plate_versions")
        return r["d"][:10] if r and r["d"] else None

    # -- runs ---------------------------------------------------------------------------------

    def upsert_synced(self, run: SyncedRun) -> str:
        """Store a run from Bambuddy's print log: 'new', 'updated', 'linked' (to the same print
        entered by hand) or 'unchanged'. Hand-entered counts are never overwritten."""
        with self.tx() as db:
            row = db.execute("SELECT * FROM runs WHERE bambuddy_run_id = ?", (run.bambuddy_run_id,)).fetchone()
            if row is None:
                twin = db.execute(
                    "SELECT r.id FROM runs r JOIN plate_versions v ON v.id = r.plate_version_id "
                    "WHERE r.bambuddy_run_id IS NULL AND r.source = 'manual' AND r.date = ? AND r.printer = ? "
                    "AND v.plate_id = (SELECT plate_id FROM plate_versions WHERE id = ?) ORDER BY r.id LIMIT 1",
                    (run.date, run.printer, run.version_id)).fetchone()
                if twin:
                    db.execute("UPDATE runs SET bambuddy_run_id = ?, bambuddy_archive_id = ? WHERE id = ?",
                               (run.bambuddy_run_id, run.archive_id, twin["id"]))
                    return "linked"
                db.execute(
                    "INSERT INTO runs (bambuddy_run_id, bambuddy_archive_id, plate_version_id, date, printer, "
                    "outcome, source, hours, grams, filaments, aborted_pct, verdict, matched_by_name, notes, synced_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'bambuddy', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run.bambuddy_run_id, run.archive_id, run.version_id, run.date, run.printer, run.outcome, run.hours, run.grams,
                     json.dumps(run.filaments), run.aborted_pct, run.verdict, int(run.matched_by_name), run.notes,
                     now()))
                return "new"
            if row["source"] != "bambuddy":
                return "unchanged"
            # Matched by file name, a print resolves to the plate's *current* version; once a newer
            # version is locked that would move old prints to it. Keep the version it got first.
            version_id = row["plate_version_id"] if run.matched_by_name else run.version_id
            new = (version_id, run.date, run.printer, run.outcome, run.hours, run.grams,
                   json.dumps(run.filaments), run.aborted_pct, run.verdict, int(run.matched_by_name), run.archive_id)
            old = (row["plate_version_id"], row["date"], row["printer"], row["outcome"], row["hours"], row["grams"],
                   row["filaments"], row["aborted_pct"], row["verdict"], row["matched_by_name"],
                   row["bambuddy_archive_id"])
            if new == old:
                return "unchanged"
            db.execute("UPDATE runs SET plate_version_id = ?, date = ?, printer = ?, outcome = ?, hours = ?, "
                       "grams = ?, filaments = ?, aborted_pct = ?, verdict = ?, matched_by_name = ?, bambuddy_archive_id = ?, "
                       "synced_at = ? "
                       "WHERE id = ?", (*new, now(), row["id"]))
            if not row["notes"] and run.notes:
                db.execute("UPDATE runs SET notes = ? WHERE id = ?", (run.notes, row["id"]))
            return "updated"

    def _failures(self) -> dict[int, dict[str, int]]:
        out: dict[int, dict[str, int]] = {}
        for r in self.q("SELECT f.run_id, f.scope, f.count, m.slug FROM run_failures f "
                        "LEFT JOIN models m ON m.id = f.model_id"):
            key = {"any": ANY, "unlinked": UNLINKED}.get(r["scope"]) or r["slug"]
            out.setdefault(r["run_id"], {})[key] = out.get(r["run_id"], {}).get(key, 0) + r["count"]
        return out

    def runs(self, since: str | None = None, limit: int | None = None, plate_code: str | None = None) -> list[RunRow]:
        sql = ("SELECT r.*, v.version, v.units, v.id AS vid, p.code FROM runs r "
               "JOIN plate_versions v ON v.id = r.plate_version_id JOIN plates p ON p.id = v.plate_id")
        where, args = [], []
        if since:
            where.append("r.date >= ?")
            args.append(since)
        if plate_code:
            where.append("p.code = ?")
            args.append(plate_code)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY r.date DESC, r.id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        failures = self._failures()
        mixes: dict[int, dict] = {}
        out = []
        for r in self.q(sql, *args):
            if r["vid"] not in mixes:
                mixes[r["vid"]] = fit_mix(self._mix(r["vid"]), r["units"])
            planned = mixes[r["vid"]]
            out.append(RunRow(
                id=r["id"], bambuddy_run_id=r["bambuddy_run_id"], archive_id=r["bambuddy_archive_id"],
                plate_code=r["code"], version=r["version"],
                date=r["date"], printer=r["printer"], outcome=r["outcome"], source=r["source"], verdict=r["verdict"],
                hours=r["hours"], grams=r["grams"], planned=r["units"],
                good_by_model=good_by_model(planned, r["outcome"], failures.get(r["id"])),
                matched_by_name=bool(r["matched_by_name"]), notes=r["notes"], planned_by_model=planned,
                failures=failures.get(r["id"], {}), reviewed_at=r["reviewed_at"], reviewed_by=r["reviewed_by"],
                aborted_pct=r["aborted_pct"], version_id=r["vid"]))
        return out

    def run_totals(self, since: str | None = None) -> list[RunTotals]:
        rows = self.q("SELECT id, filaments FROM runs" + (" WHERE date >= ?" if since else ""), *([since] if since else []))
        fil = {r["id"]: json.loads(r["filaments"]) for r in rows}
        return [RunTotals(r.date, r.planned, r.good, r.hours, fil.get(r.id, {})) for r in self.runs(since)]

    def awaiting_verdict(self, days: int = 30, today: dt.date | None = None) -> list[RunRow]:
        """Finished production prints Bambuddy has no good / reject for yet."""
        since = ((today or dt.date.today()) - dt.timedelta(days=days)).isoformat()
        return [r for r in self.runs(since) if r.source == "bambuddy" and r.outcome == "ok" and not r.verdict]

    # -- stock and demand -----------------------------------------------------------------

    def stock(self) -> dict[str, dict[str, int]]:
        """Per model slug: made (good parts from runs), adjusted, out, on_hand."""
        made: dict[str, int] = {}
        for r in self.runs():
            for k, n in r.good_by_model.items():
                made[k] = made.get(k, 0) + n
        adjusted: dict[str, int] = {}
        out: dict[str, int] = {}
        for r in self.q("SELECT l.kind, l.qty, m.slug FROM ledger l LEFT JOIN models m ON m.id = l.model_id"):
            k = r["slug"] or UNLINKED
            target = out if r["kind"] == "out" else adjusted
            target[k] = target.get(k, 0) + r["qty"]
        keys = set(made) | set(adjusted) | set(out)
        return {k: {"made": made.get(k, 0), "adjusted": adjusted.get(k, 0), "out": out.get(k, 0),
                    "on_hand": made.get(k, 0) + adjusted.get(k, 0) - out.get(k, 0)} for k in keys}

    def open_demands(self) -> list[Demand]:
        needs: dict[int, dict] = {}
        for r in self.q("SELECT n.demand_id, n.qty, m.slug FROM demand_needs n JOIN models m ON m.id = n.model_id"):
            needs.setdefault(r["demand_id"], {})[r["slug"]] = r["qty"]
        return [Demand(id=r["id"], slug=r["slug"], name=r["name"], due=r["due"], target=r["target"],
                       needs=needs.get(r["id"], {}), kind=r["kind"])
                for r in self.q("SELECT * FROM demands WHERE status = 'open'")]

    def delivered(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for r in self.q("SELECT d.slug AS demand, m.slug, l.qty FROM ledger l JOIN demands d ON d.id = l.demand_id "
                        "LEFT JOIN models m ON m.id = l.model_id WHERE l.kind = 'out'"):
            d = out.setdefault(r["demand"], {})
            k = r["slug"] or UNLINKED
            d[k] = d.get(k, 0) + r["qty"]
        return out

    def active_plates(self) -> list[ActivePlate]:
        return [ActivePlate(p.code, p.units, p.hours, p.mix) for p in self.plates(active_only=True)]

    # -- writes (phase 2) -----------------------------------------------------------------

    def model(self, slug: str) -> sqlite3.Row | None:
        return next((r for r in self.models() if r["slug"] == slug), None)

    def update_model(self, slug: str, aliases: list[str] | None = None, **fields) -> None:
        allowed = {"name", "ref", "url", "designer", "license", "distribution_ok", "min_age", "small_parts",
                   "parts_per_unit", "bambuddy_file_id", "notes"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown model fields: {bad}")
        with self.tx() as db:
            mid = db.execute("SELECT id FROM models WHERE slug = ?", (slug,)).fetchone()["id"]
            if fields:
                db.execute(f"UPDATE models SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                           (*fields.values(), mid))
            if aliases is not None:
                db.execute("DELETE FROM model_aliases WHERE model_id = ?", (mid,))
                for a in dict.fromkeys(a.strip() for a in aliases if a.strip()):
                    db.execute("INSERT INTO model_aliases (model_id, alias) VALUES (?, ?)", (mid, a))

    def add_alias(self, slug: str, alias: str) -> None:
        self.q("INSERT OR IGNORE INTO model_aliases (model_id, alias) SELECT id, ? FROM models WHERE slug = ?",
               alias.strip(), slug)

    def qualify(self, slug: str, result: str, notes: str = "", by: str = "") -> None:
        with self.tx() as db:
            mid = db.execute("SELECT id FROM models WHERE slug = ?", (slug,)).fetchone()["id"]
            db.execute("INSERT INTO qualifications (model_id, result, notes, at, by) VALUES (?, ?, ?, ?, ?)",
                       (mid, result, notes, now(), by))
            db.execute("UPDATE models SET status = ? WHERE id = ?",
                       ("qualified" if result == "pass" else "failed-test", mid))

    def qualifications(self, slug: str) -> list[sqlite3.Row]:
        return self.q("SELECT q.* FROM qualifications q JOIN models m ON m.id = q.model_id WHERE m.slug = ? "
                      "ORDER BY q.at DESC", slug)

    def plate(self, code: str) -> PlateRow | None:
        versions = self.plate_versions(code)
        return versions[0] if versions else None

    def set_version_file(self, version_id: int, bambuddy_file_id: int | None) -> None:
        self.q("UPDATE plate_versions SET bambuddy_file_id = ? WHERE id = ?", bambuddy_file_id, version_id)

    def set_plate_active(self, code: str, active: bool) -> None:
        self.q("UPDATE plates SET active = ? WHERE code = ?", int(active), code)

    def to_review(self, days: int = 30, today: dt.date | None = None) -> list[RunRow]:
        """Finished good prints nobody has looked at yet: confirm all good, or record bad parts."""
        since = ((today or dt.date.today()) - dt.timedelta(days=days)).isoformat()
        return [r for r in self.runs(since) if r.outcome == "ok" and not r.reviewed_at]

    def run(self, run_id: int) -> RunRow | None:
        return next((r for r in self.runs() if r.id == run_id), None)

    def review_run(self, run_id: int, failures: dict[str, int], by: str) -> None:
        """Record bad parts on a run (replacing what was there) and mark it reviewed."""
        model_ids = {r["slug"]: r["id"] for r in self.q("SELECT id, slug FROM models")}
        with self.tx() as db:
            db.execute("DELETE FROM run_failures WHERE run_id = ?", (run_id,))
            for key, n in failures.items():
                if n <= 0:
                    continue
                scope = {ANY: "any", UNLINKED: "unlinked"}.get(key, "model")
                db.execute("INSERT INTO run_failures (run_id, model_id, scope, count) VALUES (?, ?, ?, ?)",
                           (run_id, model_ids.get(key) if scope == "model" else None, scope, n))
            db.execute("UPDATE runs SET reviewed_at = ?, reviewed_by = ? WHERE id = ?", (now(), by, run_id))

    def add_manual_run(self, version_id: int, date: str, printer: str, outcome: str, *, failures: dict | None = None,
                       aborted_pct: int | None = None, notes: str = "", by: str = "") -> int:
        v = self.one("SELECT hours, grams, filaments FROM plate_versions WHERE id = ?", version_id)
        if outcome == "aborted":
            if aborted_pct is None or not 0 <= aborted_pct < 100:
                raise ValueError("a run that stopped early needs how far it got, 0 to 99 %")
            frac = aborted_pct / 100
        else:
            frac = 1.0
        fil = {c: round(float(g) * frac, 1) for c, g in json.loads(v["filaments"]).items()}
        with self.tx() as db:
            rid = db.execute(
                "INSERT INTO runs (plate_version_id, date, printer, outcome, source, hours, grams, filaments, "
                "aborted_pct, notes, reviewed_at, reviewed_by) VALUES (?, ?, ?, ?, 'manual', ?, ?, ?, ?, ?, ?, ?)",
                (version_id, date, printer, outcome, round(v["hours"] * frac, 2), round(v["grams"] * frac, 1),
                 json.dumps(fil), aborted_pct, notes, now(), by)).lastrowid
        if failures:
            self.review_run(rid, failures, by)
        return rid

    def add_ledger(self, date: str, kind: str, model_slug: str | None, qty: int, *, demand_slug: str | None = None,
                   notes: str = "", by: str = "") -> None:
        with self.tx() as db:
            mid = None
            if model_slug and model_slug != UNLINKED:
                mid = db.execute("SELECT id FROM models WHERE slug = ?", (model_slug,)).fetchone()["id"]
            did = None
            if demand_slug:
                did = db.execute("SELECT id FROM demands WHERE slug = ?", (demand_slug,)).fetchone()["id"]
            db.execute("INSERT INTO ledger (date, kind, model_id, qty, demand_id, notes, by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (date, kind, mid, qty, did, notes, by))

    def ledger(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.q("SELECT l.*, m.slug, m.name AS model_name, d.slug AS demand_slug, d.name AS demand_name "
                      "FROM ledger l LEFT JOIN models m ON m.id = l.model_id LEFT JOIN demands d ON d.id = l.demand_id "
                      f"ORDER BY l.date DESC, l.id DESC LIMIT {int(limit)}")

    def demands(self) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM demands ORDER BY status = 'done', due, slug")

    def demand(self, slug: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM demands WHERE slug = ?", slug)

    def demand_needs(self, slug: str) -> dict[str, int]:
        return {r["slug"]: r["qty"] for r in self.q(
            "SELECT m.slug, n.qty FROM demand_needs n JOIN models m ON m.id = n.model_id "
            "JOIN demands d ON d.id = n.demand_id WHERE d.slug = ?", slug)}

    def save_demand(self, slug: str, *, name: str, kind: str, due: str, target: int, notes: str,
                    needs: dict[str, int], by: str = "") -> None:
        model_ids = {r["slug"]: r["id"] for r in self.q("SELECT id, slug FROM models")}
        with self.tx() as db:
            row = db.execute("SELECT id FROM demands WHERE slug = ?", (slug,)).fetchone()
            if row is None:
                did = db.execute("INSERT INTO demands (slug, kind, name, due, target, notes, created_at, created_by) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (slug, kind, name, due, target, notes, now(), by)).lastrowid
            else:
                did = row["id"]
                db.execute("UPDATE demands SET kind = ?, name = ?, due = ?, target = ?, notes = ? WHERE id = ?",
                           (kind, name, due, target, notes, did))
            db.execute("DELETE FROM demand_needs WHERE demand_id = ?", (did,))
            for s, n in needs.items():
                if n > 0:
                    db.execute("INSERT INTO demand_needs (demand_id, model_id, qty) VALUES (?, ?, ?)",
                               (did, model_ids[s], n))

    def set_demand_status(self, slug: str, status: str) -> None:
        self.q("UPDATE demands SET status = ? WHERE slug = ?", status, slug)

    def set_demand_project(self, slug: str, project_id: int | None) -> None:
        self.q("UPDATE demands SET bambuddy_project_id = ? WHERE slug = ?", project_id, slug)


    # -- request portal (schema 2) ----------------------------------------------------------

    def requesters(self) -> list[sqlite3.Row]:
        return self.q("SELECT r.*, (SELECT count(*) FROM requests q WHERE q.requester_id = r.id) AS requests "
                      "FROM requesters r ORDER BY r.active DESC, lower(r.name)")

    def requester(self, requester_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM requesters WHERE id = ?", requester_id)

    def requester_by_email(self, email: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM requesters WHERE email = ?", email.strip().lower())

    def add_requester(self, email: str, name: str, org: str = "", by: str = "") -> int:
        """Raises sqlite3.IntegrityError when the address is already on the list."""
        with self.tx() as db:
            return db.execute("INSERT INTO requesters (email, name, org, created_at, created_by) VALUES (?, ?, ?, ?, ?)",
                              (email.strip().lower(), name.strip(), org.strip(), now(), by)).lastrowid

    def update_requester(self, requester_id: int, *, name: str, org: str, active: bool) -> None:
        with self.tx() as db:
            db.execute("UPDATE requesters SET name = ?, org = ?, active = ? WHERE id = ?",
                       (name.strip(), org.strip(), int(active), requester_id))
            if not active:  # links already sent stop working too
                db.execute("DELETE FROM signin_tokens WHERE requester_id = ? AND used_at IS NULL", (requester_id,))

    def add_signin_token(self, requester_id: int, token_hash: str, expires_at: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM signin_tokens WHERE expires_at < ?", (now(),))
            db.execute("INSERT INTO signin_tokens (token_hash, requester_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                       (token_hash, requester_id, now(), expires_at))

    def signin_tokens_since(self, requester_id: int, since: str) -> int:
        return self.one("SELECT count(*) AS n FROM signin_tokens WHERE requester_id = ? AND created_at >= ?",
                        requester_id, since)["n"]

    def signin_token(self, token_hash: str) -> sqlite3.Row | None:
        """The requester a token is for, while it is unused, unexpired and the requester active."""
        return self.one("SELECT r.* FROM signin_tokens t JOIN requesters r ON r.id = t.requester_id "
                        "WHERE t.token_hash = ? AND t.used_at IS NULL AND t.expires_at > ? AND r.active = 1",
                        token_hash, now())

    def use_signin_token(self, token_hash: str) -> int | None:
        """Uses the token up; the requester's id, or None if it wasn't valid any more."""
        with self.tx() as db:
            row = db.execute("SELECT r.id FROM signin_tokens t JOIN requesters r ON r.id = t.requester_id "
                             "WHERE t.token_hash = ? AND t.used_at IS NULL AND t.expires_at > ? AND r.active = 1",
                             (token_hash, now())).fetchone()
            if row is None:
                return None
            db.execute("UPDATE signin_tokens SET used_at = ? WHERE token_hash = ?", (now(), token_hash))
            db.execute("UPDATE requesters SET last_signin_at = ? WHERE id = ?", (now(), row["id"]))
            return row["id"]

    _REQUEST_SELECT = ("SELECT q.*, r.name AS requester_name, r.org AS requester_org, r.email AS requester_email, "
                       "d.slug AS demand_slug, d.status AS demand_status, "
                       "(SELECT coalesce(sum(i.qty), 0) FROM request_items i WHERE i.request_id = q.id) AS total "
                       "FROM requests q JOIN requesters r ON r.id = q.requester_id "
                       "LEFT JOIN demands d ON d.id = q.demand_id ")

    def requests(self, *, status: str | None = None, requester_id: int | None = None) -> list[sqlite3.Row]:
        where, args = [], []
        if status:
            where.append("q.status = ?")
            args.append(status)
        if requester_id is not None:
            where.append("q.requester_id = ?")
            args.append(requester_id)
        sql = self._REQUEST_SELECT + (f"WHERE {' AND '.join(where)} " if where else "")
        return self.q(sql + "ORDER BY q.status != 'requested', q.created_at DESC, q.id DESC", *args)

    def request(self, request_id: int) -> sqlite3.Row | None:
        return self.one(self._REQUEST_SELECT + "WHERE q.id = ?", request_id)

    def request_items(self, request_id: int) -> dict[str, int]:
        return {r["slug"]: r["qty"] for r in self.q(
            "SELECT m.slug, i.qty FROM request_items i JOIN models m ON m.id = i.model_id "
            "WHERE i.request_id = ? ORDER BY lower(m.name)", request_id)}

    def add_request(self, requester_id: int, *, due: str, notes: str, items: dict[str, int]) -> int:
        model_ids = {r["slug"]: r["id"] for r in self.q("SELECT id, slug FROM models")}
        with self.tx() as db:
            rid = db.execute("INSERT INTO requests (requester_id, due, notes, created_at) VALUES (?, ?, ?, ?)",
                             (requester_id, due, notes, now())).lastrowid
            for slug, n in items.items():
                if n > 0:
                    db.execute("INSERT INTO request_items (request_id, model_id, qty) VALUES (?, ?, ?)",
                               (rid, model_ids[slug], n))
            return rid

    def cancel_request(self, request_id: int, requester_id: int) -> bool:
        """Only the requester's own request, and only while it waits for a reply."""
        with self.tx() as db:
            return db.execute("UPDATE requests SET status = 'cancelled', decided_at = ? "
                              "WHERE id = ? AND requester_id = ? AND status = 'requested'",
                              (now(), request_id, requester_id)).rowcount == 1

    def decline_request(self, request_id: int, reply: str, by: str) -> bool:
        with self.tx() as db:
            return db.execute("UPDATE requests SET status = 'declined', reply = ?, decided_at = ?, decided_by = ? "
                              "WHERE id = ? AND status = 'requested'", (reply, now(), by, request_id)).rowcount == 1

    def accept_request(self, request_id: int, *, slug: str, name: str, due: str, items: dict[str, int],
                       reply: str, by: str) -> bool:
        """Turns a waiting request into a demand of kind order, in one go. The items are what the
        operator agreed to, which may differ from what was asked."""
        model_ids = {r["slug"]: r["id"] for r in self.q("SELECT id, slug FROM models")}
        with self.tx() as db:
            q = db.execute("SELECT r.email FROM requests q JOIN requesters r ON r.id = q.requester_id "
                           "WHERE q.id = ? AND q.status = 'requested'", (request_id,)).fetchone()
            if q is None:
                return False
            did = db.execute("INSERT INTO demands (slug, kind, name, due, target, notes, created_at, created_by) "
                             "VALUES (?, 'order', ?, ?, 0, ?, ?, ?)",
                             (slug, name, due, f"Request #{request_id} from {q['email']}", now(), by)).lastrowid
            for s, n in items.items():  # request_items keep what was asked; the demand what was agreed
                if n > 0:
                    db.execute("INSERT INTO demand_needs (demand_id, model_id, qty) VALUES (?, ?, ?)",
                               (did, model_ids[s], n))
            db.execute("UPDATE requests SET status = 'accepted', reply = ?, demand_id = ?, due = ?, decided_at = ?, "
                       "decided_by = ? WHERE id = ?", (reply, did, due, now(), by, request_id))
            return True

    # -- model suggestions (schema 3) -------------------------------------------------------

    _SUGGESTION_SELECT = ("SELECT s.*, r.name AS requester_name, r.org AS requester_org, r.email AS requester_email, "
                          "m.slug AS model_slug, m.name AS model_name, m.status AS model_status "
                          "FROM suggestions s JOIN requesters r ON r.id = s.requester_id "
                          "LEFT JOIN models m ON m.id = s.model_id ")

    def suggestions(self, *, status: str | None = None, requester_id: int | None = None) -> list[sqlite3.Row]:
        where, args = [], []
        if status:
            where.append("s.status = ?")
            args.append(status)
        if requester_id is not None:
            where.append("s.requester_id = ?")
            args.append(requester_id)
        sql = self._SUGGESTION_SELECT + (f"WHERE {' AND '.join(where)} " if where else "")
        return self.q(sql + "ORDER BY s.status != 'suggested', s.created_at DESC, s.id DESC", *args)

    def suggestion(self, suggestion_id: int) -> sqlite3.Row | None:
        return self.one(self._SUGGESTION_SELECT + "WHERE s.id = ?", suggestion_id)

    def open_suggestions(self, requester_id: int) -> int:
        return self.one("SELECT count(*) AS n FROM suggestions WHERE requester_id = ? AND status IN ('suggested', 'added')",
                        requester_id)["n"]

    def add_suggestion(self, requester_id: int, *, url: str, title: str, description: str, qty: int,
                       due: str | None, mw: dict | None = None) -> int:
        mw = mw or {}
        with self.tx() as db:
            return db.execute(
                "INSERT INTO suggestions (requester_id, url, title, description, qty, due, mw_title, mw_designer, "
                "mw_license, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (requester_id, url, title, description, qty, due, mw.get("title", ""), mw.get("designer", ""),
                 mw.get("license", ""), now())).lastrowid

    def cancel_suggestion(self, suggestion_id: int, requester_id: int) -> bool:
        with self.tx() as db:
            return db.execute("UPDATE suggestions SET status = 'cancelled', decided_at = ? "
                              "WHERE id = ? AND requester_id = ? AND status = 'suggested'",
                              (now(), suggestion_id, requester_id)).rowcount == 1

    def decline_suggestion(self, suggestion_id: int, reply: str, by: str) -> bool:
        """A waiting suggestion, or one whose model was added but won't make it (failed test)."""
        with self.tx() as db:
            return db.execute("UPDATE suggestions SET status = 'declined', reply = ?, decided_at = ?, decided_by = ? "
                              "WHERE id = ? AND status IN ('suggested', 'added')",
                              (reply, now(), by, suggestion_id)).rowcount == 1

    def link_suggestion(self, suggestion_id: int, model_slug: str, reply: str, by: str) -> bool:
        with self.tx() as db:
            m = db.execute("SELECT id FROM models WHERE slug = ?", (model_slug,)).fetchone()
            if m is None:
                return False
            return db.execute("UPDATE suggestions SET status = 'added', model_id = ?, reply = ?, decided_at = ?, "
                              "decided_by = ? WHERE id = ? AND status = 'suggested'",
                              (m["id"], reply, now(), by, suggestion_id)).rowcount == 1

    def promote_suggestion(self, suggestion_id: int, catalog_slugs: set[str]) -> int | None:
        """Moves an added suggestion on once its model is in the catalog: to a request (when it asked
        for a quantity) or to available. Returns the new request's id (0 for available), or None when
        nothing changed, so a caller announces each suggestion once."""
        with self.tx() as db:
            s = db.execute("SELECT s.*, m.slug FROM suggestions s JOIN models m ON m.id = s.model_id "
                           "WHERE s.id = ? AND s.status = 'added'", (suggestion_id,)).fetchone()
            if s is None or s["slug"] not in catalog_slugs:
                return None
            if s["qty"] <= 0:
                db.execute("UPDATE suggestions SET status = 'available' WHERE id = ?", (suggestion_id,))
                return 0
            due = s["due"] or dt.date.today().isoformat()
            notes = f"From suggestion #{suggestion_id}" + (f": {s['description']}" if s["description"] else "")
            rid = db.execute("INSERT INTO requests (requester_id, due, notes, created_at) VALUES (?, ?, ?, ?)",
                             (s["requester_id"], due, notes[:1000], now())).lastrowid
            db.execute("INSERT INTO request_items (request_id, model_id, qty) VALUES (?, ?, ?)",
                       (rid, s["model_id"], s["qty"]))
            db.execute("UPDATE suggestions SET status = 'requested', request_id = ? WHERE id = ?", (rid, suggestion_id))
            return rid
