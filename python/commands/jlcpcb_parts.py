"""
JLCPCB Parts Database Manager

Manages local SQLite database of JLCPCB parts for fast searching
and component selection.
"""

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils.platform_helper import PlatformHelper

logger = logging.getLogger("kicad_interface")

# A freshly built database that could not replace the live one (because the
# live file was locked) is parked next to it under this suffix and swapped in
# by the next ``JLCPCBPartsManager`` that opens the path (#1).
PENDING_DB_SUFFIX = ".new"


class DatabaseLockedError(RuntimeError):
    """The live database file could not be replaced because it is held open."""

    def __init__(self, message: str, target: str, pending: Optional[str] = None):
        super().__init__(message)
        self.target = target
        self.pending = pending


def replace_with_retry(
    src: os.PathLike,
    dst: os.PathLike,
    attempts: int = 6,
    initial_delay: float = 0.25,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """``os.replace(src, dst)`` with exponential backoff on ``PermissionError``.

    On Windows a file that another handle holds open without
    ``FILE_SHARE_DELETE`` (SQLite does exactly that) cannot be replaced:
    ``os.replace`` raises ``PermissionError`` (WinError 32 / 5). Short-lived
    holders -- an antivirus scan, the search indexer, a cursor that is being
    finalized -- usually let go within a second, so retry with backoff before
    giving up. The final ``PermissionError`` is re-raised unchanged.
    """
    delay = initial_delay
    for attempt in range(1, attempts + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= attempts:
                raise
            logger.info(
                f"Replacing {dst} failed (file in use), retry {attempt}/{attempts - 1} "
                f"in {delay:.2f}s"
            )
            sleep(delay)
            delay = min(delay * 2, 4.0)


def pending_db_path(db_path: str) -> str:
    return str(db_path) + PENDING_DB_SUFFIX


def apply_pending_database_swap(db_path: str) -> bool:
    """Swap in a database parked by a download whose replace was blocked.

    Returns True when a pending database was installed. Never raises: if the
    live file is still locked the pending file is left for the next attempt.
    """
    if not db_path:
        return False
    pending = pending_db_path(db_path)
    if not os.path.isfile(pending):
        return False
    try:
        replace_with_retry(pending, db_path, attempts=2, initial_delay=0.1)
    except OSError as exc:
        logger.warning(
            f"A newer JLCPCB database is waiting at {pending} but {db_path} is still in "
            f"use ({exc}). Stop other KiCad MCP server processes, then re-run "
            "download_jlcpcb_database or restart the server to install it."
        )
        return False
    logger.info(f"Installed pending JLCPCB database {pending} -> {db_path}")
    return True


def _build_fts_match_query(query: str) -> str:
    """Turn a free-text search into a safe FTS5 MATCH expression.

    Each whitespace-delimited term becomes a quoted prefix phrase
    (``"term"*``), so FTS5 special characters — most importantly the hyphen in
    real MPNs like ``SHT41-AD1F-R2`` — are treated as literal text rather than
    query operators. Without quoting, FTS5 parses ``SHT41-AD1F-R2*`` as a
    column filter / NOT expression and raises ``no such column: AD1F``, which
    ``search_parts`` swallowed into an empty result — so searching by a real
    MPN silently found nothing.

    Embedded double quotes are escaped by doubling. A trailing ``*`` the caller
    already supplied is normalized so the term stays a prefix match.

    Args:
        query: Raw free-text query (e.g. ``"SHT41-AD1F-R2"`` or ``"10k 0603"``).

    Returns:
        An FTS5 MATCH string, e.g. ``'"sht41-ad1f-r2"*'`` or ``'"10k"* "0603"*'``.
    """
    terms = []
    for term in query.strip().split():
        if term.endswith("*"):
            term = term[:-1]
        if not term:
            continue
        escaped = term.replace('"', '""')
        terms.append(f'"{escaped}"*')
    return " ".join(terms)


class JLCPCBPartsManager:
    """
    Manages local database of JLCPCB parts

    Provides fast parametric search, filtering, and package-to-footprint mapping.
    """

    def __init__(self, db_path: Optional[str] = None):
        """
        Initialize parts database manager

        Args:
            db_path: Path to SQLite database file (default: platform-specific
                user data directory, e.g. ~/.local/share/kicad-mcp/jlcpcb_parts.db
                on Linux). See PlatformHelper.get_data_dir() for platform paths.
        """
        self.conn: Optional[sqlite3.Connection] = None
        self.db_path = db_path or ""

        if db_path is None:
            data_dir = PlatformHelper.get_data_dir()
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
            except (PermissionError, OSError) as exc:
                logger.warning(
                    "Cannot create JLCPCB data directory %s: %s. "
                    "JLCPCB parts database will be disabled.",
                    data_dir,
                    exc,
                )
                return  # self.conn stays None — disabled

            db_path = str(data_dir / "jlcpcb_parts.db")
            self.db_path = db_path

        # A previous download may have built a new database but been unable to
        # swap it in because the old file was locked (Windows WinError 32, #1).
        # Finish that swap now, before we open (and lock) the old file ourselves.
        apply_pending_database_swap(self.db_path)

        try:
            self._init_database()
        except sqlite3.OperationalError as exc:
            logger.warning(
                "Cannot open JLCPCB parts database at %s: %s. "
                "JLCPCB parts database will be disabled.",
                self.db_path,
                exc,
            )
            self.close()

    def _init_database(self) -> None:
        """Initialize SQLite database with schema"""
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row  # Return rows as dicts

        cursor = self.conn.cursor()

        # Create components table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS components (
                lcsc TEXT PRIMARY KEY,
                category TEXT,
                subcategory TEXT,
                mfr_part TEXT,
                package TEXT,
                solder_joints INTEGER,
                manufacturer TEXT,
                library_type TEXT,
                description TEXT,
                datasheet TEXT,
                stock INTEGER,
                price_json TEXT,
                last_updated INTEGER
            )
        """)

        # Create indexes for fast searching
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_category ON components(category, subcategory)"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_package ON components(package)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_manufacturer ON components(manufacturer)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_type ON components(library_type)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_mfr_part ON components(mfr_part)")

        # Full-text search index for descriptions
        cursor.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS components_fts USING fts5(
                lcsc,
                description,
                mfr_part,
                manufacturer,
                content=components
            )
        """)

        self.conn.commit()
        cursor.close()
        logger.info(f"Initialized JLCPCB parts database at {self.db_path}")

    def import_parts(
        self, parts: List[Dict], progress_callback: Optional[Callable[..., Any]] = None
    ) -> None:
        """
        Import parts into database from JLCPCB API response

        Args:
            parts: List of part dicts from JLCPCB API
            progress_callback: Optional callback(current, total, message)
        """
        if self.conn is None:
            logger.warning("JLCPCB database not available — skipping import_parts")
            return
        cursor = self.conn.cursor()
        imported = 0
        skipped = 0

        for i, part in enumerate(parts):
            try:
                # Extract price breaks
                price_json = json.dumps(part.get("prices", []))

                # Determine library type
                library_type = self._determine_library_type(part)

                cursor.execute(
                    """
                    INSERT OR REPLACE INTO components (
                        lcsc, category, subcategory, mfr_part, package,
                        solder_joints, manufacturer, library_type, description,
                        datasheet, stock, price_json, last_updated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        part.get("componentCode"),  # lcsc
                        part.get("firstSortName"),  # category
                        part.get("secondSortName"),  # subcategory
                        part.get("componentModelEn"),  # mfr_part
                        part.get("componentSpecificationEn"),  # package
                        part.get("soldPoint"),  # solder_joints
                        part.get("componentBrandEn"),  # manufacturer
                        library_type,  # library_type
                        part.get("describe"),  # description
                        part.get("dataManualUrl"),  # datasheet
                        part.get("stockCount", 0),  # stock
                        price_json,  # price_json
                        int(datetime.now().timestamp()),  # last_updated
                    ),
                )

                imported += 1

                if progress_callback and (i + 1) % 1000 == 0:
                    progress_callback(i + 1, len(parts), f"Imported {imported} parts...")

            except Exception as e:
                logger.error(f"Error importing part {part.get('componentCode')}: {e}")
                skipped += 1

        # Update FTS index
        cursor.execute("""
            INSERT INTO components_fts(components_fts, rowid, lcsc, description, mfr_part, manufacturer)
            SELECT 'rebuild', rowid, lcsc, description, mfr_part, manufacturer FROM components
        """)

        self.conn.commit()
        cursor.close()
        logger.info(f"Import complete: {imported} parts imported, {skipped} skipped")

    def _determine_library_type(self, part: Dict) -> str:
        """Determine if part is Basic, Extended, or Preferred"""
        # JLCPCB API should provide this, but if not, we infer from assembly type
        assembly_type = part.get("assemblyType", "")

        if "Basic" in assembly_type or part.get("libraryType") == "base":
            return "Basic"
        elif "Extended" in assembly_type:
            return "Extended"
        elif "Prefer" in assembly_type:
            return "Preferred"
        else:
            return "Extended"  # Default to Extended

    def import_jlcsearch_parts(
        self, parts: List[Dict], progress_callback: Optional[Callable[..., Any]] = None
    ) -> None:
        """
        Import parts into database from JLCSearch API response

        Args:
            parts: List of part dicts from JLCSearch API
            progress_callback: Optional callback(current, total, message)
        """
        if self.conn is None:
            logger.warning("JLCPCB database not available — skipping import_jlcsearch_parts")
            return
        cursor = self.conn.cursor()
        imported = 0
        skipped = 0

        for i, part in enumerate(parts):
            try:
                # JLCSearch format is different from official API
                # LCSC is an integer, we need to add 'C' prefix
                lcsc = part.get("lcsc")
                if isinstance(lcsc, int):
                    lcsc = f"C{lcsc}"

                # Build price JSON from jlcsearch single price
                price = part.get("price") or part.get("price1")
                price_json = json.dumps([{"qty": 1, "price": price}] if price else [])

                # Determine library type from is_basic flag
                library_type = "Basic" if part.get("is_basic") else "Extended"
                if part.get("is_preferred"):
                    library_type = "Preferred"

                # Extract description from various fields
                description_parts = []
                if "resistance" in part:
                    description_parts.append(f"{part['resistance']}Ω")
                if "capacitance" in part:
                    description_parts.append(f"{part['capacitance']}F")
                if "tolerance_fraction" in part:
                    tol = part["tolerance_fraction"] * 100
                    description_parts.append(f"±{tol}%")
                if "power_watts" in part:
                    description_parts.append(f"{part['power_watts']}mW")
                if "voltage" in part:
                    description_parts.append(f"{part['voltage']}V")

                description = part.get("description", " ".join(description_parts))

                cursor.execute(
                    """
                    INSERT OR REPLACE INTO components (
                        lcsc, category, subcategory, mfr_part, package,
                        solder_joints, manufacturer, library_type, description,
                        datasheet, stock, price_json, last_updated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        lcsc,  # lcsc with C prefix
                        part.get("category", ""),  # category
                        part.get("subcategory", ""),  # subcategory
                        part.get("mfr", ""),  # mfr_part
                        part.get("package", ""),  # package
                        0,  # solder_joints (not in jlcsearch)
                        part.get("manufacturer", ""),  # manufacturer
                        library_type,  # library_type
                        description,  # description
                        "",  # datasheet (not in jlcsearch)
                        part.get("stock", 0),  # stock
                        price_json,  # price_json
                        int(datetime.now().timestamp()),  # last_updated
                    ),
                )

                imported += 1

                if progress_callback and (i + 1) % 1000 == 0:
                    progress_callback(i + 1, len(parts), f"Imported {imported} parts...")

            except Exception as e:
                logger.error(f"Error importing part {part.get('lcsc')}: {e}")
                skipped += 1

        # Update FTS index
        cursor.execute("""
            INSERT INTO components_fts(components_fts)
            VALUES('rebuild')
        """)

        self.conn.commit()
        cursor.close()
        logger.info(f"Import complete: {imported} parts imported, {skipped} skipped")

    def search_parts(
        self,
        query: Optional[str] = None,
        category: Optional[str] = None,
        package: Optional[str] = None,
        library_type: Optional[str] = None,
        manufacturer: Optional[str] = None,
        in_stock: bool = True,
        limit: int = 20,
    ) -> List[Dict]:
        """
        Search for parts with filters

        Args:
            query: Free-text search (searches description, mfr part, LCSC)
            category: Filter by category name
            package: Filter by package type
            library_type: Filter by "Basic", "Extended", or "Preferred"
            manufacturer: Filter by manufacturer name
            in_stock: Only return parts with stock > 0
            limit: Maximum number of results

        Returns:
            List of matching parts
        """
        if self.conn is None:
            logger.warning("JLCPCB database not available — skipping search_parts")
            return []
        cursor = self.conn.cursor()

        # Build query
        sql_parts = ["SELECT * FROM components WHERE 1=1"]
        params = []

        if query:
            # Use FTS for text search. Each term becomes a quoted prefix phrase
            # (e.g. "BQ25895" -> '"BQ25895"*' so FTS matches "BQ25895RTWR"), which
            # also makes hyphenated MPNs like "SHT41-AD1F-R2" literal text instead
            # of FTS operators. See _build_fts_match_query.
            fts_query = _build_fts_match_query(query)
            if fts_query:
                sql_parts.append("""
                    AND lcsc IN (
                        SELECT lcsc FROM components_fts
                        WHERE components_fts MATCH ?
                    )
                """)
                params.append(fts_query)

        if category:
            sql_parts.append("AND category LIKE ?")
            params.append(f"%{category}%")

        if package:
            sql_parts.append("AND package LIKE ?")
            params.append(f"%{package}%")

        if library_type:
            sql_parts.append("AND library_type = ?")
            params.append(library_type)

        if manufacturer:
            sql_parts.append("AND manufacturer LIKE ?")
            params.append(f"%{manufacturer}%")

        if in_stock:
            sql_parts.append("AND stock > 0")

        sql_parts.append("LIMIT ?")
        params.append(limit)

        sql = " ".join(sql_parts)

        try:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"Search error: {e}")
            return []
        finally:
            # Finalize the statement now: a lingering cursor keeps the file
            # handle alive after close() on Windows (#1 WinError 32).
            cursor.close()

    def get_part_info(self, lcsc_number: str) -> Optional[Dict]:
        """
        Get detailed information for specific LCSC part

        Args:
            lcsc_number: LCSC part number (e.g., "C25804")

        Returns:
            Part info dict or None if not found
        """
        if self.conn is None:
            return None
        with closing(self.conn.cursor()) as cursor:
            cursor.execute("SELECT * FROM components WHERE lcsc = ?", (lcsc_number,))
            row = cursor.fetchone()

        if row:
            part = dict(row)
            # Parse price JSON
            if part.get("price_json"):
                try:
                    part["price_breaks"] = json.loads(part["price_json"])
                except:
                    part["price_breaks"] = []
            return part
        return None

    def get_database_stats(self) -> Dict:
        """Get statistics about the database"""
        if self.conn is None:
            return {
                "total_parts": 0,
                "basic_parts": 0,
                "extended_parts": 0,
                "in_stock": 0,
                "db_path": self.db_path,
            }
        with closing(self.conn.cursor()) as cursor:
            cursor.execute("SELECT COUNT(*) as total FROM components")
            total = cursor.fetchone()["total"]

            cursor.execute("SELECT COUNT(*) as basic FROM components WHERE library_type = 'Basic'")
            basic = cursor.fetchone()["basic"]

            cursor.execute(
                "SELECT COUNT(*) as extended FROM components WHERE library_type = 'Extended'"
            )
            extended = cursor.fetchone()["extended"]

            cursor.execute("SELECT COUNT(*) as in_stock FROM components WHERE stock > 0")
            in_stock = cursor.fetchone()["in_stock"]

        return {
            "total_parts": total,
            "basic_parts": basic,
            "extended_parts": extended,
            "in_stock": in_stock,
            "db_path": self.db_path,
        }

    def map_package_to_footprint(self, package: str) -> List[str]:
        """
        Map JLCPCB package name to KiCAD footprint(s)

        Args:
            package: JLCPCB package name (e.g., "0603", "SOT-23")

        Returns:
            List of possible KiCAD footprint library refs
        """
        # Load mapping from JSON file or use defaults
        mappings = {
            "0402": [
                "Resistor_SMD:R_0402_1005Metric",
                "Capacitor_SMD:C_0402_1005Metric",
                "LED_SMD:LED_0402_1005Metric",
            ],
            "0603": [
                "Resistor_SMD:R_0603_1608Metric",
                "Capacitor_SMD:C_0603_1608Metric",
                "LED_SMD:LED_0603_1608Metric",
            ],
            "0805": ["Resistor_SMD:R_0805_2012Metric", "Capacitor_SMD:C_0805_2012Metric"],
            "1206": ["Resistor_SMD:R_1206_3216Metric", "Capacitor_SMD:C_1206_3216Metric"],
            "SOT-23": ["Package_TO_SOT_SMD:SOT-23", "Package_TO_SOT_SMD:SOT-23-3"],
            "SOT-23-5": ["Package_TO_SOT_SMD:SOT-23-5"],
            "SOT-23-6": ["Package_TO_SOT_SMD:SOT-23-6"],
            "SOIC-8": ["Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"],
            "SOIC-16": ["Package_SO:SOIC-16_3.9x9.9mm_P1.27mm"],
            "QFN-20": ["Package_DFN_QFN:QFN-20-1EP_4x4mm_P0.5mm_EP2.5x2.5mm"],
            "QFN-32": ["Package_DFN_QFN:QFN-32-1EP_5x5mm_P0.5mm_EP3.45x3.45mm"],
        }

        # Normalize package name
        package_normalized = package.strip().upper()

        for key, footprints in mappings.items():
            if key.upper() in package_normalized:
                return footprints

        return []

    def suggest_alternatives(self, lcsc_number: str, limit: int = 5) -> List[Dict]:
        """
        Find alternative parts similar to the given LCSC number

        Prioritizes: cheaper price, higher stock, Basic library type

        Args:
            lcsc_number: Reference LCSC part number
            limit: Maximum alternatives to return

        Returns:
            List of alternative parts
        """
        part = self.get_part_info(lcsc_number)
        if not part:
            return []

        # Search for parts in same category with same package
        alternatives = self.search_parts(
            category=part["subcategory"], package=part["package"], in_stock=True, limit=limit * 3
        )

        # Filter out the original part
        alternatives = [p for p in alternatives if p["lcsc"] != lcsc_number]

        # Sort by: Basic first, then by price, then by stock
        def sort_key(p: Dict[str, Any]) -> Tuple[int, float, int]:
            is_basic = 1 if p.get("library_type") == "Basic" else 0
            try:
                prices = json.loads(p.get("price_json", "[]"))
                price = float(prices[0].get("price", 999)) if prices else 999
            except:
                price = 999
            stock = p.get("stock", 0)

            return (-is_basic, price, -stock)

        alternatives.sort(key=sort_key)

        return alternatives[:limit]

    def is_empty(self) -> bool:
        """True when the database is missing, unopened or holds no parts (#130)."""
        if self.conn is None:
            return True
        try:
            with closing(self.conn.cursor()) as cursor:
                return cursor.execute("SELECT 1 FROM components LIMIT 1").fetchone() is None
        except sqlite3.Error:
            return True

    def close(self) -> None:
        """Close the database connection and release the file handle.

        Safe to call repeatedly. Any error from sqlite during close is logged,
        not raised, so callers that close before swapping the file (#1) can
        always proceed to the swap.
        """
        conn, self.conn = self.conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"Closing JLCPCB database failed: {exc}")


# --------------------------------------------------------------------------- #
# Fallback to the jlcparts source cache (MCP_ISSUES #130)
# --------------------------------------------------------------------------- #
#
# ``search_jlcpcb_parts`` / ``get_jlcpcb_part`` read only ``jlcpcb_parts.db``. When a
# download's final swap failed (WinError 32: another server process held the file
# open), that file stayed empty while the downloaded source
# (``jlcparts_cache/cdfer.sqlite3``) was kept, so C114409 / C9006 came back "not found"
# although the cache (which ``jlc_bom_report`` reads) had them. These helpers answer
# from the cache, read-only, whenever the server's own database is empty or lacks the
# part, and say so (``source: "jlcparts-cache"`` plus the data date).

CACHE_SOURCE = "jlcparts-cache"


def cache_db_path() -> Path:
    """The downloader's source cache (yaqwsx/CDFER SQLite)."""
    return PlatformHelper.get_data_dir() / "jlcparts_cache" / "cdfer.sqlite3"


def open_cache_db(path: Optional[Path] = None) -> Any:
    """A read-only ``jlc_sourcing.PartsDB`` on the source cache, or None."""
    from commands.jlc_sourcing import PartsDB

    p = Path(path) if path else cache_db_path()
    try:
        if not p.is_file() or p.stat().st_size == 0:
            return None
        db = PartsDB(p)
    except Exception as exc:  # unreadable / not a parts DB: no fallback
        logger.debug(f"jlcparts cache {p} not usable: {exc}")
        return None
    if db.count_hint() == 0:
        db.close()
        return None
    return db


_LIBRARY_NAMES = {"basic": "Basic", "preferred": "Preferred", "extended": "Extended"}


def cache_part_row(part: Dict[str, Any]) -> Dict[str, Any]:
    """A ``PartsDB`` part in the shape ``JLCPCBPartsManager`` rows have."""
    prices = part.get("prices") or []
    return {
        "lcsc": part["lcsc"],
        "category": part.get("category", ""),
        "subcategory": part.get("subcategory", ""),
        "mfr_part": part.get("mfr", ""),
        "package": part.get("package", ""),
        "manufacturer": part.get("manufacturer", ""),
        "library_type": _LIBRARY_NAMES.get(part.get("libraryType") or "", "Extended"),
        "description": part.get("description", ""),
        "stock": part.get("stock", 0),
        "price_json": json.dumps(prices),
        "price_breaks": prices,
        "attributes": part.get("attributes") or {},
    }


def _fallback_note(db: Any) -> Dict[str, Any]:
    info = db.describe()
    return {
        "source": CACHE_SOURCE,
        "cachePath": info.get("path"),
        **{k: info[k] for k in ("dataDate", "ageDays") if k in info},
    }


def search_parts_with_fallback(manager: JLCPCBPartsManager, params: Dict[str, Any]) -> Dict:
    """``search_jlcpcb_parts``: the server's database, else the jlcparts cache (#130)."""
    library_type = params.get("library_type", "All")
    if library_type == "All":
        library_type = None
    try:
        limit = max(1, int(params.get("limit", 20) or 20))
    except (TypeError, ValueError):
        limit = 20
    query = params.get("query")
    in_stock = params.get("in_stock", True)
    empty = manager.is_empty()
    parts: List[Dict] = []
    if not empty:
        parts = manager.search_parts(
            query=query,
            category=params.get("category"),
            package=params.get("package"),
            library_type=library_type,
            manufacturer=params.get("manufacturer"),
            in_stock=in_stock,
            limit=limit,
        )
        for part in parts:
            if part.get("price_json"):
                try:
                    part["price_breaks"] = json.loads(part["price_json"])
                except (TypeError, ValueError):
                    part["price_breaks"] = []
        if parts:
            return {"success": True, "parts": parts, "count": len(parts), "source": "local-db"}
    db = open_cache_db()
    if db is None:
        out = {"success": True, "parts": [], "count": 0, "source": "local-db"}
        if empty:
            out["warning"] = (
                f"The JLCPCB parts database {manager.db_path} is empty and no jlcparts cache "
                "was found: run download_jlcpcb_database."
            )
        return out
    with db:
        found = db.search(
            query,
            params.get("category"),
            params.get("package"),
            library_type,
            params.get("manufacturer"),
            bool(in_stock),
            limit,
        )
        note = _fallback_note(db)
    rows = [cache_part_row(p) for p in found]
    why = "is empty" if empty else "has no match"
    out = {"success": True, "parts": rows, "count": len(rows), **note}
    out["note"] = (
        f"{manager.db_path or 'jlcpcb_parts.db'} {why}: answered from the jlcparts cache"
        + (f" (data {note['dataDate']}, {note['ageDays']} days old)" if "dataDate" in note else "")
        + "."
    )
    return out


def get_part_from_cache(lcsc: str) -> Optional[Dict[str, Any]]:
    """One part from the jlcparts cache with its data date, or None (#130)."""
    db = open_cache_db()
    if db is None:
        return None
    with db:
        part = db.get(lcsc)
        if part is None:
            return None
        row = cache_part_row(part)
        note = _fallback_note(db)
        date = db.part_date(lcsc)
    if date:
        note["dataDate"] = date
    row["stockDate"] = note.get("dataDate")
    row["_note"] = note
    return row


def cache_stats() -> Optional[Dict[str, Any]]:
    """Path, part count and data date of the jlcparts cache, or None."""
    db = open_cache_db()
    if db is None:
        return None
    with db:
        try:
            total = db.conn.execute(
                f"SELECT COUNT(*) FROM [{db.relation}] WHERE {db.present_sql}"
            ).fetchone()[0]
        except sqlite3.Error:
            total = None
        return {"total_parts": total, **_fallback_note(db)}


if __name__ == "__main__":
    # Test the parts manager
    logging.basicConfig(level=logging.INFO)

    manager = JLCPCBPartsManager()

    # Get stats
    stats = manager.get_database_stats()
    print(f"\nDatabase Statistics:")
    print(f"  Total parts: {stats['total_parts']}")
    print(f"  Basic parts: {stats['basic_parts']}")
    print(f"  Extended parts: {stats['extended_parts']}")
    print(f"  In stock: {stats['in_stock']}")
    print(f"  Database: {stats['db_path']}")

    if stats["total_parts"] > 0:
        print("\nSearching for '10k resistor'...")
        results = manager.search_parts(query="10k resistor", limit=5)
        for part in results:
            print(
                f"  {part['lcsc']}: {part['mfr_part']} - {part['description']} ({part['library_type']})"
            )
