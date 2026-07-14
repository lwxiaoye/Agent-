from pathlib import Path

import yaml


ROOT = Path(__file__).parents[1]


def test_compose_has_exactly_two_hardened_services():
    raw = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(raw)

    assert set(compose["services"]) == {"app", "chroma"}
    assert "sk-" not in raw
    assert compose["services"]["app"]["depends_on"]["chroma"]["condition"] == "service_healthy"
    assert compose["services"]["app"]["restart"] == "unless-stopped"
    assert compose["services"]["chroma"]["restart"] == "unless-stopped"
    assert "healthcheck" in compose["services"]["app"]
    assert "healthcheck" in compose["services"]["chroma"]
    assert compose["services"]["app"]["ports"] == ["127.0.0.1:5000:5000"]
    assert compose["services"]["app"]["environment"]["CHROMA_MODE"] == "http"
    assert "ports" not in compose["services"]["chroma"]


def test_compose_uses_named_persistent_volumes():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    assert {"app_data", "chroma_data"} <= set(compose["volumes"])
    assert "app_data:/app/data" in compose["services"]["app"]["volumes"]
    assert "chroma_data:/data" in compose["services"]["chroma"]["volumes"]


def test_app_image_runs_as_non_root_and_has_entrypoint():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "USER appuser" in dockerfile
    assert "docker/entrypoint.sh" in dockerfile
    assert "DEEPSEEK_API_KEY" not in dockerfile
