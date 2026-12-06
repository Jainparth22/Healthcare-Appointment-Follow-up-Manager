"""The documentation is part of the product: generated references must be current,
every setting documented, every link alive, and production seeding safe."""
from __future__ import annotations

import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_api_reference_is_current(client, db, users, make_doctor):
    from app.security import create_access_token
    from tools import gen_api_docs

    def make_user(role: str) -> dict:
        u = make_doctor().user if role == "doctor" else users(role=role)
        return {"Authorization": "Bearer " + create_access_token(u)}

    generated = gen_api_docs.render(client, make_user)
    committed = (ROOT / "docs" / "api-reference.md").read_text(encoding="utf-8")
    assert generated == committed, (
        "docs/api-reference.md is stale - run: cd backend && PYTHONPATH=. python -m tools.gen_api_docs"
    )


def test_configuration_reference_is_current_and_complete():
    from tools import gen_config_docs

    generated = gen_config_docs.render()          # raises if a setting has no description
    committed = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    assert generated == committed, (
        "docs/configuration.md is stale - run: cd backend && PYTHONPATH=. python -m tools.gen_config_docs"
    )


def test_every_endpoint_has_a_human_description(client):
    """No bare auto-generated titles like 'Login' in the API reference."""
    from tools.gen_api_docs import PURPOSE

    missing = []
    for path, ops in client.app.openapi()["paths"].items():
        for method, op in ops.items():
            if method in ("get", "post", "put", "patch", "delete") and not op.get("description") \
                    and (method.upper(), path) not in PURPOSE and path != "/metrics":
                missing.append((method.upper(), path))
    assert not missing, f"add a description (docstring or tools/gen_api_docs.PURPOSE) for: {missing}"


_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def _markdown_files():
    return [ROOT / "README.md", ROOT / "ARCHITECTURE.md", ROOT / "DESIGN.md", *sorted((ROOT / "docs").glob("*.md"))]


@pytest.mark.parametrize("path", _markdown_files(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_relative_links_resolve(path):
    text = path.read_text(encoding="utf-8")
    broken = []
    for target in _LINK.findall(text):
        if re.match(r"^(https?:|mailto:|#)", target):
            continue
        file_part, _, anchor = target.partition("#")
        if not file_part:
            continue
        dest = (path.parent / file_part).resolve()
        if not dest.exists():
            broken.append(target)
            continue
        if anchor and dest.suffix == ".md":
            heads = {re.sub(r"[^a-z0-9 \-]", "", h.lower()).strip().replace(" ", "-")
                     for h in re.findall(r"^#{1,6}\s+(.+)$", dest.read_text(encoding="utf-8"), re.M)}
            if anchor not in heads:
                broken.append(target)
    assert not broken, f"broken links in {path.name}: {broken}"


def test_production_seed_creates_only_the_admin(monkeypatch, db):
    """Deploy configs run `python -m app.seed` on every start; demo accounts have public passwords."""
    from app.config import settings
    from app.models import User
    from app import seed

    monkeypatch.setattr(settings, "ENV", "production")
    seed.seed()
    assert [u.role for u in db.query(User).all()] == ["admin"]


def test_dev_seed_still_creates_demo_accounts(monkeypatch, db):
    from app.config import settings
    from app.models import User
    from app import seed

    monkeypatch.setattr(settings, "ENV", "development")
    seed.seed()
    assert {u.role for u in db.query(User).all()} == {"admin", "doctor", "patient", "staff"}


def test_env_example_lists_every_setting():
    """A new setting must appear in backend/.env.example (set or commented out)."""
    from app.config import Settings

    env = (ROOT / "backend" / ".env.example").read_text(encoding="utf-8")
    listed = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", env, re.M))
    missing = sorted(set(Settings.model_fields) - listed)
    assert not missing, f"add to backend/.env.example: {missing}"


def test_design_md_stays_within_the_word_limit():
    """DESIGN.md is a graded deliverable capped at 800 words."""
    words = len((ROOT / "DESIGN.md").read_text(encoding="utf-8").split())
    assert words <= 800, f"DESIGN.md has {words} words; the limit is 800"


def test_readme_size_claims_are_still_true():
    """The README quotes '<N>+-line' sizes for ARCHITECTURE.md and docs/; a claim must never go stale."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    arch = len((ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8").splitlines())
    docs = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in (ROOT / "docs").glob("*.md"))
    m_arch = re.search(r"([\d,]+)\+-line `ARCHITECTURE.md`", readme)
    m_docs = re.search(r"([\d,]+)\+-line `docs/`", readme)
    assert m_arch and m_docs, "README no longer states the document sizes - update this test with it"
    assert arch >= int(m_arch.group(1).replace(",", "")), f"ARCHITECTURE.md has only {arch} lines"
    assert docs >= int(m_docs.group(1).replace(",", "")), f"docs/ has only {docs} lines"
