"""The bundled orchestrator's line, in both directions.

``chat/orchestrator/`` is a client of the Client API. It imports only the
shared roots, ``chat``, ``conversation``, ``dal``, ``llm_gateway``,
``models`` and ``room_files``, plus the exact in-place imports listed in
``DOMAIN_IMPORT_DEBT`` until PR 8 moves the model loop. Nothing outside the
package, the tests and the composition root imports it. Only its facade
imports ``answers``, and nothing in the package imports the facade.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_module_boundaries import (
    DOMAIN_IMPORT_DEBT,
    ROOT,
    _source_files,
    _tree,
    imported_modules,
)

PACKAGE = "chat.orchestrator"
PACKAGE_DIR = "chat/orchestrator"
ALLOWED = frozenset(
    {"chat", "common", "conversation", "dal", "llm_gateway", "models", "room_files"}
)
# Files outside the package that may import it: the composition root, from
# PR 3 (it imports ``chat.orchestrator.facade``).
COMPOSITION_FILES = frozenset({"container.py", "orchestrator_composition.py"})
SKIPPED_PARTS = frozenset({".venv", "build", "__pycache__"})
ANSWERS = f"{PACKAGE}.answers"
FACADE = f"{PACKAGE}.facade"
FACADE_FILE = f"{PACKAGE_DIR}/facade.py"


def _first_party_tops(root: Path) -> frozenset[str]:
    tops = set()
    for path in root.iterdir():
        if path.name in SKIPPED_PARTS or path.name.startswith("."):
            continue
        if path.is_dir() and (path / "__init__.py").is_file():
            tops.add(path.name)
        elif path.suffix == ".py":
            tops.add(path.stem)
    return frozenset(tops)


def _in_package(module: str) -> bool:
    return module == PACKAGE or module.startswith(f"{PACKAGE}.")


def _package_imports(root: Path) -> set[tuple[str, str]]:
    found = set()
    for path in _source_files(root, PACKAGE_DIR):
        relative = path.relative_to(root).as_posix()
        for module in imported_modules(path, root=root):
            found.add((relative, module))
    return found


def outward_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    """Package imports of a first-party module outside the allowlist."""
    first_party = _first_party_tops(root)
    violations = set()
    for relative, module in _package_imports(root):
        top = module.split(".", 1)[0]
        if top not in first_party or top in ALLOWED:
            continue
        if (relative, module) in DOMAIN_IMPORT_DEBT:
            continue
        violations.add((relative, module))
    return violations


def unused_package_debt(root: Path = ROOT) -> set[tuple[str, str]]:
    """Debt entries of the package that match none of its imports."""
    package_debt = {
        entry for entry in DOMAIN_IMPORT_DEBT if entry[0].startswith(f"{PACKAGE_DIR}/")
    }
    return package_debt - _package_imports(root)


def inward_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    """Files outside the package, the tests and the root that import it."""
    violations = set()
    for path in sorted(root.rglob("*.py")):
        relative_path = path.relative_to(root)
        parts = relative_path.parts
        if SKIPPED_PARTS.intersection(parts) or parts[0] == "tests":
            continue
        relative = relative_path.as_posix()
        if relative.startswith(f"{PACKAGE_DIR}/") or relative in COMPOSITION_FILES:
            continue
        for module in imported_modules(path, root=root):
            if _in_package(module):
                violations.add((relative, module))
    return violations


def answers_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    """Package files other than the facade that import ``answers``, and any
    package file that imports the facade."""
    violations = set()
    for relative, module in _package_imports(root):
        reaches_answers = module == ANSWERS and relative != FACADE_FILE
        if reaches_answers or module == FACADE:
            violations.add((relative, module))
    return violations


# -- the rules on the real tree ---------------------------------------------------


def test_package_imports_only_its_allowlist_and_its_debt():
    assert outward_violations() == set()


def test_package_debt_entries_are_all_used():
    assert unused_package_debt() == set()


def test_nothing_outside_the_package_imports_it():
    assert inward_violations() == set()


def test_answers_are_reached_only_from_the_facade():
    assert answers_violations() == set()


# -- scanner self-tests -----------------------------------------------------------

_PACKAGE_INIT = {
    "chat/__init__.py": "",
    "chat/protocols.py": "",
    "chat/orchestrator/__init__.py": "",
}


def test_outward_rule_refuses_core_modules_and_names_the_pair(tmp_path):
    root = _tree(
        tmp_path,
        {
            **_PACKAGE_INIT,
            "chat/orchestrator/steps.py": (
                "import execution\n"
                "from execution.orchestrator import kernel\n"
                "from client.protocols import ClientRegistry\n"
                "import container\n"
                "import httpx\n"
                "import asyncio\n"
                "from common.dto import RoomInfo\n"
                "from conversation import ConversationFacade\n"
                "from chat.protocols import ChatOrchestratorPort\n"
            ),
            "execution/__init__.py": "",
            "execution/orchestrator/__init__.py": "",
            "execution/orchestrator/kernel.py": "",
            "client/__init__.py": "",
            "client/protocols.py": "",
            "container.py": "",
            "common/__init__.py": "",
            "common/dto.py": "",
            "conversation/__init__.py": "",
        },
    )

    assert outward_violations(root) == {
        ("chat/orchestrator/steps.py", "execution"),
        ("chat/orchestrator/steps.py", "execution.orchestrator"),
        ("chat/orchestrator/steps.py", "execution.orchestrator.kernel"),
        ("chat/orchestrator/steps.py", "client.protocols"),
        ("chat/orchestrator/steps.py", "container"),
    }


def test_outward_rule_accepts_the_package_debt_entries(tmp_path):
    files = {**_PACKAGE_INIT, "execution/__init__.py": ""}
    sources = []
    for relative, module in sorted(DOMAIN_IMPORT_DEBT):
        if not relative.startswith(f"{PACKAGE_DIR}/"):
            continue
        sources.append((relative, module))
        package_path = module.split(".")
        for index in range(1, len(package_path)):
            files[f"{'/'.join(package_path[:index])}/__init__.py"] = ""
        files[f"{'/'.join(package_path)}.py"] = ""
    for relative, module in sources:
        files[relative] = files.get(relative, "") + f"import {module}\n"
    root = _tree(tmp_path, files)

    assert sources, "PR 2 lists the frame writer's in-place imports"
    assert outward_violations(root) == set()
    assert unused_package_debt(root) == set()


def test_unused_debt_names_an_entry_the_package_no_longer_imports(tmp_path):
    root = _tree(tmp_path, {**_PACKAGE_INIT, "chat/orchestrator/frames.py": ""})

    package_debt = {
        entry for entry in DOMAIN_IMPORT_DEBT if entry[0].startswith(f"{PACKAGE_DIR}/")
    }
    assert unused_package_debt(root) == package_debt


def test_inward_rule_refuses_core_files_and_the_rest_of_chat(tmp_path):
    root = _tree(
        tmp_path,
        {
            **_PACKAGE_INIT,
            "chat/protocols.py": "from chat.orchestrator import client\n",
            "chat/orchestrator/client.py": "",
            "chat/orchestrator/turns.py": "",
            "chat/orchestrator/task.py": "from chat.orchestrator.turns import X\n",
            "execution/__init__.py": "",
            "execution/engine.py": "from chat.orchestrator.turns import ChatTurn\n",
            "container.py": "from chat.orchestrator import client\n",
            "orchestrator_composition.py": "import chat.orchestrator.turns\n",
            "tests/__init__.py": "",
            "tests/test_x.py": "from chat.orchestrator.turns import ChatTurn\n",
            ".venv/lib/x.py": "import chat.orchestrator\n",
            "build/lib/chat/x.py": "import chat.orchestrator\n",
        },
    )

    assert inward_violations(root) == {
        ("chat/protocols.py", "chat.orchestrator"),
        ("chat/protocols.py", "chat.orchestrator.client"),
        ("execution/engine.py", "chat.orchestrator.turns"),
    }


def test_answers_rule_allows_only_the_facade_and_refuses_importing_it(tmp_path):
    root = _tree(
        tmp_path,
        {
            **_PACKAGE_INIT,
            "chat/orchestrator/answers.py": "",
            "chat/orchestrator/facade.py": "from chat.orchestrator import answers\n",
            "chat/orchestrator/steps.py": (
                "from chat.orchestrator.answers import answer\n"
                "from chat.orchestrator import facade\n"
            ),
            "chat/orchestrator/loop/__init__.py": "",
            "chat/orchestrator/loop/host.py": "from ..answers import answer\n",
        },
    )

    assert answers_violations(root) == {
        ("chat/orchestrator/steps.py", ANSWERS),
        ("chat/orchestrator/steps.py", FACADE),
        ("chat/orchestrator/loop/host.py", ANSWERS),
    }
