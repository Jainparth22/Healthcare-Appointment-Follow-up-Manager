"""Drug knowledge base: lookup, classes, interaction rules, seeding and import.

Source of truth is the database (``drugs`` / ``drug_brands`` / ``drug_interactions``),
which is seeded with a curated starter set and meant to be extended by importing
CSV exports. When the tables are empty (fresh install, tests) the same starter
set is used straight from ``app.data.drugs`` so the safety checks never silently
turn off.
"""
from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..data import drugs as seed
from ..data import icd10
from ..models import Drug, DrugBrand, DrugInteraction, IcdCode

_NOISE = {
    "mg", "mcg", "g", "ml", "iu", "tab", "tabs", "tablet", "tablets", "cap", "caps", "capsule", "capsules",
    "syrup", "syp", "inj", "injection", "drops", "cream", "gel", "ointment", "sr", "er", "xr", "ds", "forte",
    "od", "bd", "tds", "plus", "and", "with", "the", "of", "oral", "iv", "im",
}
TTL = 60.0


def norm_key(text: str) -> str:
    """'Amoxicillin + Clavulanic acid 625mg' -> 'amoxicillin clavulanic acid'."""
    t = re.sub(r"\d+(?:[.,]\d+)?", " ", (text or "").lower().replace("+", " ").replace("&", " "))
    toks = [w for w in re.findall(r"[a-z][a-z-]*", t) if w not in _NOISE]
    return " ".join(toks)


@dataclass(frozen=True)
class DrugInfo:
    id: int | None
    generic: str
    key: str
    classes: frozenset[str]
    max_daily_mg: int | None
    combo: bool
    forms: tuple = ()
    atc: str | None = None
    brands: tuple[str, ...] = ()


@dataclass
class Index:
    by_key: dict[str, DrugInfo] = field(default_factory=dict)
    by_brand: dict[str, DrugInfo] = field(default_factory=dict)
    rules: list[tuple[str, str, str, str]] = field(default_factory=list)
    all_classes: set[str] = field(default_factory=set)

    def resolve(self, name: str) -> DrugInfo | None:
        key = norm_key(name)
        if not key:
            return None
        if key in self.by_key:
            return self.by_key[key]
        if key in self.by_brand:
            return self.by_brand[key]
        toks = key.split()
        # a combination typed in a different word order ("paracetamol ibuprofen")
        for k, info in self.by_key.items():
            if info.combo and set(k.split()) == set(toks):
                return info
        # leading/trailing words ("dolo 650 tablet" -> dolo; "tab paracetamol")
        for n in range(len(toks), 0, -1):
            for i in range(0, len(toks) - n + 1):
                part = " ".join(toks[i:i + n])
                if part in self.by_brand:
                    return self.by_brand[part]
                if part in self.by_key and not self.by_key[part].combo:
                    return self.by_key[part]
        return None

    def classes_of(self, name: str) -> set[str]:
        """Class labels + generic key + the words of the name (so rules can name a drug or a class)."""
        info = self.resolve(name)
        out: set[str] = set(norm_key(name).split())
        if info:
            out |= set(info.classes) | set(info.key.split()) | {info.key}
        return out

    def classes_of_text(self, text: str) -> set[str]:
        """For free text listing several medicines ("Warfarin 5 mg, Metformin")."""
        out: set[str] = set()
        for part in re.split(r"[,;\n/]| and ", text or ""):
            if part.strip():
                out |= self.classes_of(part)
        return out


_lock = threading.Lock()
_cache: tuple[float, Index] | None = None


def _parse_forms(raw: str | None) -> list[dict]:
    forms = []
    for chunk in (raw or "").split(";"):
        if ":" in chunk:
            form, strengths = chunk.split(":", 1)
            forms.append({"form": form.strip(), "strengths": [s.strip() for s in strengths.split("|") if s.strip()]})
    return forms


def _seed_infos() -> Index:
    idx = Index()
    for generic, classes, brands, forms, atc, max_mg in seed.DRUGS:
        key = norm_key(generic)
        info = DrugInfo(None, generic, key, frozenset(c for c in (classes or "").split(",") if c), max_mg,
                        "+" in generic, tuple(json.dumps(f) for f in _parse_forms(forms)), atc,
                        tuple(b for b in (brands or "").split(",") if b))
        idx.by_key[key] = info
        for b in info.brands:
            if norm_key(b) != key:
                idx.by_brand[norm_key(b)] = info
        idx.all_classes |= set(info.classes)
    idx.rules = list(seed.INTERACTIONS)
    return idx


def _from_db(db: Session) -> Index | None:
    drugs = db.scalars(select(Drug).where(Drug.active.is_(True))).all()
    if not drugs:
        return None
    idx = Index()
    for d in drugs:
        brands = tuple(b.name for b in d.brands)
        info = DrugInfo(d.id, d.generic_name, d.name_key, frozenset(json.loads(d.classes_json or "[]")),
                        d.max_daily_mg, d.is_combination, tuple(json.dumps(f) for f in json.loads(d.forms_json or "[]")),
                        d.atc_code, brands)
        idx.by_key[d.name_key] = info
        idx.all_classes |= set(info.classes)
        for b in d.brands:
            if b.name_key != d.name_key:
                idx.by_brand[b.name_key] = info
    idx.rules = [(r.a_key, r.b_key, r.severity, r.message)
                 for r in db.scalars(select(DrugInteraction).where(DrugInteraction.active.is_(True))).all()]
    return idx


def index(db: Session) -> Index:
    """Cached index (``TTL`` seconds). Falls back to the built-in starter set."""
    global _cache
    now = time.monotonic()
    with _lock:
        if _cache and now - _cache[0] < TTL:
            return _cache[1]
    idx = _from_db(db) or _seed_infos()
    with _lock:
        _cache = (now, idx)
    return idx


def clear_cache() -> None:
    global _cache
    with _lock:
        _cache = None


# --------------------------------------------------------------------------
# Seeding / import
# --------------------------------------------------------------------------
def _upsert_drug(db: Session, *, generic: str, classes: list[str], brands: list[str], forms: list[dict],
                 atc: str | None, max_mg: int | None, source: str, notes: str | None = None,
                 overwrite: bool = False) -> bool:
    """Returns True when a row was created or changed."""
    key = norm_key(generic)
    if not key:
        return False
    row = db.scalar(select(Drug).where(Drug.name_key == key))
    created = row is None
    if row is None:
        row = Drug(generic_name=generic.strip(), name_key=key, source=source)
        db.add(row)
    elif not overwrite:
        return False
    row.classes_json = json.dumps(sorted(set(c.strip().lower() for c in classes if c.strip())))
    row.forms_json = json.dumps(forms)
    row.atc_code = atc or row.atc_code
    row.max_daily_mg = max_mg
    row.is_combination = "+" in generic
    row.notes = notes if notes is not None else row.notes
    row.source = source
    row.active = True
    db.flush()
    existing = {b.name_key for b in row.brands}
    for b in brands:
        bk = norm_key(b)
        if bk and bk != key and bk not in existing:
            db.add(DrugBrand(drug_id=row.id, name=b.strip(), name_key=bk))
            existing.add(bk)
    return True


def seed_reference_data(db: Session) -> dict[str, int]:
    """Insert any starter drug / interaction / ICD row that is missing (never overwrites edits)."""
    n_drugs = n_rules = n_icd = 0
    for generic, classes, brands, forms, atc, max_mg in seed.DRUGS:
        n_drugs += _upsert_drug(
            db, generic=generic, classes=(classes or "").split(","), brands=(brands or "").split(","),
            forms=_parse_forms(forms), atc=atc, max_mg=max_mg, source="curated",
        )
    for a, b, sev, msg in seed.INTERACTIONS:
        ak, bk = norm_key(a) or a, norm_key(b) or b
        if db.scalar(select(DrugInteraction.id).where(DrugInteraction.a_key == ak, DrugInteraction.b_key == bk)) is None:
            db.add(DrugInteraction(a_key=ak, b_key=bk, severity=sev, message=msg, source="curated"))
            n_rules += 1
    have = set(db.scalars(select(IcdCode.code)).all())
    for code, title, chapter in icd10.rows():
        if code not in have:
            db.add(IcdCode(code=code, title=title, chapter=chapter, source="curated"))
            n_icd += 1
    db.commit()
    clear_cache()
    return {"drugs_added": n_drugs, "interaction_rules_added": n_rules, "icd_codes_added": n_icd}


def seed_if_empty(db: Session) -> None:
    if (db.scalar(select(func.count(Drug.id))) or 0) == 0 or (db.scalar(select(func.count(IcdCode.code))) or 0) == 0:
        seed_reference_data(db)


def _rows(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text))
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in reader]


def import_drugs_csv(db: Session, text: str, source: str = "import") -> dict[str, int]:
    """Columns: generic_name, classes (a|b), brands (a|b), atc_code, max_daily_mg,
    forms ("tablet:500 mg|650 mg;syrup:125 mg/5 ml"), notes. Updates matching rows."""
    added = updated = skipped = 0
    for r in _rows(text):
        name = r.get("generic_name") or r.get("name") or ""
        if not name:
            skipped += 1
            continue
        exists = db.scalar(select(Drug.id).where(Drug.name_key == norm_key(name))) is not None
        max_mg = r.get("max_daily_mg", "")
        try:
            max_val = int(float(max_mg)) if max_mg else None
        except ValueError:
            max_val = None
        _upsert_drug(
            db, generic=name, classes=(r.get("classes") or "").split("|"), brands=(r.get("brands") or "").split("|"),
            forms=_parse_forms(r.get("forms")), atc=r.get("atc_code") or None, max_mg=max_val,
            source=source, notes=r.get("notes") or None, overwrite=True,
        )
        updated += exists
        added += not exists
    db.commit()
    clear_cache()
    return {"added": added, "updated": updated, "skipped": skipped}


_ICD_RE = re.compile(r"^[A-Z]\d{2}(\.\d{1,4})?$")


def import_icd_csv(db: Session, text: str, source: str = "import") -> dict[str, int]:
    """Columns: code, title[, chapter]. Accepts WHO / ICD-10-CM style codes ("E11.9" or "E119")."""
    added = updated = skipped = 0
    for r in _rows(text):
        code = (r.get("code") or "").upper().replace(" ", "")
        if re.fullmatch(r"[A-Z]\d{3,5}", code):  # "E119" -> "E11.9"
            code = code[:3] + "." + code[3:]
        title = r.get("title") or r.get("description") or ""
        if not _ICD_RE.match(code) or not title:
            skipped += 1
            continue
        row = db.get(IcdCode, code)
        if row is None:
            db.add(IcdCode(code=code, title=title[:255], chapter=r.get("chapter") or icd10.CHAPTERS.get(code[0]), source=source))
            added += 1
        else:
            row.title, row.active, row.source = title[:255], True, source
            updated += 1
    db.commit()
    return {"added": added, "updated": updated, "skipped": skipped}


def search_drugs(db: Session, q: str, limit: int = 15) -> list[dict]:
    """Autocomplete over generics and brands (prefix matches first)."""
    key = norm_key(q)
    if len(key) < 2:
        return []
    idx = index(db)
    scored: dict[str, tuple[int, str, DrugInfo]] = {}
    for k, info in idx.by_key.items():
        if key in k:
            scored[info.key] = (0 if k.startswith(key) else 1, "", info)
    for bk, info in idx.by_brand.items():
        if key in bk:
            brand = next((b for b in info.brands if norm_key(b) == bk), bk)
            cur = scored.get(info.key)
            rank = 0 if bk.startswith(key) else 1
            if cur is None or rank < cur[0]:
                scored[info.key] = (rank, brand, info)
    out = []
    for rank, brand, info in sorted(scored.values(), key=lambda t: (t[0], t[2].generic))[:limit]:
        out.append({
            "generic_name": info.generic, "matched_brand": brand or None, "classes": sorted(info.classes),
            "forms": [json.loads(f) for f in info.forms], "combination": info.combo,
            "max_daily_mg": info.max_daily_mg, "brands": list(info.brands)[:6],
        })
    return out


def search_icd(db: Session, q: str, limit: int = 20) -> list[dict]:
    q = (q or "").strip()
    if len(q) < 2:
        return []
    like = f"%{q}%"
    rows = db.scalars(
        select(IcdCode)
        .where(IcdCode.active.is_(True), (IcdCode.code.ilike(f"{q}%")) | (IcdCode.title.ilike(like)))
        .order_by(IcdCode.code)
        .limit(limit)
    ).all()
    return [{"code": r.code, "title": r.title, "chapter": r.chapter} for r in rows]
