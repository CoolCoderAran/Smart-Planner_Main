"""The environment is read in one place (backend/config.py), and .env.example explains all of it."""
import inspect
import re
import runpy
from pathlib import Path

import pytest

import config

ROOT = Path(config.__file__).resolve().parent.parent
EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
VARIABLES = set(re.findall(r'\("([A-Z][A-Z0-9_]+)"', Path(config.__file__).read_text(encoding="utf-8")))
DEPLOYMENT = {name for file in ("gunicorn.conf.py", "docker-compose.yml", "start.sh") for name in
              re.findall(r"""environ\.get\(['"]([A-Z_]+)|\$\{([A-Z_]+):[-?]""", (ROOT / file).read_text(encoding="utf-8")) for name in name if name}


def settings():
    """What every function says, or why it can't."""
    out = {}
    for name, function in inspect.getmembers(config, inspect.isfunction):
        if function.__module__ == "config" and not name.startswith("_"):
            try:
                out[name] = function()
            except RuntimeError as error:
                out[name] = str(error)
    return out


@pytest.fixture
def nothing_set(monkeypatch):
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return settings()


def test_nothing_else_reads_the_environment():
    readers = [path.name for path in (ROOT / "backend").rglob("*.py") if re.search(r"\benviron\b|\bgetenv\b", path.read_text(encoding="utf-8"))]
    assert readers == ["config.py"]


def test_every_variable_is_explained_and_none_is_left_over():
    assert {name for name in VARIABLES if not re.search(rf"\b{name}\b", EXAMPLE)} == set()
    ours = {"GOMAXPROCS", "GOMEMLIMIT", "ENV_FILE_READ"}                                     # Go's own, and one that start.sh sets itself
    assert {name for name in DEPLOYMENT - ours if not re.search(rf"^{name}=", EXAMPLE, re.M)} == set()
    assert set(re.findall(r"^([A-Z0-9_]+)=", EXAMPLE, re.M)) - VARIABLES - DEPLOYMENT == set()


def test_the_example_file_names_the_real_defaults(nothing_set, monkeypatch):
    """Copying it and filling in the first two lines gives a site that behaves like one without the rest."""
    for name, value in re.findall(r"^([A-Z0-9_]+)=(.*)$", EXAMPLE, re.M):
        monkeypatch.setenv(name, value)
    assert settings() == nothing_set


def test_a_line_left_blank_means_the_default(nothing_set, monkeypatch):
    for name in VARIABLES:
        monkeypatch.setenv(name, "")
    assert settings() == nothing_set
    assert "SECRET_KEY" in nothing_set["secret_key"] and "DATABASE_URL" in nothing_set["database_url"]


@pytest.mark.parametrize("value, on", [("1", True), (" TRUE ", True), ("yes", True), ("on", True), ("0", False), ("off", False), ("2", False)])
def test_switches(monkeypatch, value, on):
    monkeypatch.setenv("USE_GO_ENGINE", value)
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", value)
    assert config.use_go_engine() is on
    assert config.private_hosts_allowed() is (value == "1")          # this one opens the server's network


def test_the_secret_key_is_taken_literally(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", " with spaces ")
    assert config.secret_key() == " with spaces "


def test_a_public_server_refuses_what_is_only_for_development(monkeypatch):
    """The key of an old .env.example, which everybody can read, and the debugger, which runs what a visitor types."""
    monkeypatch.setenv("SECRET_KEY", "your_secure_random_flask_secret_key_here")
    monkeypatch.setenv("FLASK_DEBUG", "1")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    assert config.secret_key() and config.debug()
    monkeypatch.setenv("FLASK_ENV", "production")
    assert not config.debug()
    with pytest.raises(RuntimeError, match="SECRET_KEY must be configured"):
        config.secret_key()


@pytest.mark.parametrize("env, bind, workers, threads", [({}, "0.0.0.0:8000", 1, 12), ({"PORT": "10000", "WEB_CONCURRENCY": "4", "WEB_THREADS": "8"}, "0.0.0.0:10000", 4, 8),
                                                        ({"PORT": "", "WEB_CONCURRENCY": "", "WEB_THREADS": ""}, "0.0.0.0:8000", 1, 12)])
def test_the_size_of_the_server(monkeypatch, env, bind, workers, threads):
    for name in ("PORT", "WEB_CONCURRENCY", "WEB_THREADS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    server = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    assert (server["bind"], server["workers"], server["threads"], server["accesslog"]) == (bind, workers, threads, None)


@pytest.mark.parametrize("client_id, secret, configured", [("id", "secret", True), (" ", "secret", False), ("id", "", False)])
def test_a_sign_in_service_needs_both_halves(monkeypatch, client_id, secret, configured):
    for prefix, client in ("GOOGLE", config.google_client), ("MS", config.microsoft_client):
        monkeypatch.setenv(f"{prefix}_CLIENT_ID", client_id)
        monkeypatch.setenv(f"{prefix}_CLIENT_SECRET", secret)
        assert client().configured is configured
