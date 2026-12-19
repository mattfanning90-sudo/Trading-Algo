"""Deploy files: one image for web + worker, Railway IaC project file."""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text()


def test_dockerignore_excludes_state_and_bulk():
    lines = {ln.strip() for ln in _read(".dockerignore").splitlines()}
    for want in ("state/", ".git/", ".claude/", "outputs/", "obsidian/", "public/",
                 "**/__pycache__/", "**/.cache/", ".venv/", ".superpowers/",
                 ".env", ".env.*", ".hypothesis/", ".mypy_cache/", ".pytest_cache/",
                 ".ruff_cache/", "/*.csv", "docs/superpowers/"):
        assert want in lines, want


def test_dockerfile_shape():
    d = _read("Dockerfile")
    assert "FROM python:3.11-slim" in d
    assert "--no-install-recommends tzdata git openssh-client tini" in d
    assert "WORKDIR /app" in d
    assert "COPY requirements.txt deploy/constraints.txt ./" in d
    assert "pip install --no-cache-dir -r requirements.txt -c constraints.txt" in d
    assert "COPY . ." in d
    assert "ENV PYTHONUNBUFFERED=1" in d
    assert 'ENTRYPOINT ["tini", "--"]' in d
    assert "\nCMD" not in d


def test_start_web_script():
    s = _read("deploy/start-web.sh")
    assert ('exec python -m trading_algo.dashboard --site --account full --public '
            '--host 0.0.0.0 --port "${PORT:?PORT not set}"') in s


def test_railway_project_file():
    t = _read(".railway/railway.ts")
    assert 'from "railway/iac"' in t
    assert "defineRailway" in t
    assert 'postgres("postgres")' in t
    assert 'service("web"' in t and 'service("worker"' in t
    # Railway's start command replaces the image ENTRYPOINT, so tini is named
    # in both start commands to stay PID 1 (verified on Railway 2026-12-06).
    assert 'start: "tini -- sh deploy/start-web.sh"' in t
    assert 'start: "tini -- python -m trading_algo.worker"' in t
    assert 'healthcheck: "/healthz"' in t
    assert "db.env.DATABASE_URL" in t
    assert 'WORKER_MODE: "trial"' not in t       # dashboard-owned, see the Task 18 note


def test_railway_file_has_no_secret_literals():
    t = _read(".railway/railway.ts")
    low = t.lower()
    assert "password=" not in low and "postgres://" not in low and "postgresql://" not in low
    for name in ("WEB_DB_PASSWORD", "TIINGO_API_SECRET", "SESSION_SECRET", "SITE_PASSWORD"):
        assert f"{name}: preserve()" in t, name
    worker = t[t.index('service("worker"'):]
    for name in ("WORKER_MODE", "GITHUB_TOKEN", "GITHUB_DEPLOY_KEY_SECRET", "ALERT_WEBHOOK_URL"):
        assert f"{name}: preserve()" in worker, name


def test_no_legacy_railway_config_files():
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.split("\n")
    names = {Path(p).name for p in out if p}
    assert "railway.json" not in names and "railway.toml" not in names


def _pins() -> dict[str, str]:
    lines = [ln.split("#")[0].strip() for ln in _read("deploy/constraints.txt").splitlines()]
    return dict(ln.split("==") for ln in lines if ln)   # a line that is not name==x fails here


def test_every_library_the_app_names_is_pinned_to_an_exact_version():
    """A deploy used to install whatever was newest that day, so a change to a
    document could change how the live books behave."""
    import re
    pins = {name.lower() for name in _pins()}
    named = [re.split(r"[\[<>=]", ln)[0].strip().lower()
             for ln in _read("requirements.txt").splitlines()
             if ln.strip() and not ln.startswith("#")]
    assert named and set(named) <= pins, set(named) - pins


def test_the_tests_and_the_public_site_use_the_live_versions():
    for wf in ("ci.yml", "publish-site.yml"):
        assert "PIP_CONSTRAINT: deploy/constraints.txt" in _read(f".github/workflows/{wf}"), wf
