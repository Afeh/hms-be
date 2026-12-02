"""Back-fill the hospital's paper patient register from a CSV export.

The spreadsheet the hospital kept by hand is messy: dates in several shapes,
ages instead of dates of birth, two-digit years, stray slashes and the partner
number (``UNIT NO``) reused for different people. This script maps each row onto
the same ``PatientCreate`` payload the registration form posts, so imported
patients go through the normal validation, phone normalisation, patient-number
allocation and display-name rules.

Run from the backend directory. It is a dry run unless ``--commit`` is passed:

    uv run python scripts/import_patients.py
    uv run python scripts/import_patients.py --commit --allow-production

Rows that cannot be imported (no usable date of birth, mostly) are listed with
their unit number so they can be fixed in the spreadsheet and the script re-run;
rows already in the database are skipped, so re-running is safe.

Every committed insert is recorded in a manifest under ``scripts/.import/`` so
``--rollback`` can delete exactly what a run added.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from bson import ObjectId
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.context import RequestContext, set_context
from app.db import TenantConnectionRegistry, TenantStore
from app.db.patients import PATIENTS_COLLECTION
from app.schemas.patient import (
    NextOfKinSchema,
    PatientAddressSchema,
    PatientCreate,
    PatientMaritalStatus,
    PatientNameSchema,
    PatientSex,
)
from app.services.patients import register_patient

DEFAULT_CSV = "existing_patient_details.csv"
DEFAULT_TENANT = "shalom-specialist-hospital"
MANIFEST_DIR = Path(__file__).with_name(".import")

COLUMNS = {
    "surname": "SURNAME",
    "other_names": "OTHER NAMES",
    "unit": "UNIT NO",
    "sex": "SEX",
    "dob": "DOB",
    "marital": "MARITAL STATUS",
    "religion": "RELIGION",
    "registered": "DATE OF REG",
    "occupation": "OCCUPATION",
    "employer": "NAME AND ADDRESS OF EMPLOYER",
    "phone": "G.S.M NO",
    "address": "RESIDENTIAL ADDRESS",
    "town": "HOME TOWN",
    "kin_name": "NAME OF NEXT OF KIN",
    "state": "STATE OF ORIGIN",
    "kin_relationship": "RELATIONSHIP",
    "nationality": "NATIONALITY",
    "kin_address": "ADDRESS OF NEXT OF KIN",
    "referred_by": "REFERRED BY (NAME & ADDRESS)",
}

SEX: dict[str, PatientSex] = {"M": "male", "F": "female", "MALE": "male", "FEMALE": "female"}
MARITAL: dict[str, PatientMaritalStatus] = {
    "M": "married",
    "S": "single",
    "D": "divorced",
    "W": "widowed",
    "SEPARATED": "separated",
}
NATIONALITY: dict[str, str] = {
    "NIGERIAN": "NG",
    "NIGERAN": "NG",  # misspelt in the spreadsheet
    "GUINEA": "GN",
    "GUINEAN": "GN",
    "SIERRA LEONE": "SL",
    "SIERRA LEONEAN": "SL",
    "GHANAIAN": "GH",
    "GHANA": "GH",
}
MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


class RowProblemError(Exception):
    """A row that cannot be turned into a patient."""


@dataclass(frozen=True, slots=True)
class Prepared:
    line: int
    unit: str
    payload: PatientCreate
    registered_at: datetime
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Skipped:
    line: int
    unit: str
    reason: str


# ---------------------------------------------------------------------------
# Field parsing
# ---------------------------------------------------------------------------


def _text(row: dict[str, Any], key: str) -> str:
    return re.sub(r"\s+", " ", row.get(COLUMNS[key]) or "").strip()


def _titled(value: str) -> str | None:
    """Title-case a shouty spreadsheet cell, leaving mixed case alone."""
    if not value:
        return None
    return value.title() if value == value.upper() else value


def _year(token: str) -> int:
    value = int(token)
    if len(token) <= 2:
        return 1900 + value if value >= 30 else 2000 + value
    return value


def _safe_date(year: int, month: int, day: int) -> date:
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise RowProblemError("unreadable date") from exc


def _parse_date(raw: str, *, anchor_year: int) -> tuple[date, bool]:
    """Return the date *raw* names, and whether the day is only approximate."""
    value = re.sub(r"\s+", "", (raw or "").replace("?", "/")).strip("/")
    if not value:
        raise RowProblemError("no date")

    # A plain day/month/year, tolerating repeated separators (24/6//2024). The
    # spreadsheet is day-first except where a cell is plainly month-first.
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", re.sub(r"/{2,}", "/", value))
    if match:
        first, second = int(match.group(1)), int(match.group(2))
        year = _year(match.group(3))
        day, month = (second, first) if second > 12 else (first, second)
        return _safe_date(year, month, day), False

    # A day and month run together with no separator, as in 271/25.
    match = re.fullmatch(r"(\d{2})(\d)/(\d{2,4})", value)
    if match:
        day, month, year = int(match.group(1)), int(match.group(2)), _year(match.group(3))
        return _safe_date(year, month, day), True

    # An age in years, as in "54 YEARS": derive the birth year, approximate the day.
    match = re.fullmatch(r"(\d{1,3})\s*YEARS?", value.upper())
    if match:
        return date(anchor_year - int(match.group(1)), 1, 1), True

    # A month and year, as in Mar-63: the day of the month was never recorded.
    match = re.fullmatch(r"([A-Za-z]{3})-?(\d{2,4})", value)
    if match and match.group(1).lower() in MONTHS:
        return date(_year(match.group(2)), MONTHS[match.group(1).lower()], 1), True

    # A bare year.
    if re.fullmatch(r"\d{4}", value):
        return date(int(value), 1, 1), True

    # A day and month with the year left off cannot be placed in time.
    if re.fullmatch(r"\d{1,2}-[A-Za-z]{3}", value):
        raise RowProblemError("date of birth has a day and month but no year")

    raise RowProblemError("unreadable date")


def _unit_year(unit: str) -> int | None:
    match = re.fullmatch(r"[A-Za-z]+/\d+/(\d{2,4})", unit)
    if not match:
        return None
    try:
        return _year(match.group(1))
    except ValueError:
        return None


def _phone(raw: str) -> tuple[str | None, str | None]:
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None, None
    if len(digits) == 10 and digits[0] in "789":
        return "+234" + digits, None
    if len(digits) == 11 and digits.startswith("0"):
        return "+234" + digits[1:], None
    return digits, "phone number is not a full 10-digit mobile; kept as typed"


def _registration(raw: str, unit: str, today: date) -> tuple[date, str | None]:
    """The date the patient was registered, falling back to the unit-number year."""
    value: date | None = None
    note: str | None = None
    try:
        value, _approximate = _parse_date(raw, anchor_year=today.year)
    except RowProblemError:
        note = "registration date missing or unreadable; used 1 January of the unit-number year"

    # A couple of cells carry the year of birth here; the hospital did not exist then.
    if value is not None and value.year < 2000:
        note = (
            f"registration date read as {value.year}, which cannot be right; "
            "used 1 January of the unit-number year"
        )
        value = None

    if value is None:
        year = _unit_year(unit)
        if year is None:
            raise RowProblemError("no usable registration date and no year in the unit number")
        value = date(year, 1, 1)

    if value > today:
        return today, "registration date was in the future; clamped to today"
    return value, note


def _next_of_kin(row: dict[str, Any]) -> list[NextOfKinSchema]:
    name = _text(row, "kin_name")
    if not name:
        return []
    return [
        NextOfKinSchema(
            name=_titled(name) or name,
            relationship=_titled(_text(row, "kin_relationship")),
            address=_text(row, "kin_address") or None,
        )
    ]


def build(row: dict[str, Any], *, line: int, today: date) -> Prepared:
    """Turn one spreadsheet row into the payload the registration form sends."""
    notes: list[str] = []

    unit = _text(row, "unit").upper().replace(" ", "")
    if not unit:
        raise RowProblemError("no unit number")

    surname = _titled(_text(row, "surname"))
    if not surname:
        raise RowProblemError("no surname")
    given = _text(row, "other_names").split()
    family = surname.split()
    if not given and len(family) > 1:
        # Some rows hold the whole name in the surname column.
        surname, given = family[-1], family[:-1]
        notes.append("full name was in the surname column; split into given and family")
    if not given:
        raise RowProblemError("no other names")

    registered, registration_note = _registration(_text(row, "registered"), unit, today)
    if registration_note:
        notes.append(registration_note)

    dob_raw = _text(row, "dob")
    try:
        born, approximate = _parse_date(dob_raw, anchor_year=registered.year)
    except RowProblemError as exc:
        raise RowProblemError(f"date of birth: {exc}") from None
    if approximate:
        notes.append("date of birth is only approximate")
    if born < date(1900, 1, 1):
        notes.append("date of birth is before 1900; please verify")

    sex_raw = _text(row, "sex").upper()
    sex = SEX.get(sex_raw, "unknown")
    if sex_raw and sex == "unknown":
        notes.append(f"unrecognised sex {sex_raw!r}; recorded as unknown")

    marital_raw = _text(row, "marital").upper()
    marital = MARITAL.get(marital_raw) if marital_raw else None
    if marital_raw and marital is None:
        notes.append(f"unrecognised marital status {marital_raw!r}; left blank")

    nationality_raw = _text(row, "nationality").upper()
    country = NATIONALITY.get(nationality_raw) if nationality_raw else None
    if nationality_raw and country is None:
        notes.append(f"unrecognised nationality {nationality_raw!r}; left blank")

    phone, phone_note = _phone(_text(row, "phone"))
    if phone_note:
        notes.append(phone_note)

    for key, label in (("employer", "employer"), ("referred_by", "referral")):
        if _text(row, key):
            notes.append(f"spreadsheet {label} column has no field in the app; dropped")

    address = None
    if _text(row, "address") or _text(row, "town") or country:
        address = PatientAddressSchema(
            line1=_text(row, "address") or None,
            city=_titled(_text(row, "town")),
            country=country,
        )

    payload = PatientCreate(
        name=PatientNameSchema(given=[_titled(name) or name for name in given], family=surname),
        date_of_birth=born,
        dob_approximate=approximate,
        sex=sex,
        marital_status=marital,
        religion=_titled(_text(row, "religion")),
        state_of_origin=_titled(_text(row, "state")),
        occupation=_titled(_text(row, "occupation")),
        phones=[phone] if phone else [],
        address=address,
        next_of_kin=_next_of_kin(row),
        legacy_number=unit,
    )
    return Prepared(
        line=line,
        unit=unit,
        payload=payload,
        registered_at=datetime(registered.year, registered.month, registered.day, tzinfo=UTC),
        notes=tuple(dict.fromkeys(notes)),
    )


# ---------------------------------------------------------------------------
# Reading the spreadsheet
# ---------------------------------------------------------------------------


def read_rows(path: Path) -> list[tuple[int, dict[str, Any]]]:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - both encodings failing means a binary file
        raise SystemExit(f"{path} is not readable as text")

    reader = csv.DictReader(text.splitlines(True))
    headers = reader.fieldnames or []
    missing = [name for name in COLUMNS.values() if name not in headers]
    if missing:
        raise SystemExit("the spreadsheet is missing columns: " + ", ".join(missing))
    return [(line, row) for line, row in enumerate(reader, start=2)]


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def _key(unit: str, display_name: str) -> tuple[str, str]:
    return unit.upper(), display_name.upper()


async def _import(args: argparse.Namespace) -> int:
    settings = get_settings()
    database = settings.mongodb_database
    looks_production = settings.environment == "production" or "prod" in database.lower()
    if args.commit and looks_production and not args.allow_production:
        print(
            f"Refusing to write to {database!r}; pass --allow-production to override.",
            file=sys.stderr,
        )
        return 1

    rows = read_rows(Path(args.csv))
    today = datetime.now(UTC).date()

    prepared: list[Prepared] = []
    skipped: list[Skipped] = []
    for line, row in rows:
        unit = _text(row, "unit").upper()
        try:
            prepared.append(build(row, line=line, today=today))
        except RowProblemError as exc:
            skipped.append(Skipped(line=line, unit=unit or "-", reason=str(exc)))
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            skipped.append(Skipped(line=line, unit=unit or "-", reason=f"{where}: {first['msg']}"))

    registry = TenantConnectionRegistry(
        settings.mongodb_uri,
        database,
        timeout_ms=settings.mongodb_server_selection_timeout_ms,
    )
    try:
        await registry.ping()
        tenant = await TenantStore(registry).get_by_slug(args.tenant)
        if tenant is None or tenant.id is None:
            print(f"No tenant with slug {args.tenant!r} in {database!r}.", file=sys.stderr)
            return 1
        set_context(RequestContext(tenant_id=tenant.id))
        collection = registry.collection(tenant.id, PATIENTS_COLLECTION)

        existing: set[tuple[str, str]] = set()
        cursor = collection.find({}, projection={"legacy_number": 1, "display_name": 1})
        async for document in cursor:
            legacy = document.get("legacy_number") or ""
            existing.add(_key(legacy, document.get("display_name") or ""))

        todo: list[Prepared] = []
        duplicates = 0
        for item in prepared:
            display_name = f"{' '.join(item.payload.name.given)} {item.payload.name.family}".strip()
            if _key(item.unit, display_name) in existing:
                duplicates += 1
                continue
            existing.add(_key(item.unit, display_name))
            todo.append(item)

        _report(
            database=database,
            tenant=tenant.slug,
            rows=rows,
            prepared=prepared,
            skipped=skipped,
            duplicates=duplicates,
            todo=todo,
            commit=args.commit,
        )
        if not args.commit:
            print("\nDry run: nothing was written. Re-run with --commit to import.")
            return 0
        return await _commit(todo, registry, tenant.id, args)
    finally:
        await registry.close()


async def _commit(
    todo: list[Prepared],
    registry: TenantConnectionRegistry,
    tenant_id: str,
    args: argparse.Namespace,
) -> int:
    MANIFEST_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    manifest_path = MANIFEST_DIR / f"patients-{stamp}.json"
    manifest: dict[str, Any] = {
        "database": registry.database.name,
        "tenant_id": tenant_id,
        "tenant_slug": args.tenant,
        "started_at": datetime.now(UTC).isoformat(),
        "patients": [],
    }

    imported = 0
    failed: list[Skipped] = []
    try:
        for prepared in todo:
            try:
                patient = await register_patient(
                    prepared.payload,
                    registry,
                    tenant_id,
                    registration_date=prepared.registered_at,
                )
            except Exception as exc:
                reason = f"insert failed: {exc}"
                failed.append(Skipped(line=prepared.line, unit=prepared.unit, reason=reason))
                continue
            manifest["patients"].append(
                {
                    "id": patient.id,
                    "patient_number": patient.patient_number,
                    "legacy_number": patient.legacy_number,
                }
            )
            imported += 1
            if imported % args.batch == 0:
                _write_manifest(manifest_path, manifest)
                print(f"  imported {imported}/{len(todo)}")
    finally:
        manifest["finished_at"] = datetime.now(UTC).isoformat()
        manifest["imported"] = imported
        _write_manifest(manifest_path, manifest)

    print(f"\nImported {imported} patient(s); {len(failed)} failed.")
    for skipped_row in failed:
        print(f"  line {skipped_row.line}  {skipped_row.unit}  {skipped_row.reason}")
    print(f"Manifest: {manifest_path}")
    print(f"Roll back with: --rollback {manifest_path}")
    return 0 if not failed else 1


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _report(
    *,
    database: str,
    tenant: str,
    rows: list[tuple[int, dict[str, Any]]],
    prepared: list[Prepared],
    skipped: list[Skipped],
    duplicates: int,
    todo: list[Prepared],
    commit: bool,
) -> None:
    print(f"Spreadsheet: {len(rows)} rows")
    print(f"Target:      {database} / {tenant}")
    print(f"Ready:       {len(prepared)}")
    print(f"Unexportable:{len(skipped):>4}")
    print(f"New:         {len(todo)}")
    print(f"Already in:  {duplicates}")

    if skipped:
        print("\nSkipped rows (fix these in the spreadsheet and re-run):")
        for item in skipped:
            print(f"  line {item.line:4d}  {item.unit:<14} {item.reason}")

    notes = Counter(note for item in prepared for note in item.notes)
    if notes:
        print("\nData adjustments:")
        for note, count in notes.most_common():
            print(f"  {count:4d}  {note}")

    if commit:
        print(f"\nAbout to insert {len(todo)} patient(s).")


async def _rollback(manifest_path: Path) -> int:
    manifest = json.loads(await asyncio.to_thread(manifest_path.read_text, "utf-8"))
    ids = [entry["id"] for entry in manifest.get("patients", []) if entry.get("id")]
    if not ids:
        print("The manifest lists no patients to remove.")
        return 0

    settings = get_settings()
    if settings.mongodb_database != manifest["database"]:
        print(
            f"Manifest was written against {manifest['database']!r}, "
            f"but the configured database is {settings.mongodb_database!r}.",
            file=sys.stderr,
        )
        return 1

    registry = TenantConnectionRegistry(
        settings.mongodb_uri,
        settings.mongodb_database,
        timeout_ms=settings.mongodb_server_selection_timeout_ms,
    )
    try:
        await registry.ping()
        set_context(RequestContext(tenant_id=manifest["tenant_id"]))
        collection = registry.collection(manifest["tenant_id"], PATIENTS_COLLECTION)
        result = await collection.delete_many({"_id": {"$in": [ObjectId(i) for i in ids]}})
        print(f"Deleted {result.deleted_count} of {len(ids)} imported patient(s).")
        return 0
    finally:
        await registry.close()


def main() -> int:
    parser = argparse.ArgumentParser(prog="import_patients", description=__doc__)
    parser.add_argument(
        "--csv",
        default=DEFAULT_CSV,
        help=f"spreadsheet to import (default {DEFAULT_CSV})",
    )
    parser.add_argument("--tenant", default=DEFAULT_TENANT, help="tenant slug to import into")
    parser.add_argument(
        "--commit",
        action="store_true",
        help="write the patients (default: dry run)",
    )
    parser.add_argument("--batch", type=int, default=50, help="patients per manifest checkpoint")
    parser.add_argument(
        "--allow-production",
        action="store_true",
        help="permit writing when the database looks like production",
    )
    parser.add_argument(
        "--rollback",
        type=Path,
        default=None,
        help="delete the patients in a manifest",
    )
    args = parser.parse_args()

    if not Path(args.csv).exists():
        parser.error(f"{args.csv} does not exist")
    if args.batch < 1:
        parser.error("--batch must be at least 1")

    if args.rollback is not None:
        if not args.rollback.exists():
            parser.error(f"{args.rollback} does not exist")
        return asyncio.run(_rollback(args.rollback))
    return asyncio.run(_import(args))


if __name__ == "__main__":
    raise SystemExit(main())
