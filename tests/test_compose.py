"""docker-compose.prod.yml keeps what production needs. (The stack itself was checked by
running it: docs/operations.md.)"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class _Loader(yaml.SafeLoader):
    pass


# Compose's merge tags: read them as plain values.
_Loader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))
_Loader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))


def load(name):
    return yaml.load((ROOT / name).read_text(), Loader=_Loader)


def test_production_requires_a_password_and_production_mode():
    services = load("docker-compose.prod.yml")["services"]
    api = services["api"]["environment"]
    assert api["MEMORY_LAYER_ENVIRONMENT"] == "production"
    assert ":?" in services["postgres"]["environment"]["POSTGRES_PASSWORD"]
    assert "${POSTGRES_PASSWORD:?" in api["MEMORY_LAYER_DATABASE_URL"]


def test_production_publishes_only_the_api_on_loopback_and_restarts():
    services = load("docker-compose.prod.yml")["services"]
    assert services["postgres"]["ports"] == [] and services["neo4j"]["ports"] == []
    assert all(port.startswith("127.0.0.1:") for port in services["api"]["ports"])
    assert {s["restart"] for s in services.values()} == {"unless-stopped"}


def test_development_still_works_without_a_password():
    api = load("docker-compose.yml")["services"]["api"]["environment"]
    assert "${POSTGRES_PASSWORD:-memory-layer}" in api["MEMORY_LAYER_DATABASE_URL"]
