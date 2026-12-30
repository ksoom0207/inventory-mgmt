"""IDC 부품 재고 현황 - 백엔드 (FastAPI + SQLite)

정적 페이지(index.html)와 재고 API를 함께 서빙한다.
데이터는 SQLite 파일에 저장되며, Docker 볼륨으로 영속화한다.
"""
from __future__ import annotations

import os
import io
import csv
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
import segno

DB_PATH = os.environ.get("DB_PATH", "/data/inventory.db")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AUTH_REQUIRED = os.environ.get("INVENTORY_AUTH_REQUIRED", "false").lower() in {
    "1", "true", "yes", "on",
}


def configured_emails(name: str) -> set[str]:
    return {
        email.strip().lower()
        for email in os.environ.get(name, "").split(",")
        if email.strip()
    }


ADMIN_EMAILS = configured_emails("INVENTORY_ADMIN_EMAILS")
OPERATOR_EMAILS = configured_emails("INVENTORY_OPERATOR_EMAILS")
PUBLIC_BASE_URL = os.environ.get("INVENTORY_PUBLIC_BASE_URL", "").rstrip("/")
ASSET_NUMBER_WIDTH = 5
ASSET_NUMBER_MAX = 10 ** ASSET_NUMBER_WIDTH - 1

app = FastAPI(title="IDC 부품 재고 API")

# Shared by API validation and the mobile specification form. Values retain their units.
SPEC_FIELDS = {
    "capacity": {"label": "용량", "units": ["GB", "TB"]},
    "interface": {"label": "인터페이스", "options": ["SAS", "SATA", "NVMe", "PCIe", "FC"], "extra_options": {"HDD": ["NL-SAS"]}},
    "ddr": {"label": "메모리 규격", "options": ["DDR", "DDR2", "DDR3", "DDR4", "DDR5"]},
    "memory_type": {"label": "메모리 종류", "options": ["RDIMM", "LRDIMM", "UDIMM", "SODIMM", "기타"]},
    "disk_size": {"label": "디스크 크기 / 폼팩터", "options": ["2.5인치", "3.5인치", "M.2 2230", "M.2 2242", "M.2 2260", "M.2 2280", "M.2 22110", "U.2", "U.3", "E1.S", "E1.L", "E3.S", "기타"]},
    "connector": {"label": "NIC 커넥터", "options": ["RJ45", "SFP", "SFP+", "SFP28", "SFP56", "QSFP+", "QSFP28", "QSFP56", "QSFP-DD", "OSFP", "기타"]},
    "memory_speed": {"label": "메모리 속도", "units": ["MT/s"]},
    "speed": {"label": "포트당 속도", "units": ["Gbps"]},
    "ports": {"label": "포트 수", "units": ["개"], "integer": True},
    "vram": {"label": "GPU 메모리", "units": ["GB"]},
    "power": {"label": "정격 출력", "units": ["W"]},
    "cache": {"label": "캐시 용량", "units": ["MB", "GB"]},
    "notes": {"label": "추가 사양", "text": True},
}
SPEC_TYPES = {
    "SSD": ["capacity", "interface", "disk_size"], "HDD": ["capacity", "interface", "disk_size"],
    "MEMORY": ["capacity", "ddr", "memory_type", "memory_speed"],
    "NIC": ["speed", "ports", "connector"], "NETWORK": ["speed", "ports"],
    "GPU": ["vram"], "PSU": ["power"],
    "HBA": ["interface", "speed", "ports"],
    "RAID_CONTROLLER": ["interface", "cache", "ports"],
    "SERVER": [], "OTHER": [],
}


@app.middleware("http")
async def require_cloudflare_access(request: Request, call_next):
    if AUTH_REQUIRED and request.url.path.startswith("/api/"):
        email = request.headers.get("Cf-Access-Authenticated-User-Email")
        if not email:
            return JSONResponse(status_code=401, content={"detail": "login required"})
    return await call_next(request)


def access_actor(
    cf_access_user: Optional[str] = Header(
        default=None,
        alias="Cf-Access-Authenticated-User-Email",
    ),
) -> str:
    return cf_access_user.strip().lower() if cf_access_user else "local-operator"


def require_operator(actor: str = Depends(access_actor)) -> str:
    if AUTH_REQUIRED and actor not in ADMIN_EMAILS | OPERATOR_EMAILS:
        raise HTTPException(403, "operator role required")
    return actor


def require_admin(actor: str = Depends(access_actor)) -> str:
    if AUTH_REQUIRED and actor not in ADMIN_EMAILS:
        raise HTTPException(403, "admin role required")
    return actor


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS parts (
                id       TEXT PRIMARY KEY,
                name     TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '기타',
                idc      TEXT NOT NULL DEFAULT '미지정',
                safety   INTEGER NOT NULL DEFAULT 0,
                price    INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS records (
                part_id TEXT NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
                date    TEXT NOT NULL,
                qty     INTEGER NOT NULL,
                PRIMARY KEY (part_id, date)
            );
            CREATE TABLE IF NOT EXISTS prices (
                part_id TEXT NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
                date    TEXT NOT NULL,
                price   INTEGER NOT NULL,
                PRIMARY KEY (part_id, date)
            );
            CREATE TABLE IF NOT EXISTS asset_id_sequence (
                singleton  INTEGER PRIMARY KEY CHECK (singleton = 1),
                next_value INTEGER NOT NULL CHECK (next_value > 0)
            );
            CREATE TABLE IF NOT EXISTS server_id_sequence (
                singleton  INTEGER PRIMARY KEY CHECK (singleton = 1),
                next_value INTEGER NOT NULL CHECK (next_value > 0)
            );
            CREATE TABLE IF NOT EXISTS network_id_sequence (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                next_value INTEGER NOT NULL CHECK (next_value > 0)
            );
            CREATE TABLE IF NOT EXISTS asset_code_prefixes (
                prefix TEXT PRIMARY KEY,
                next_value INTEGER NOT NULL DEFAULT 1 CHECK (next_value > 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sites (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS sites_name_unique ON sites(name COLLATE NOCASE);
            CREATE TABLE IF NOT EXISTS asset_labels (
                asset_code          TEXT PRIMARY KEY,
                sequence_number     INTEGER NOT NULL UNIQUE,
                registration_status TEXT NOT NULL DEFAULT 'UNASSIGNED'
                    CHECK (registration_status IN ('UNASSIGNED', 'REGISTERED', 'VERIFIED')),
                created_at          TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS assets (
                asset_code TEXT PRIMARY KEY REFERENCES asset_labels(asset_code),
                asset_type TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'AVAILABLE',
                site_type  TEXT NOT NULL,
                detailed_location TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS asset_deletions (
                asset_code TEXT PRIMARY KEY REFERENCES assets(asset_code),
                deleted_at TEXT NOT NULL,
                deleted_by TEXT NOT NULL
            );
            CREATE VIEW IF NOT EXISTS visible_assets AS
                SELECT * FROM assets WHERE asset_code NOT IN (SELECT asset_code FROM asset_deletions);
            CREATE VIEW IF NOT EXISTS visible_asset_labels AS
                SELECT * FROM asset_labels WHERE asset_code NOT IN (SELECT asset_code FROM asset_deletions);
            CREATE TABLE IF NOT EXISTS asset_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_code  TEXT NOT NULL REFERENCES assets(asset_code),
                action      TEXT NOT NULL,
                before_data TEXT,
                after_data  TEXT NOT NULL,
                actor       TEXT,
                memo        TEXT,
                created_at  TEXT NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS asset_events_no_update
            BEFORE UPDATE ON asset_events
            BEGIN SELECT RAISE(ABORT, 'asset event history is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS asset_events_no_delete
            BEFORE DELETE ON asset_events
            BEGIN SELECT RAISE(ABORT, 'asset event history is immutable'); END;
            CREATE TABLE IF NOT EXISTS asset_movements (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_code             TEXT NOT NULL REFERENCES assets(asset_code),
                action                 TEXT NOT NULL DEFAULT 'MOVE',
                from_site_type         TEXT NOT NULL,
                from_detailed_location TEXT,
                to_site_type           TEXT NOT NULL,
                to_detailed_location   TEXT,
                actor                  TEXT NOT NULL,
                memo                   TEXT,
                created_at             TEXT NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS asset_movements_no_update
            BEFORE UPDATE ON asset_movements
            BEGIN SELECT RAISE(ABORT, 'asset movement history is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS asset_movements_no_delete
            BEFORE DELETE ON asset_movements
            BEGIN SELECT RAISE(ABORT, 'asset movement history is immutable'); END;
            CREATE TABLE IF NOT EXISTS assignments (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_code        TEXT NOT NULL REFERENCES assets(asset_code),
                target_asset_code TEXT NOT NULL REFERENCES assets(asset_code),
                slot              TEXT,
                installed_at      TEXT NOT NULL,
                removed_at        TEXT,
                installed_by      TEXT NOT NULL,
                removed_by        TEXT,
                removal_reason    TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS assignments_one_active_per_asset
            ON assignments(asset_code) WHERE removed_at IS NULL;
            CREATE TRIGGER IF NOT EXISTS assignments_no_delete
            BEFORE DELETE ON assignments
            BEGIN SELECT RAISE(ABORT, 'assignment history is immutable'); END;
            CREATE TABLE IF NOT EXISTS quote_items (
                id         TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                category   TEXT NOT NULL DEFAULT '기타',
                part_number TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quote_prices (
                item_id TEXT NOT NULL REFERENCES quote_items(id) ON DELETE CASCADE,
                date    TEXT NOT NULL,
                price   INTEGER NOT NULL CHECK (price >= 0),
                PRIMARY KEY (item_id, date)
            );
            CREATE TABLE IF NOT EXISTS purchase_offers (
                id            TEXT PRIMARY KEY,
                item_id       TEXT NOT NULL REFERENCES quote_items(id),
                supplier      TEXT NOT NULL,
                supplier_ref  TEXT,
                quantity      INTEGER NOT NULL CHECK (quantity > 0),
                unit_price    INTEGER NOT NULL CHECK (unit_price >= 0),
                shipping_cost INTEGER NOT NULL DEFAULT 0 CHECK (shipping_cost >= 0),
                tax_basis     TEXT NOT NULL CHECK (tax_basis IN ('INCLUDED', 'EXCLUDED')),
                quoted_on     TEXT NOT NULL,
                valid_until   TEXT,
                lead_days     INTEGER CHECK (lead_days >= 0),
                created_at    TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS purchase_offers_item_date
            ON purchase_offers(item_id, quoted_on DESC);
            CREATE TABLE IF NOT EXISTS app_migrations (
                name       TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            INSERT OR IGNORE INTO asset_id_sequence (singleton, next_value)
            VALUES (1, 1);
            INSERT OR IGNORE INTO server_id_sequence (singleton, next_value)
            VALUES (1, 1);
            INSERT OR IGNORE INTO network_id_sequence (singleton, next_value)
            VALUES (1, 1);
            INSERT OR IGNORE INTO asset_code_prefixes (prefix, created_at)
            VALUES ('ASSET', 'system'), ('SVR', 'system'), ('NET', 'system');
            INSERT OR IGNORE INTO sites (code, name, created_at)
            VALUES ('IDC', '데이터센터', 'system');
            INSERT OR IGNORE INTO sites (code, name, created_at)
            VALUES ('OFFICE', '사무실·창고', 'system');
            """
        )
        # 마이그레이션: 기존 DB에 price 컬럼이 없으면 추가
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(parts)").fetchall()]
        if "price" not in cols:
            conn.execute("ALTER TABLE parts ADD COLUMN price INTEGER NOT NULL DEFAULT 0")
        asset_cols = [
            row["name"] for row in conn.execute("PRAGMA table_info(assets)").fetchall()
        ]
        if "detailed_location" not in asset_cols:
            conn.execute("ALTER TABLE assets ADD COLUMN detailed_location TEXT")
        for column in ("delivered_on", "serial_number", "manufacturer", "model", "part_number"):
            if column not in asset_cols:
                conn.execute(f"ALTER TABLE assets ADD COLUMN {column} TEXT")
        if "specifications" not in asset_cols:
            conn.execute("ALTER TABLE assets ADD COLUMN specifications TEXT NOT NULL DEFAULT '{}'")
        event_cols = [
            row["name"] for row in conn.execute("PRAGMA table_info(asset_events)").fetchall()
        ]
        if "memo" not in event_cols:
            conn.execute("ALTER TABLE asset_events ADD COLUMN memo TEXT")
        quote_item_cols = [
            row["name"] for row in conn.execute("PRAGMA table_info(quote_items)").fetchall()
        ]
        if "part_number" not in quote_item_cols:
            conn.execute("ALTER TABLE quote_items ADD COLUMN part_number TEXT")
        # 마이그레이션: 기존 단일 단가(price>0)를 날짜별 단가 테이블로 이관
        rows = conn.execute(
            """SELECT id, price FROM parts
               WHERE price > 0 AND id NOT IN (SELECT DISTINCT part_id FROM prices)"""
        ).fetchall()
        today = date.today().isoformat()
        for r in rows:
            conn.execute(
                "INSERT OR IGNORE INTO prices (part_id, date, price) VALUES (?,?,?)",
                (r["id"], today, r["price"]),
            )
        # 비어 있으면 시드 데이터 삽입
        n = conn.execute("SELECT COUNT(*) AS c FROM parts").fetchone()["c"]
        if n == 0:
            seed(conn)
        quote_migration = conn.execute(
            "SELECT 1 FROM app_migrations WHERE name = 'separate_quote_catalog'"
        ).fetchone()
        if quote_migration is None:
            migrated_at = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """INSERT OR IGNORE INTO quote_items (id, name, category, created_at)
                   SELECT id, name, category, ? FROM parts""",
                (migrated_at,),
            )
            conn.execute(
                """INSERT OR IGNORE INTO quote_prices (item_id, date, price)
                   SELECT part_id, date, price FROM prices"""
            )
            conn.execute(
                """INSERT INTO app_migrations (name, applied_at)
                   VALUES ('separate_quote_catalog', ?)""",
                (migrated_at,),
            )


def seed(conn):
    def dm(days):
        return (date.today() - timedelta(days=days)).isoformat()

    # (id, name, category, idc, safety, 재고기록[(date,qty)], 단가기록[(date,price)])
    parts = [
        ("p1", "SFP+ 10G 모듈", "네트워크", "가산 IDC A-12랙", 20,
         [(dm(30), 60), (dm(14), 42), (dm(3), 15)],
         [(dm(30), 45000), (dm(5), 47000)]),
        ("p2", "DDR4 32GB RDIMM", "서버", "가산 IDC A-12랙", 30,
         [(dm(30), 120), (dm(10), 80), (dm(2), 55)],
         [(dm(30), 180000), (dm(7), 172000)]),
        ("p3", "2.5\" SSD 1.92TB", "스토리지", "평촌 IDC B-03랙", 15,
         [(dm(25), 40), (dm(7), 22), (dm(1), 8)],
         [(dm(25), 320000)]),
        ("p4", "전원 케이블 C13-C14", "전원", "평촌 IDC B-03랙", 50,
         [(dm(20), 200), (dm(5), 140)],
         [(dm(20), 3500)]),
        ("p5", "RJ45 패치코드 1m", "네트워크", "가산 IDC A-12랙", 100,
         [(dm(18), 300), (dm(4), 260)],
         [(dm(18), 1200), (dm(3), 1350)]),
        ("p6", "서버 팬 모듈", "서버", "평촌 IDC B-03랙", 12,
         [(dm(12), 18), (dm(2), 6)],
         [(dm(12), 85000)]),
    ]
    for pid, name, cat, idc, safety, recs, prices in parts:
        conn.execute(
            "INSERT INTO parts (id, name, category, idc, safety, price) VALUES (?,?,?,?,?,0)",
            (pid, name, cat, idc, safety),
        )
        for d, q in recs:
            conn.execute(
                "INSERT INTO records (part_id, date, qty) VALUES (?,?,?)",
                (pid, d, q),
            )
        for d, pr in prices:
            conn.execute(
                "INSERT INTO prices (part_id, date, price) VALUES (?,?,?)",
                (pid, d, pr),
            )


# ---------- 스키마 ----------
class PartIn(BaseModel):
    name: str
    category: str = "기타"
    idc: str = "미지정"
    safety: int = Field(default=0, ge=0)
    price: int = Field(default=0, ge=0)


class PartPatch(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    idc: Optional[str] = None
    safety: Optional[int] = Field(default=None, ge=0)
    price: Optional[int] = Field(default=None, ge=0)


class RecordIn(BaseModel):
    date: str  # YYYY-MM-DD
    qty: int = Field(ge=0)


class PriceIn(BaseModel):
    date: str  # YYYY-MM-DD
    price: int = Field(ge=0)


class AssetLabelIssueIn(BaseModel):
    quantity: int = Field(default=1, ge=1, le=500)


class AssetRegistrationIn(BaseModel):
    asset_type: Optional[Literal[
        "SSD", "HDD", "MEMORY", "NIC", "HBA", "RAID_CONTROLLER",
        "GPU", "PSU", "SERVER", "NETWORK", "OTHER",
    ]] = None
    site_type: str = Field(min_length=2, max_length=24, pattern=r"^[A-Z][A-Z0-9_-]*$")


class AssetCreateIn(BaseModel):
    specifications: dict = Field(default_factory=dict)
    asset_type: Literal[
        "SSD", "HDD", "MEMORY", "NIC", "HBA", "RAID_CONTROLLER",
        "GPU", "PSU", "SERVER", "NETWORK", "OTHER",
    ]
    site_type: str = Field(min_length=2, max_length=24, pattern=r"^[A-Z][A-Z0-9_-]*$")
    code_prefix: Optional[str] = Field(default=None, min_length=2, max_length=8, pattern=r"^[A-Z][A-Z0-9]{1,7}$")
    quantity: int = Field(default=1, ge=1, le=500)
    delivered_on: Optional[date] = None
    serial_number: Optional[str] = Field(default=None, max_length=240)
    manufacturer: Optional[str] = Field(default=None, max_length=240)
    model: Optional[str] = Field(default=None, max_length=240)
    part_number: Optional[str] = Field(default=None, max_length=240)


class AssetCodePrefixIn(BaseModel):
    prefix: str = Field(min_length=2, max_length=8, pattern=r"^[A-Z][A-Z0-9]{1,7}$")


class SiteIn(BaseModel):
    code: str = Field(min_length=2, max_length=24, pattern=r"^[A-Z][A-Z0-9_-]*$")
    name: str = Field(min_length=1, max_length=80)


class QuoteItemIn(BaseModel):
    name: str = Field(min_length=1)
    category: str = "기타"
    part_number: Optional[str] = Field(default=None, max_length=240)


class QuoteItemPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1)
    category: Optional[str] = Field(default=None, min_length=1)
    part_number: Optional[str] = Field(default=None, max_length=240)


class PurchaseOfferIn(BaseModel):
    item_id: str
    supplier: str = Field(min_length=1, max_length=120)
    supplier_ref: Optional[str] = Field(default=None, max_length=120)
    quantity: int = Field(gt=0, le=1000000)
    unit_price: int = Field(ge=0)
    shipping_cost: int = Field(default=0, ge=0)
    tax_basis: Literal["INCLUDED", "EXCLUDED"]
    quoted_on: date
    valid_until: Optional[date] = None
    lead_days: Optional[int] = Field(default=None, ge=0)


class AssetMovementIn(BaseModel):
    site_type: str = Field(min_length=2, max_length=24, pattern=r"^[A-Z][A-Z0-9_-]*$")
    detailed_location: Optional[str] = Field(default=None, max_length=240)
    memo: Optional[str] = Field(default=None, max_length=500)


class AssetStatusPatch(BaseModel):
    status: Literal[
        "AVAILABLE", "IN_USE", "RESERVED", "FAULTY", "RMA", "REPAIR",
        "DISPOSED", "LOST", "UNKNOWN",
    ]
    memo: Optional[str] = Field(default=None, max_length=500)


class AssetDetailsPatch(BaseModel):
    delivered_on: Optional[date] = None
    part_number: Optional[str] = Field(default=None, max_length=240)
    serial_number: Optional[str] = Field(default=None, max_length=240)
    manufacturer: Optional[str] = Field(default=None, max_length=240)
    model: Optional[str] = Field(default=None, max_length=240)
    specifications: Optional[dict] = None


class AssignmentIn(BaseModel):
    target_asset_code: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,7}-(?:\d{5}|\d{8})$")
    slot: Optional[str] = Field(default=None, max_length=120)


class AssignmentRemovalIn(BaseModel):
    site_type: str = Field(min_length=2, max_length=24, pattern=r"^[A-Z][A-Z0-9_-]*$")
    detailed_location: Optional[str] = Field(default=None, max_length=240)
    reason: Optional[str] = Field(default=None, max_length=500)


# ---------- API ----------
@app.get("/api/asset-code-prefixes")
def list_asset_code_prefixes():
    with get_db() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT prefix FROM asset_code_prefixes
               ORDER BY CASE prefix WHEN 'ASSET' THEN 0 WHEN 'SVR' THEN 1 WHEN 'NET' THEN 2 ELSE 3 END, prefix"""
        ).fetchall()]


@app.post("/api/asset-code-prefixes", status_code=201)
def create_asset_code_prefix(item: AssetCodePrefixIn, _actor: str = Depends(require_admin)):
    if item.prefix == "SRV":
        raise HTTPException(409, "SRV is reserved for legacy server IDs")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM asset_code_prefixes WHERE prefix = ?", (item.prefix,)).fetchone():
            raise HTTPException(409, "asset code prefix already exists")
        conn.execute(
            "INSERT INTO asset_code_prefixes (prefix, created_at) VALUES (?, ?)",
            (item.prefix, datetime.now(timezone.utc).isoformat()),
        )
    return {"prefix": item.prefix}


def require_site(conn: sqlite3.Connection, code: str) -> None:
    if conn.execute("SELECT 1 FROM sites WHERE code = ?", (code,)).fetchone() is None:
        raise HTTPException(422, "unknown site; add it in Site management first")


def site_has_history(conn: sqlite3.Connection, code: str) -> bool:
    checks = (
        ("SELECT 1 FROM assets WHERE site_type = ? LIMIT 1", (code,)),
        ("SELECT 1 FROM asset_movements WHERE from_site_type = ? OR to_site_type = ? LIMIT 1", (code, code)),
        ("""SELECT 1 FROM asset_events
            WHERE json_extract(before_data, '$.site_type') = ?
               OR json_extract(after_data, '$.site_type') = ? LIMIT 1""", (code, code)),
    )
    return any(conn.execute(sql, params).fetchone() is not None for sql, params in checks)


@app.get("/api/sites")
def list_sites():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT code, name FROM sites ORDER BY CASE code WHEN 'IDC' THEN 0 WHEN 'OFFICE' THEN 1 ELSE 2 END, name, code"
        ).fetchall()
        return [
            {**dict(row), "can_delete": row["code"] not in ("IDC", "OFFICE") and not site_has_history(conn, row["code"])}
            for row in rows
        ]


@app.post("/api/sites", status_code=201)
def create_site(site: SiteIn, _actor: str = Depends(require_admin)):
    name = site.name.strip()
    if not name:
        raise HTTPException(422, "site name is required")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM sites WHERE code = ?", (site.code,)).fetchone():
            raise HTTPException(409, "site code already exists")
        if conn.execute("SELECT 1 FROM sites WHERE name = ? COLLATE NOCASE", (name,)).fetchone():
            raise HTTPException(409, "site name already exists")
        conn.execute(
            "INSERT INTO sites (code, name, created_at) VALUES (?, ?, ?)",
            (site.code, name, datetime.now(timezone.utc).isoformat()),
        )
    return {"code": site.code, "name": name}


@app.delete("/api/sites/{code}")
def delete_site(code: str, _actor: str = Depends(require_admin)):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM sites WHERE code = ?", (code,)).fetchone() is None:
            raise HTTPException(404, "site not found")
        if code in ("IDC", "OFFICE"):
            raise HTTPException(409, "default sites cannot be deleted")
        if site_has_history(conn, code):
            raise HTTPException(409, "site has asset or movement history and cannot be deleted")
        conn.execute("DELETE FROM sites WHERE code = ?", (code,))
    return {"ok": True}


def specification_options(field, asset_type):
    return field["options"] + field.get("extra_options", {}).get(asset_type, [])


def specification_group(asset_type: str, specifications: str):
    """One canonical key shared by summary rows and their asset drill-down."""
    if asset_type not in ("SSD", "HDD", "MEMORY"):
        return {}
    specs = json.loads(specifications or "{}")
    incomplete = {"group_key": f"{asset_type.lower()}:incomplete", "specification_label": "사양 미입력"}
    capacity = specs.get("capacity") or {}
    try:
        value = Decimal(str(capacity.get("value")))
        unit = capacity.get("unit")
        if not value.is_finite() or value <= 0 or unit not in ("GB", "TB"):
            return incomplete
        if asset_type == "MEMORY":
            ddr = specs.get("ddr")
            speed = specs.get("memory_speed") or {}
            rate = Decimal(str(speed.get("value")))
            if (ddr not in SPEC_FIELDS["ddr"]["options"] or speed.get("unit") != "MT/s"
                    or not rate.is_finite() or rate <= 0):
                return incomplete
            attributes = [ddr, f"{rate.normalize():f} MT/s"]
        else:
            interface = specs.get("interface")
            form_factor = specs.get("disk_size")
            if (interface not in specification_options(SPEC_FIELDS["interface"], asset_type)
                    or form_factor not in SPEC_FIELDS["disk_size"]["options"] or form_factor == "기타"):
                return incomplete
            attributes = [interface, form_factor]
    except (InvalidOperation, AttributeError):
        return incomplete
    gb = value * (1000 if unit == "TB" else 1)
    canonical = format(gb.normalize(), "f")
    display_value, display_unit = (gb / 1000, "TB") if gb >= 1000 else (gb, "GB")
    return {
        "group_key": json.dumps([asset_type, canonical, *attributes], ensure_ascii=False, separators=(",", ":")),
        "specification_label": f"{format(display_value.normalize(), 'f')} {display_unit} · {' · '.join(attributes)}",
    }


@app.get("/api/inventory/summary")
def inventory_summary(group_by: Literal["type", "specification"] = "type"):
    if group_by == "specification":
        with get_db() as conn:
            rows = conn.execute(
                "SELECT asset_type, site_type, status, specifications FROM visible_assets ORDER BY asset_type, site_type, asset_code"
            ).fetchall()
        groups = {}
        for row in rows:
            spec = specification_group(row["asset_type"], row["specifications"])
            key = (row["asset_type"], row["site_type"], spec.get("group_key"))
            if key not in groups:
                groups[key] = {
                    "asset_type": row["asset_type"], "site_type": row["site_type"], **spec,
                    **dict.fromkeys(("registered", "normal", "available", "in_use", "faulty", "disposed", "other"), 0),
                }
            item = groups[key]
            item["registered"] += 1
            item["normal"] += row["status"] not in ("FAULTY", "DISPOSED")
            bucket = {"AVAILABLE": "available", "IN_USE": "in_use", "FAULTY": "faulty", "DISPOSED": "disposed"}.get(row["status"], "other")
            item[bucket] += 1
        items = sorted(groups.values(), key=lambda item: (item["asset_type"], item["site_type"], item.get("group_key", "")))
        totals = {key: sum(item[key] for item in items) for key in ("registered", "normal", "available", "in_use", "faulty", "disposed")}
        return {"totals": totals, "items": items}
    with get_db() as conn:
        rows = conn.execute(
            """SELECT asset_type, site_type,
                      COUNT(*) AS registered,
                      SUM(CASE WHEN status NOT IN ('FAULTY', 'DISPOSED') THEN 1 ELSE 0 END) AS normal,
                      SUM(CASE WHEN status = 'AVAILABLE' THEN 1 ELSE 0 END) AS available,
                      SUM(CASE WHEN status = 'IN_USE' THEN 1 ELSE 0 END) AS in_use,
                      SUM(CASE WHEN status = 'FAULTY' THEN 1 ELSE 0 END) AS faulty,
                      SUM(CASE WHEN status = 'DISPOSED' THEN 1 ELSE 0 END) AS disposed,
                      SUM(CASE WHEN status NOT IN ('AVAILABLE', 'IN_USE', 'FAULTY', 'DISPOSED') THEN 1 ELSE 0 END) AS other
               FROM visible_assets
               GROUP BY asset_type, site_type
               ORDER BY asset_type, site_type"""
        ).fetchall()

    items = [dict(row) for row in rows]
    totals = {
        key: sum(item[key] for item in items)
        for key in ("registered", "normal", "available", "in_use", "faulty", "disposed")
    }
    return {"totals": totals, "items": items}


@app.get("/api/quotes")
def list_quotes():
    with get_db() as conn:
        items = conn.execute("SELECT * FROM quote_items ORDER BY name").fetchall()
        prices = conn.execute("SELECT * FROM quote_prices ORDER BY date").fetchall()
    prices_by_item = {}
    for price in prices:
        prices_by_item.setdefault(price["item_id"], []).append(
            {"date": price["date"], "price": price["price"]}
        )
    return [
        {
            "id": item["id"],
            "name": item["name"],
            "category": item["category"],
            "part_number": item["part_number"],
            "prices": prices_by_item.get(item["id"], []),
        }
        for item in items
    ]


@app.post("/api/quotes", status_code=201)
def create_quote_item(item: QuoteItemIn, _actor: str = Depends(require_admin)):
    name = item.name.strip()
    if not name:
        raise HTTPException(422, "quote item name is required")
    item_id = "q" + uuid4().hex
    with get_db() as conn:
        conn.execute(
            """INSERT INTO quote_items (id, name, category, part_number, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (item_id, name, item.category.strip() or "기타", (item.part_number or "").strip() or None, datetime.now(timezone.utc).isoformat()),
        )
    return {"id": item_id}


@app.patch("/api/quotes/{item_id}")
def update_quote_item(
    item_id: str,
    patch: QuoteItemPatch,
    _actor: str = Depends(require_admin),
):
    fields = {key: value for key, value in patch.model_dump().items() if value is not None}
    for key in ("name", "category"):
        if key in fields and not fields[key].strip():
            raise HTTPException(422, f"{key} is required")
    if "part_number" in fields:
        fields["part_number"] = fields["part_number"].strip() or None
    if not fields:
        return {"ok": True}
    sets = ", ".join(f"{key} = ?" for key in fields)
    with get_db() as conn:
        cursor = conn.execute(
            f"UPDATE quote_items SET {sets} WHERE id = ?",
            (*fields.values(), item_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "quote item not found")
    return {"ok": True}


@app.delete("/api/quotes/{item_id}")
def delete_quote_item(item_id: str, _actor: str = Depends(require_admin)):
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM purchase_offers WHERE item_id = ? LIMIT 1", (item_id,)).fetchone():
            raise HTTPException(409, "supplier offers exist for this item")
        cursor = conn.execute("DELETE FROM quote_items WHERE id = ?", (item_id,))
        if cursor.rowcount == 0:
            raise HTTPException(404, "quote item not found")
    return {"ok": True}


@app.put("/api/quotes/{item_id}/prices")
def upsert_quote_price(
    item_id: str,
    price: PriceIn,
    _actor: str = Depends(require_admin),
):
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM quote_items WHERE id = ?", (item_id,)
        ).fetchone()
        if exists is None:
            raise HTTPException(404, "quote item not found")
        conn.execute(
            """INSERT INTO quote_prices (item_id, date, price) VALUES (?, ?, ?)
               ON CONFLICT(item_id, date) DO UPDATE SET price = excluded.price""",
            (item_id, price.date, price.price),
        )
    return {"ok": True}


@app.get("/api/purchase-offers")
def list_purchase_offers(as_of: Optional[date] = None):
    reference_date = as_of or date.today()
    with get_db() as conn:
        rows = conn.execute(
            """SELECT o.*, i.name AS item_name, i.category, i.part_number
               FROM purchase_offers AS o JOIN quote_items AS i ON i.id = o.item_id
               ORDER BY i.name, o.quantity, o.tax_basis, o.quoted_on DESC, o.id"""
        ).fetchall()
    offers = []
    for row in rows:
        offer = dict(row)
        offer["total_price"] = offer["quantity"] * offer["unit_price"] + offer["shipping_cost"]
        offer["status"] = (
            "UPCOMING" if offer["quoted_on"] > reference_date.isoformat()
            else "EXPIRED" if offer["valid_until"] and offer["valid_until"] < reference_date.isoformat()
            else "ACTIVE"
        )
        offers.append(offer)
    cheapest = {}
    for offer in offers:
        if offer["status"] != "ACTIVE":
            continue
        key = (offer["item_id"], offer["quantity"], offer["tax_basis"])
        cheapest[key] = min(cheapest.get(key, offer["total_price"]), offer["total_price"])
    for offer in offers:
        key = (offer["item_id"], offer["quantity"], offer["tax_basis"])
        offer["lowest"] = offer["status"] == "ACTIVE" and offer["total_price"] == cheapest.get(key)
    return offers


@app.post("/api/purchase-offers", status_code=201)
def create_purchase_offer(offer: PurchaseOfferIn, _actor: str = Depends(require_admin)):
    supplier = offer.supplier.strip()
    if not supplier:
        raise HTTPException(422, "supplier is required")
    if offer.valid_until and offer.valid_until < offer.quoted_on:
        raise HTTPException(422, "valid_until must not precede quoted_on")
    offer_id = "po" + uuid4().hex
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM quote_items WHERE id = ?", (offer.item_id,)).fetchone() is None:
            raise HTTPException(404, "quote item not found")
        conn.execute(
            """INSERT INTO purchase_offers
               (id, item_id, supplier, supplier_ref, quantity, unit_price, shipping_cost,
                tax_basis, quoted_on, valid_until, lead_days, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (offer_id, offer.item_id, supplier, (offer.supplier_ref or "").strip() or None,
             offer.quantity, offer.unit_price, offer.shipping_cost, offer.tax_basis,
             offer.quoted_on.isoformat(), offer.valid_until.isoformat() if offer.valid_until else None,
             offer.lead_days, datetime.now(timezone.utc).isoformat()),
        )
    return {"id": offer_id}


@app.post("/api/asset-labels", status_code=201)
def issue_asset_labels(
    request: AssetLabelIssueIn,
    _actor: str = Depends(require_admin),
):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        first = conn.execute(
            "SELECT next_value FROM asset_id_sequence WHERE singleton = 1"
        ).fetchone()["next_value"]
        if first + request.quantity - 1 > ASSET_NUMBER_MAX:
            raise HTTPException(409, "asset ID sequence exhausted")
        conn.execute(
            "UPDATE asset_id_sequence SET next_value = ? WHERE singleton = 1",
            (first + request.quantity,),
        )
        created_at = datetime.now(timezone.utc).isoformat()
        asset_codes = []
        for sequence_number in range(first, first + request.quantity):
            asset_code = f"ASSET-{sequence_number:05d}"
            conn.execute(
                """INSERT INTO asset_labels
                   (asset_code, sequence_number, registration_status, created_at)
                   VALUES (?, ?, 'UNASSIGNED', ?)""",
                (asset_code, sequence_number, created_at),
            )
            asset_codes.append(asset_code)
    return {
        "asset_codes": asset_codes,
        "registration_status": "UNASSIGNED",
    }


@app.post("/api/server-labels", status_code=201)
def issue_server_labels(
    request: AssetLabelIssueIn,
    _actor: str = Depends(require_admin),
):
    return issue_equipment_labels(request, "server_id_sequence", "SVR")


@app.post("/api/network-labels", status_code=201)
def issue_network_labels(
    request: AssetLabelIssueIn,
    _actor: str = Depends(require_admin),
):
    return issue_equipment_labels(request, "network_id_sequence", "NET")


def issue_equipment_labels(request: AssetLabelIssueIn, sequence_table: str, prefix: str):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        first = conn.execute(
            f"SELECT next_value FROM {sequence_table} WHERE singleton = 1"
        ).fetchone()["next_value"]
        if first + request.quantity - 1 > ASSET_NUMBER_MAX:
            raise HTTPException(409, "asset ID sequence exhausted")
        conn.execute(
            f"UPDATE {sequence_table} SET next_value = ? WHERE singleton = 1",
            (first + request.quantity,),
        )
        created_at = datetime.now(timezone.utc).isoformat()
        asset_codes = []
        internal_sequence = conn.execute(
            "SELECT MIN(COALESCE(MIN(sequence_number), 0), 0) FROM asset_labels"
        ).fetchone()[0]
        for sequence_number in range(first, first + request.quantity):
            asset_code = f"{prefix}-{sequence_number:05d}"
            internal_sequence -= 1
            conn.execute(
                """INSERT INTO asset_labels
                   (asset_code, sequence_number, registration_status, created_at)
                   VALUES (?, ?, 'UNASSIGNED', ?)""",
                (asset_code, internal_sequence, created_at),
            )
            asset_codes.append(asset_code)
    return {
        "asset_codes": asset_codes,
        "registration_status": "UNASSIGNED",
    }


@app.get("/api/asset-labels/reprint")
def reprint_asset_labels(
    start_code: str = Query(pattern=r"^[A-Z][A-Z0-9]{1,7}-(?:\d{5}|\d{8})$"),
    quantity: int = Query(ge=1, le=500),
    _actor: str = Depends(require_admin),
):
    prefix, first_text = start_code.split("-", 1)
    first = int(first_text)
    width = len(first_text)
    if first + quantity - 1 > 10 ** width - 1:
        raise HTTPException(422, "label number exceeds code width")
    asset_codes = [f"{prefix}-{number:0{width}d}" for number in range(first, first + quantity)]
    with get_db() as conn:
        placeholders = ",".join("?" for _ in asset_codes)
        existing = {
            row["asset_code"] for row in conn.execute(
                f"SELECT asset_code FROM visible_asset_labels WHERE asset_code IN ({placeholders})",
                asset_codes,
            )
        }
    missing = next((code for code in asset_codes if code not in existing), None)
    if missing:
        raise HTTPException(404, f"issued label not found: {missing}")
    return {"asset_codes": asset_codes}


def asset_detail_url(request: Request, asset_code: str) -> str:
    base_url = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return f"{base_url}/a/{asset_code}"


@app.post("/api/asset-labels/epson.csv")
def export_epson_labels(asset_codes: list[str], request: Request):
    codes = list(dict.fromkeys(asset_codes))
    if not codes:
        raise HTTPException(422, "출력할 자산을 선택하세요.")
    with get_db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM visible_assets WHERE asset_code IN (SELECT value FROM json_each(?))",
            (json.dumps(codes),),
        ).fetchone()[0]
    if count != len(codes):
        raise HTTPException(404, "선택한 자산 중 등록되지 않은 ID가 있습니다.")

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["자산 ID", "자산 URL"])
    writer.writerows((code, asset_detail_url(request, code)) for code in codes)
    return Response(output.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="epson-labels.csv"'})


@app.get("/api/asset-labels/{asset_code}/qr.svg")
def asset_label_qr(asset_code: str, request: Request):
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM visible_asset_labels WHERE asset_code = ?",
            (asset_code,),
        ).fetchone()
    if exists is None:
        raise HTTPException(404, "asset label not found")

    content = asset_detail_url(request, asset_code)
    qr = segno.make_qr(content, error="M")
    output = io.BytesIO()
    qr.save(output, kind="svg", scale=4, border=4, dark="#0f172a", light="#ffffff")
    return Response(
        content=output.getvalue(),
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-QR-Content": content,
        },
    )


@app.get("/api/assets")
def list_assets(
    asset_type: Optional[str] = None,
    site_type: Optional[str] = None,
    status: Optional[str] = None,
    group_key: Optional[str] = None,
):
    conditions = []
    values = []
    for column, value in (
        ("a.asset_type", asset_type),
        ("a.site_type", site_type),
        ("a.status", status),
    ):
        if value:
            conditions.append(f"{column} = ?")
            values.append(value)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT a.asset_code, l.registration_status, a.delivered_on,
                       a.asset_type, a.status, a.site_type, a.detailed_location, a.specifications
                FROM visible_assets AS a
                JOIN asset_labels AS l ON l.asset_code = a.asset_code
                {where_clause}
                ORDER BY a.asset_code""",
            values,
        ).fetchall()
    result = []
    for row in rows:
        if group_key is not None and (
            specification_group(row["asset_type"], row["specifications"]).get("group_key") != group_key
        ):
            continue
        item = dict(row)
        item.pop("specifications")
        if item["delivered_on"] is None:
            item.pop("delivered_on")
        result.append(item)
    return result


def validate_specifications(asset_type: str, specifications: dict | None) -> dict:
    validated = {}
    for key, value in (specifications or {}).items():
        if key not in SPEC_TYPES[asset_type] + ["notes"]:
            raise HTTPException(422, "해당 자산 유형에 맞지 않는 사양입니다.")
        field = SPEC_FIELDS[key]
        if field.get("text"):
            if not isinstance(value, str) or len(value) > 1000:
                raise HTTPException(422, "추가 사양은 1000자 이내로 입력하세요.")
            if value.strip():
                validated[key] = value.strip()
        elif "options" in field:
            if value not in specification_options(field, asset_type):
                raise HTTPException(422, "지원하지 않는 사양 종류입니다.")
            validated[key] = value
        else:
            if not isinstance(value, dict) or set(value) != {"value", "unit"}:
                raise HTTPException(422, "사양의 숫자와 단위를 함께 입력하세요.")
            number = value["value"]
            if type(number) not in (int, float) or not 0 < number <= 1000000000 or value["unit"] not in field["units"]:
                raise HTTPException(422, "사양은 올바른 단위와 0보다 큰 숫자로 입력하세요.")
            if field.get("integer") and int(number) != number:
                raise HTTPException(422, "포트 수는 정수로 입력하세요.")
            validated[key] = value
    return validated


@app.post("/api/assets", status_code=201)
def create_asset(asset: AssetCreateIn, actor: str = Depends(require_admin)):
    """Register physical assets and allocate one printable QR ID per asset atomically."""
    prefix = asset.code_prefix or ("SVR" if asset.asset_type == "SERVER" else
                                   "NET" if asset.asset_type == "NETWORK" else "ASSET")
    legacy_sequences = {"ASSET": "asset_id_sequence", "SVR": "server_id_sequence", "NET": "network_id_sequence"}
    created_at = datetime.now(timezone.utc).isoformat()
    details = {
        key: (getattr(asset, key) or "").strip() or None
        for key in ("serial_number", "manufacturer", "model", "part_number")
    }
    details["delivered_on"] = asset.delivered_on.isoformat() if asset.delivered_on else None
    specs = validate_specifications(asset.asset_type, asset.specifications)
    encoded_specs = json.dumps(specs, ensure_ascii=False)
    if asset.quantity > 1 and details["serial_number"]:
        raise HTTPException(422, "serial_number must be entered per asset when quantity is greater than one")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        require_site(conn, asset.site_type)
        prefix_row = conn.execute(
            "SELECT next_value FROM asset_code_prefixes WHERE prefix = ?", (prefix,)
        ).fetchone()
        if prefix_row is None:
            raise HTTPException(422, "unknown asset code prefix; add it first")
        sequence_table = legacy_sequences.get(prefix)
        sequence_number = (conn.execute(
            f"SELECT next_value FROM {sequence_table} WHERE singleton = 1"
        ).fetchone()["next_value"] if sequence_table else prefix_row["next_value"])
        if sequence_number + asset.quantity - 1 > ASSET_NUMBER_MAX:
            raise HTTPException(409, "asset ID sequence exhausted")
        if sequence_table:
            conn.execute(
                f"UPDATE {sequence_table} SET next_value = ? WHERE singleton = 1",
                (sequence_number + asset.quantity,),
            )
        else:
            conn.execute(
                "UPDATE asset_code_prefixes SET next_value = ? WHERE prefix = ?",
                (sequence_number + asset.quantity, prefix),
            )
        internal_sequence = 0 if prefix == "ASSET" else conn.execute(
            "SELECT MIN(COALESCE(MIN(sequence_number), 0), 0) - 1 FROM asset_labels"
        ).fetchone()[0]
        asset_codes = []
        for offset in range(asset.quantity):
            number = sequence_number + offset
            asset_code = f"{prefix}-{number:05d}"
            label_sequence = number if prefix == "ASSET" else internal_sequence - offset
            conn.execute(
                """INSERT INTO asset_labels
                   (asset_code, sequence_number, registration_status, created_at)
                   VALUES (?, ?, 'REGISTERED', ?)""",
                (asset_code, label_sequence, created_at),
            )
            conn.execute(
                """INSERT INTO assets
                   (asset_code, asset_type, status, site_type, serial_number, manufacturer,
                    model, part_number, delivered_on, specifications, created_at, updated_at)
                   VALUES (?, ?, 'AVAILABLE', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (asset_code, asset.asset_type, asset.site_type, details["serial_number"],
                 details["manufacturer"], details["model"], details["part_number"],
                 details["delivered_on"], encoded_specs, created_at, created_at),
            )
            conn.execute(
                """INSERT INTO asset_events
                   (asset_code, action, before_data, after_data, actor, created_at)
                   VALUES (?, 'REGISTER', NULL, ?, ?, ?)""",
                (asset_code, json.dumps({"asset_type": asset.asset_type, "status": "AVAILABLE",
                                         "site_type": asset.site_type, "specifications": specs, **details}, ensure_ascii=False),
                 actor, created_at),
            )
            asset_codes.append(asset_code)
    return {"asset_code": asset_codes[0], "asset_codes": asset_codes,
            "quantity": asset.quantity, "registration_status": "REGISTERED",
            "asset_type": asset.asset_type, "status": "AVAILABLE",
            "site_type": asset.site_type, **details}


@app.get("/api/asset-specifications")
def asset_specification_schema():
    return {"fields": SPEC_FIELDS, "types": SPEC_TYPES}


@app.get("/api/assets/search")
def search_assets(q: str):
    term = q.strip().lower()
    if not term:
        return []
    with get_db() as conn:
        rows = conn.execute(
            """SELECT asset_code, asset_type, site_type, serial_number, model
               FROM visible_assets
               WHERE instr(lower(asset_code), :term)
                  OR instr(lower(serial_number), :term)
                  OR instr(lower(model), :term)
               ORDER BY lower(asset_code) = :term DESC, lower(serial_number) = :term DESC,
                        asset_code
               LIMIT 51""",
            {"term": term},
        ).fetchall()
    return [dict(row) for row in rows]


@app.get("/api/assets/{asset_code}")
def get_asset(asset_code: str):
    with get_db() as conn:
        asset = conn.execute(
            """SELECT l.asset_code, l.registration_status,
                      a.asset_type, a.status, a.site_type, a.detailed_location,
                      a.delivered_on, a.serial_number, a.manufacturer, a.model, a.part_number, a.specifications
               FROM visible_asset_labels AS l
               LEFT JOIN assets AS a ON a.asset_code = l.asset_code
               WHERE l.asset_code = ?""",
            (asset_code,),
        ).fetchone()
        assignment = conn.execute(
            """SELECT target_asset_code, slot FROM assignments
               WHERE asset_code = ? AND removed_at IS NULL""",
            (asset_code,),
        ).fetchone()
    if asset is None:
        raise HTTPException(404, "asset label not found")
    result = {key: asset[key] for key in asset.keys() if asset[key] is not None}
    specifications = json.loads(result.pop("specifications", "{}"))
    if specifications:
        result["specifications"] = specifications
    if assignment is not None:
        result["assignment"] = dict(assignment)
    return result


@app.delete("/api/assets/{asset_code}")
def delete_registered_asset(asset_code: str, actor: str = Depends(require_admin)):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM visible_assets WHERE asset_code = ?", (asset_code,)).fetchone():
            raise HTTPException(404, "등록된 자산을 찾을 수 없습니다.")
        if conn.execute(
            """SELECT 1 FROM assignments WHERE removed_at IS NULL
               AND (asset_code = ? OR target_asset_code = ?) LIMIT 1""", (asset_code, asset_code)
        ).fetchone():
            raise HTTPException(409, "연결된 부품을 먼저 탈착한 뒤 삭제하세요.")
        conn.execute("INSERT INTO asset_deletions (asset_code, deleted_at, deleted_by) VALUES (?, ?, ?)",
                     (asset_code, datetime.now(timezone.utc).isoformat(), actor))
    return {"asset_code": asset_code}


@app.patch("/api/assets/{asset_code}/details")
def update_asset_details(
    asset_code: str,
    patch: AssetDetailsPatch,
    actor: str = Depends(require_operator),
):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _update_asset_details(conn, asset_code, patch, actor)


def _update_asset_details(conn, asset_code: str, patch: AssetDetailsPatch, actor: str, *, merge_specs=False):
    raw_changes = patch.model_dump(mode="json", exclude_unset=True)
    specifications = raw_changes.pop("specifications", None)
    changes = {
        key: value.strip() or None if value is not None else None
        for key, value in raw_changes.items()
    }
    row = conn.execute(
        "SELECT delivered_on, serial_number, manufacturer, model, part_number, specifications, asset_type FROM visible_assets WHERE asset_code = ?",
        (asset_code,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "registered asset not found")
    before = dict(row)
    asset_type = before.pop("asset_type")
    before["specifications"] = json.loads(before["specifications"])
    if "specifications" in patch.model_fields_set:
        changes["specifications"] = validate_specifications(asset_type, specifications)
        if merge_specs:
            changes["specifications"] = {**before["specifications"], **changes["specifications"]}
    after = {**before, **changes}
    if before != after:
        changed_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE assets SET delivered_on = ?, serial_number = ?, manufacturer = ?, model = ?, part_number = ?, specifications = ?, updated_at = ? WHERE asset_code = ?",
            (after["delivered_on"], after["serial_number"], after["manufacturer"], after["model"], after["part_number"], json.dumps(after["specifications"]), changed_at, asset_code),
        )
        conn.execute(
            """INSERT INTO asset_events
               (asset_code, action, before_data, after_data, actor, created_at)
               VALUES (?, 'DETAILS_CHANGE', ?, ?, ?, ?)""",
            (asset_code, json.dumps(before), json.dumps(after), actor, changed_at),
        )
    return {"asset_code": asset_code, **after}


@app.patch("/api/assets/{asset_code}")
def change_asset_status(
    asset_code: str,
    patch: AssetStatusPatch,
    actor: str = Depends(require_operator),
):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _change_asset_status(conn, asset_code, patch, actor)


def _change_asset_status(conn, asset_code: str, patch: AssetStatusPatch, actor: str):
    memo = patch.memo.strip() if patch.memo else None
    asset = conn.execute(
        "SELECT status FROM visible_assets WHERE asset_code = ?", (asset_code,)
    ).fetchone()
    if asset is None:
        raise HTTPException(404, "registered asset not found")
    if asset["status"] == patch.status:
        return {"asset_code": asset_code, "status": patch.status}
    changed_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE assets SET status = ?, updated_at = ? WHERE asset_code = ?",
        (patch.status, changed_at, asset_code),
    )
    conn.execute(
        """INSERT INTO asset_events
           (asset_code, action, before_data, after_data, actor, memo, created_at)
           VALUES (?, 'STATUS_CHANGE', ?, ?, ?, ?, ?)""",
        (
            asset_code,
            json.dumps({"status": asset["status"]}),
            json.dumps({"status": patch.status}),
            actor,
            memo,
            changed_at,
        ),
    )
    return {"asset_code": asset_code, "status": patch.status}


@app.post("/api/assets/{asset_code}/assignments", status_code=201)
def install_asset(
    asset_code: str,
    assignment: AssignmentIn,
    actor: str = Depends(require_operator),
):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _install_asset(conn, asset_code, assignment, actor)


def _install_asset(conn, asset_code: str, assignment: AssignmentIn, actor: str):
    if asset_code == assignment.target_asset_code:
        raise HTTPException(422, "asset cannot be assigned to itself")
    slot = assignment.slot.strip() if assignment.slot else None
    component = conn.execute(
        """SELECT site_type, detailed_location, status FROM visible_assets
           WHERE asset_code = ?""",
        (asset_code,),
    ).fetchone()
    target = conn.execute(
        """SELECT asset_type, site_type, detailed_location FROM visible_assets
           WHERE asset_code = ?""",
        (assignment.target_asset_code,),
    ).fetchone()
    if component is None:
        raise HTTPException(404, "component asset not found")
    if target is None or target["asset_type"] != "SERVER":
        raise HTTPException(422, "assignment target must be a registered SERVER")
    active = conn.execute(
        """SELECT 1 FROM assignments
           WHERE asset_code = ? AND removed_at IS NULL""",
        (asset_code,),
    ).fetchone()
    if active is not None:
        raise HTTPException(409, "asset already has an active assignment")
    installed_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO assignments
           (asset_code, target_asset_code, slot, installed_at, installed_by)
           VALUES (?, ?, ?, ?, ?)""",
        (asset_code, assignment.target_asset_code, slot, installed_at, actor),
    )
    conn.execute(
        """INSERT INTO asset_movements
           (asset_code, action, from_site_type, from_detailed_location,
            to_site_type, to_detailed_location, actor, memo, created_at)
           VALUES (?, 'INSTALL', ?, ?, ?, ?, ?, ?, ?)""",
        (
            asset_code,
            component["site_type"],
            component["detailed_location"],
            target["site_type"],
            target["detailed_location"],
            actor,
            f"{assignment.target_asset_code}{' / ' + slot if slot else ''}",
            installed_at,
        ),
    )
    conn.execute(
        """UPDATE assets SET status = 'IN_USE', site_type = ?,
                  detailed_location = ?, updated_at = ? WHERE asset_code = ?""",
        (target["site_type"], target["detailed_location"], installed_at, asset_code),
    )
    return {
        "asset_code": asset_code,
        "status": "IN_USE",
        "assignment": {
            "target_asset_code": assignment.target_asset_code,
            "slot": slot,
        },
    }


@app.post("/api/assets/{asset_code}/assignments/remove")
def remove_asset_assignment(
    asset_code: str,
    removal: AssignmentRemovalIn,
    actor: str = Depends(require_operator),
):
    location = removal.detailed_location.strip() if removal.detailed_location else None
    reason = removal.reason.strip() if removal.reason else None
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        require_site(conn, removal.site_type)
        asset = conn.execute(
            "SELECT site_type, detailed_location FROM visible_assets WHERE asset_code = ?",
            (asset_code,),
        ).fetchone()
        active = conn.execute(
            """SELECT id, target_asset_code, slot FROM assignments
               WHERE asset_code = ? AND removed_at IS NULL""",
            (asset_code,),
        ).fetchone()
        if asset is None:
            raise HTTPException(404, "component asset not found")
        if active is None:
            raise HTTPException(409, "asset has no active assignment")
        removed_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """UPDATE assignments SET removed_at = ?, removed_by = ?, removal_reason = ?
               WHERE id = ?""",
            (removed_at, actor, reason, active["id"]),
        )
        conn.execute(
            """INSERT INTO asset_movements
               (asset_code, action, from_site_type, from_detailed_location,
                to_site_type, to_detailed_location, actor, memo, created_at)
               VALUES (?, 'REMOVE', ?, ?, ?, ?, ?, ?, ?)""",
            (
                asset_code,
                asset["site_type"],
                asset["detailed_location"],
                removal.site_type,
                location,
                actor,
                reason,
                removed_at,
            ),
        )
        conn.execute(
            """UPDATE assets SET status = 'AVAILABLE', site_type = ?,
                      detailed_location = ?, updated_at = ? WHERE asset_code = ?""",
            (removal.site_type, location, removed_at, asset_code),
        )
    return {
        "asset_code": asset_code,
        "status": "AVAILABLE",
        "site_type": removal.site_type,
        "detailed_location": location,
    }


@app.post("/api/assets/{asset_code}/movements", status_code=201)
def move_asset(
    asset_code: str,
    movement: AssetMovementIn,
    actor: str = Depends(require_operator),
):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _move_asset(conn, asset_code, movement, actor)


def _move_asset(conn, asset_code: str, movement: AssetMovementIn, actor: str):
    detailed_location = movement.detailed_location.strip() if movement.detailed_location else None
    memo = movement.memo.strip() if movement.memo else None
    require_site(conn, movement.site_type)
    current = conn.execute(
        """SELECT site_type, detailed_location FROM visible_assets
           WHERE asset_code = ?""",
        (asset_code,),
    ).fetchone()
    if current is None:
        raise HTTPException(404, "registered asset not found")
    created_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO asset_movements
           (asset_code, action, from_site_type, from_detailed_location,
            to_site_type, to_detailed_location, actor, memo, created_at)
           VALUES (?, 'MOVE', ?, ?, ?, ?, ?, ?, ?)""",
        (
            asset_code,
            current["site_type"],
            current["detailed_location"],
            movement.site_type,
            detailed_location,
            actor,
            memo,
            created_at,
        ),
    )
    conn.execute(
        """UPDATE assets
           SET site_type = ?, detailed_location = ?, updated_at = ?
           WHERE asset_code = ?""",
        (movement.site_type, detailed_location, created_at, asset_code),
    )
    return {
        "asset_code": asset_code,
        "site_type": movement.site_type,
        "detailed_location": detailed_location,
    }


class BulkAssetEdit(BaseModel):
    model_config = {"extra": "forbid"}
    asset_codes: list[str] = Field(min_length=1)
    details: Optional[AssetDetailsPatch] = None
    status_change: Optional[AssetStatusPatch] = None
    movement: Optional[AssetMovementIn] = None
    installation: Optional[AssignmentIn] = None


@app.post("/api/assets/bulk")
def edit_assets(edit: BulkAssetEdit, actor: str = Depends(require_operator)):
    if len(set(edit.asset_codes)) != len(edit.asset_codes):
        raise HTTPException(422, "중복 선택된 자산이 있습니다.")
    if edit.details and "serial_number" in edit.details.model_fields_set:
        raise HTTPException(422, "시리얼 번호는 개별 자산에서 수정하세요.")
    if edit.installation:
        if edit.status_change or edit.movement or edit.installation.slot:
            raise HTTPException(422, "일괄 장착 시 상태, 위치, 슬롯은 따로 지정할 수 없습니다.")
    elif not (edit.status_change or edit.movement or (edit.details and edit.details.model_fields_set)):
        raise HTTPException(422, "수정할 항목을 입력하세요.")

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for code in edit.asset_codes:
            try:
                if edit.details:
                    _update_asset_details(conn, code, edit.details, actor, merge_specs=True)
                if edit.installation:
                    _install_asset(conn, code, edit.installation, actor)
                if edit.status_change:
                    _change_asset_status(conn, code, edit.status_change, actor)
                if edit.movement:
                    _move_asset(conn, code, edit.movement, actor)
            except HTTPException as error:
                message = {
                    "asset already has an active assignment": "이미 장착된 자산입니다.",
                    "assignment target must be a registered SERVER": "등록된 서버를 선택하세요.",
                    "registered asset not found": "등록된 자산을 찾을 수 없습니다.",
                }.get(error.detail, error.detail)
                raise HTTPException(error.status_code, f"{code} · {message}") from error
    return {"quantity": len(edit.asset_codes)}


@app.get("/api/assets/{asset_code}/history")
def asset_history(asset_code: str):
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM visible_assets WHERE asset_code = ?", (asset_code,)
        ).fetchone()
        if exists is None:
            raise HTTPException(404, "registered asset not found")
        movement_rows = conn.execute(
            """SELECT action, from_site_type, from_detailed_location,
                      to_site_type, to_detailed_location, actor, memo, created_at
               FROM asset_movements WHERE asset_code = ?
               ORDER BY created_at DESC, id DESC""",
            (asset_code,),
        ).fetchall()
        status_rows = conn.execute(
            """SELECT action, before_data, after_data, actor, memo, created_at
               FROM asset_events
               WHERE asset_code = ? AND action = 'STATUS_CHANGE'
               ORDER BY created_at DESC, id DESC""",
            (asset_code,),
        ).fetchall()
    history = [dict(row) for row in movement_rows]
    for row in status_rows:
        before = json.loads(row["before_data"])
        after = json.loads(row["after_data"])
        history.append(
            {
                "action": row["action"],
                "before_status": before["status"],
                "after_status": after["status"],
                "actor": row["actor"],
                "memo": row["memo"],
                "created_at": row["created_at"],
            }
        )
    history.sort(key=lambda item: item["created_at"], reverse=True)
    return history


@app.post("/api/assets/{asset_code}/register", status_code=201)
def register_asset(
    asset_code: str,
    registration: AssetRegistrationIn,
    response: Response,
    actor: str = Depends(require_operator),
):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        require_site(conn, registration.site_type)
        label = conn.execute(
            """SELECT registration_status FROM visible_asset_labels
               WHERE asset_code = ?""",
            (asset_code,),
        ).fetchone()
        if label is None:
            raise HTTPException(404, "asset label not found")
        if asset_code.startswith(("SVR-", "SRV-", "NET-")):
            asset_type = "NETWORK" if asset_code.startswith("NET-") else "SERVER"
            if registration.asset_type not in (None, asset_type):
                raise HTTPException(422, f"{asset_code.split('-')[0]} labels always register as {asset_type}")
        elif asset_code.startswith("ASSET-"):
            if registration.asset_type is None:
                raise HTTPException(422, "asset_type is required for ASSET labels")
            if (
                registration.asset_type in ("SERVER", "NETWORK")
                and label["registration_status"] == "UNASSIGNED"
            ):
                prefix = "SVR" if registration.asset_type == "SERVER" else "NET"
                raise HTTPException(422, f"{registration.asset_type} must use an {prefix} label")
            asset_type = registration.asset_type
        else:
            raise HTTPException(422, "unsupported asset code")
        if label["registration_status"] != "UNASSIGNED":
            existing = conn.execute(
                """SELECT asset_type, status, site_type FROM visible_assets
                   WHERE asset_code = ?""",
                (asset_code,),
            ).fetchone()
            if (
                existing is not None
                and existing["asset_type"] == asset_type
                and existing["site_type"] == registration.site_type
            ):
                response.status_code = 200
                return {
                    "asset_code": asset_code,
                    "registration_status": label["registration_status"],
                    "asset_type": existing["asset_type"],
                    "status": existing["status"],
                    "site_type": existing["site_type"],
                }
            raise HTTPException(409, "asset label is already registered differently")

        created_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO assets
               (asset_code, asset_type, status, site_type, created_at, updated_at)
               VALUES (?, ?, 'AVAILABLE', ?, ?, ?)""",
            (
                asset_code,
                asset_type,
                registration.site_type,
                created_at,
                created_at,
            ),
        )
        conn.execute(
            """UPDATE asset_labels SET registration_status = 'REGISTERED'
               WHERE asset_code = ?""",
            (asset_code,),
        )
        conn.execute(
            """INSERT INTO asset_events
               (asset_code, action, before_data, after_data, actor, created_at)
               VALUES (?, 'REGISTER', NULL, ?, ?, ?)""",
            (
                asset_code,
                json.dumps(
                    {
                        "asset_type": asset_type,
                        "status": "AVAILABLE",
                        "site_type": registration.site_type,
                    },
                    ensure_ascii=False,
                ),
                actor,
                created_at,
            ),
        )
    return {
        "asset_code": asset_code,
        "registration_status": "REGISTERED",
        "asset_type": asset_type,
        "status": "AVAILABLE",
        "site_type": registration.site_type,
    }


@app.get("/api/parts")
def list_parts():
    with get_db() as conn:
        parts = conn.execute("SELECT * FROM parts ORDER BY name").fetchall()
        recs = conn.execute("SELECT * FROM records ORDER BY date").fetchall()
        prcs = conn.execute("SELECT * FROM prices ORDER BY date").fetchall()
    recs_by: dict[str, list] = {}
    for r in recs:
        recs_by.setdefault(r["part_id"], []).append({"date": r["date"], "qty": r["qty"]})
    price_by: dict[str, list] = {}
    for r in prcs:
        price_by.setdefault(r["part_id"], []).append({"date": r["date"], "price": r["price"]})
    return [
        {
            "id": p["id"], "name": p["name"], "category": p["category"],
            "idc": p["idc"], "safety": p["safety"],
            "records": recs_by.get(p["id"], []),
            "prices": price_by.get(p["id"], []),
        }
        for p in parts
    ]


@app.post("/api/parts", status_code=201)
def create_part(p: PartIn, _actor: str = Depends(require_admin)):
    pid = "p" + str(int(time.time() * 1000))
    with get_db() as conn:
        conn.execute(
            "INSERT INTO parts (id, name, category, idc, safety, price) VALUES (?,?,?,?,?,?)",
            (pid, p.name, p.category, p.idc, p.safety, p.price),
        )
    return {"id": pid}


@app.patch("/api/parts/{pid}")
def update_part(
    pid: str,
    patch: PartPatch,
    _actor: str = Depends(require_admin),
):
    fields = {k: v for k, v in patch.model_dump().items() if v is not None}
    if not fields:
        return {"ok": True}
    sets = ", ".join(f"{k} = ?" for k in fields)
    with get_db() as conn:
        cur = conn.execute(
            f"UPDATE parts SET {sets} WHERE id = ?", (*fields.values(), pid)
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "part not found")
    return {"ok": True}


@app.delete("/api/parts/{pid}")
def delete_part(pid: str, _actor: str = Depends(require_admin)):
    with get_db() as conn:
        conn.execute("DELETE FROM parts WHERE id = ?", (pid,))
    return {"ok": True}


@app.put("/api/parts/{pid}/records")
def upsert_record(
    pid: str,
    rec: RecordIn,
    _actor: str = Depends(require_admin),
):
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM parts WHERE id = ?", (pid,)).fetchone()
        if not exists:
            raise HTTPException(404, "part not found")
        conn.execute(
            """INSERT INTO records (part_id, date, qty) VALUES (?,?,?)
               ON CONFLICT(part_id, date) DO UPDATE SET qty = excluded.qty""",
            (pid, rec.date, rec.qty),
        )
    return {"ok": True}


@app.put("/api/parts/{pid}/prices")
def upsert_price(
    pid: str,
    pr: PriceIn,
    _actor: str = Depends(require_admin),
):
    """견적 날짜별 단가 입력/갱신 (같은 날짜면 덮어씀)."""
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM parts WHERE id = ?", (pid,)).fetchone()
        if not exists:
            raise HTTPException(404, "part not found")
        conn.execute(
            """INSERT INTO prices (part_id, date, price) VALUES (?,?,?)
               ON CONFLICT(part_id, date) DO UPDATE SET price = excluded.price""",
            (pid, pr.date, pr.price),
        )
    return {"ok": True}


# ---------- 정적 페이지 ----------
@app.get("/health")
def health():
    with get_db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "database": "ready"}


@app.get("/")
def landing():
    return FileResponse(os.path.join(BASE_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/app")
def index():
    return FileResponse(os.path.join(BASE_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/mobile")
def mobile():
    return FileResponse(os.path.join(BASE_DIR, "mobile.html"), headers={"Cache-Control": "no-cache"})


@app.get("/a/{asset_code}")
def asset_deep_link(asset_code: str):
    return FileResponse(os.path.join(BASE_DIR, "mobile.html"), headers={"Cache-Control": "no-cache"})


@app.get("/mobile.css")
def mobile_styles():
    return FileResponse(os.path.join(BASE_DIR, "mobile.css"), media_type="text/css")


@app.get("/dashboard.css")
def dashboard_styles():
    return FileResponse(os.path.join(BASE_DIR, "dashboard.css"), media_type="text/css")


@app.get("/label-10mm-preview")
def label_10mm_preview():
    return FileResponse(os.path.join(BASE_DIR, "label-10mm-preview.html"), headers={"Cache-Control": "no-cache"})


@app.get("/specification-form.js")
def specification_form_script():
    return FileResponse(os.path.join(BASE_DIR, "specification-form.js"), media_type="text/javascript")


@app.get("/dashboard.js")
def dashboard_script():
    return FileResponse(
        os.path.join(BASE_DIR, "dashboard.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/purchase-quotes.js")
def purchase_quotes_script():
    return FileResponse(
        os.path.join(BASE_DIR, "purchase-quotes.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/mobile.js")
def mobile_script():
    return FileResponse(
        os.path.join(BASE_DIR, "mobile.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/manifest.webmanifest")
def web_manifest():
    return FileResponse(
        os.path.join(BASE_DIR, "manifest.webmanifest"),
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
def service_worker():
    return FileResponse(
        os.path.join(BASE_DIR, "sw.js"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/icon-192.svg")
def icon_192():
    return FileResponse(os.path.join(BASE_DIR, "icon-192.svg"), media_type="image/svg+xml")


@app.get("/icon-512.svg")
def icon_512():
    return FileResponse(os.path.join(BASE_DIR, "icon-512.svg"), media_type="image/svg+xml")


init_db()
