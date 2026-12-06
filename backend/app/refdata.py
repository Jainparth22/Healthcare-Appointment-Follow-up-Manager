"""Reference-data command line: load / extend the drug and ICD databases.

    python -m app.refdata summary
    python -m app.refdata seed                       # curated starter set (idempotent)
    python -m app.refdata import-drugs drugs.csv     # add / update drugs
    python -m app.refdata import-icd icd10.csv       # add / update ICD codes

Drug CSV columns (header row required; extra columns ignored):
    generic_name, classes (a|b), brands (a|b), atc_code, max_daily_mg,
    forms ("tablet:500 mg|650 mg;syrup:125 mg/5 ml"), notes
ICD CSV columns:
    code, title[, chapter]      ("E119" and "E11.9" are both accepted)

Where to get complete data (check each licence before use):
    * India: CDSCO approved-drug lists and the National List of Essential Medicines
    * Global: WHO ATC/DDD index, RxNorm (NLM), openFDA drug labels
    * ICD-10: WHO ICD-10 (licensed), ICD-10-CM (US, public domain), or ICD-11 API
"""
from __future__ import annotations

import argparse
import json
import sys

from .database import SessionLocal
from .services import drugdb


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.refdata", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("summary")
    sub.add_parser("seed")
    for name in ("import-drugs", "import-icd"):
        p = sub.add_parser(name)
        p.add_argument("file")
    args = ap.parse_args(argv)

    with SessionLocal() as db:
        if args.cmd == "seed":
            out = drugdb.seed_reference_data(db)
        elif args.cmd == "summary":
            from sqlalchemy import func, select

            from .models import Drug, DrugInteraction, IcdCode

            out = {
                "drugs": db.scalar(select(func.count(Drug.id))),
                "interaction_rules": db.scalar(select(func.count(DrugInteraction.id))),
                "icd_codes": db.scalar(select(func.count(IcdCode.code))),
            }
        else:
            with open(args.file, encoding="utf-8-sig") as fh:
                text = fh.read()
            out = (drugdb.import_drugs_csv if args.cmd == "import-drugs" else drugdb.import_icd_csv)(db, text)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
