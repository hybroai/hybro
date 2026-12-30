"""The container binds the owner's check rules."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import container
from policy.models import RuleCreate
from policy.protocols import RuleRegistry
from tests.test_module_boundaries import imported_modules


async def test_create_policy_rules_binds_the_rules_collection():
    collection = MagicMock()
    collection.find = AsyncMock(return_value=[])
    collection.insert_one = AsyncMock(return_value="id")
    names: list[str] = []
    mongo = SimpleNamespace(collection=lambda name: names.append(name) or collection)

    rules = container.create_policy_rules(mongo=mongo)

    assert isinstance(rules, RuleRegistry)
    assert names == ["rules"]
    created = await rules.create(RuleCreate(answer="deny"))
    assert collection.insert_one.await_args.args[0]["rule_id"] == created.rule_id


def test_only_the_container_and_the_rule_routes_import_policy():
    # Only the container wires the rules; the routes edit them.
    backend = Path(container.__file__).parent
    importers = set()
    for path in backend.rglob("*.py"):
        relative = path.relative_to(backend)
        if relative.parts[0] in {"policy", "tests", ".venv"}:
            continue
        for module in imported_modules(path, root=backend):
            if module.split(".", 1)[0] == "policy":
                importers.add((relative.as_posix(), module))
    assert importers == {
        ("container.py", "policy"),
        ("api_gateway/routes/rule_routes.py", "policy.protocols"),
    }


def test_policy_imports_only_common_and_libraries():
    import sys

    backend = Path(container.__file__).parent
    allowed = {"policy", "common", "pydantic", "pymongo", "__future__"}
    found = set()
    for path in (backend / "policy").rglob("*.py"):
        for module in imported_modules(path, root=backend):
            root = module.split(".", 1)[0]
            if root not in allowed and root not in sys.stdlib_module_names:
                found.add((path.relative_to(backend).as_posix(), module))
    assert found == set()
