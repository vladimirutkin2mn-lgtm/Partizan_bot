import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _yaml(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("filename", "default"), [("docker-compose.yml", "false"), ("docker-compose.prod.yml", "true")]
)
def test_search_is_optional_and_reachable_only_from_discovery_clients(filename: str, default: str) -> None:
    compose = _yaml(filename)
    services = compose["services"]
    assert services["searxng"]["extends"] == {"file": "docker-compose.searxng.yml", "service": "searxng"}
    assert services["searxng"].get("profiles", []) == (["search"] if default == "false" else [])
    assert "discovery" in compose["networks"]
    for name, service in services.items():
        assert "searxng" not in service.get("depends_on", {})
        if name in {"api", "autonomous-growth-worker"}:
            assert set(service["networks"]) == {"default", "discovery"}
            assert service["environment"]["TELEGRAM_SEARXNG_ENABLED"] == (
                "${TELEGRAM_SEARXNG_ENABLED:-" + default + "}"
            )
            assert service["environment"]["RUNTIME_STORAGE"] == "database"
        else:
            assert "discovery" not in service.get("networks", {})


def test_search_container_has_no_public_port_or_application_credentials() -> None:
    service = _yaml("docker-compose.searxng.yml")["services"]["searxng"]
    assert re.fullmatch(r"ghcr\.io/searxng/searxng:[\w.-]+@sha256:[a-f0-9]{64}", service["image"])
    assert not {"ports", "env_file", "secrets", "network_mode", "depends_on"}.intersection(service)
    assert set(service["networks"]) == {"discovery"}
    assert service["volumes"] == ["./infra/searxng:/etc/searxng:ro"]
    assert service["read_only"]
    assert service["logging"]["driver"] == "none"
    assert all(key.startswith("GRANIAN_") or key == "FORCE_OWNERSHIP" for key in service["environment"])
    assert service["environment"]["GRANIAN_LOG_ACCESS_ENABLED"] == "false"
    probe = service["healthcheck"]["test"][-1]
    assert "http://127.0.0.1:8080/config" in probe
    assert "/search" not in probe
    compile(probe, "healthcheck", "exec")
    startup = (ROOT / "infra/searxng/start.sh").read_text(encoding="utf-8")
    assert "secrets.token_hex(32)" in startup
    assert "export SEARXNG_SECRET" in startup


def test_google_requires_explicit_selection_and_only_two_engines_are_enabled_by_default() -> None:
    config = _yaml("infra/searxng/settings.yml")
    expected = {"duckduckgo", "bing"}
    assert set(config["use_default_settings"]["engines"]["keep_only"]) == expected | {"google"}
    assert {"name": "google", "disabled": True} in config["engines"]
    probe = _yaml("docker-compose.searxng.yml")["services"]["searxng"]["healthcheck"]["test"][-1]
    assert '"google": False' in probe and 'X-Partizan-Bing-Trace' in probe
    assert 'X-Partizan-Google-Trace' in probe
    assert {e["name"] for e in config["engines"] if not e["disabled"]} == expected
    assert config["search"]["formats"] == ["json"]
    assert config["search"]["max_page"] == 1
    assert not config["search"]["autocomplete"]
    assert not config["search"]["favicon_resolver"]
    assert not config["plugins"]
    assert not config["server"]["public_instance"]
    assert "secret_key" not in config["server"]
    assert config["outgoing"]["retries"] == 0
    assert config["outgoing"]["verify"]
    assert 0 < config["outgoing"]["request_timeout"] <= config["outgoing"]["max_request_timeout"] < 8


def test_production_starts_and_checks_search_separately_before_api() -> None:
    deploy = (ROOT / "tools/deploy_prod_remote.sh").read_text(encoding="utf-8")
    start_search = next(line for line in deploy.splitlines() if line.endswith(' searxng"; then'))
    assert start_search.startswith("if ! ssh_remote ")
    assert "--no-deps" in start_search and "--wait " in start_search
    assert deploy.index(start_search) < deploy.index("up -d --remove-orphans ${START_SERVICES}")
