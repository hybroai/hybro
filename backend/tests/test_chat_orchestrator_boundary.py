"""The bundled orchestrator's line, in both directions.

``chat/orchestrator/`` is a client of the Client API. It imports only the
shared roots, ``chat``, ``conversation``, ``dal``, ``llm_gateway``,
``models`` and ``room_files``. Nothing outside the package, the tests and the
composition root imports it. Only its facade
imports ``answers``, and nothing in the package imports the facade.

Room chat as a whole (``ROOM_CHAT``) knows agents and their groups only
through the Client API: it imports no core module and names no ``agent``
collection. ``test_container_store_ports.py`` holds what it is handed.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.test_module_boundaries import (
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
ROOM_CHAT = ("chat", "conversation", "delivery", "room_files")
ROOM_CHAT_ALLOWED = frozenset({*ROOM_CHAT, "common", "dal", "llm_gateway", "models"})
AGENT_COLLECTIONS = frozenset({"agents", "agent_groups"})
# The one file outside the package that may import it: it wires the modules.
COMPOSITION_FILES = frozenset({"container.py"})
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
        violations.add((relative, module))
    return violations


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


def room_chat_import_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    """Room chat's imports of a first-party module it may not know."""
    first_party = _first_party_tops(root)
    return {
        (path.relative_to(root).as_posix(), module)
        for top in ROOM_CHAT
        for path in _source_files(root, top)
        for module in imported_modules(path, root=root)
        if module.split(".", 1)[0] in first_party - ROOM_CHAT_ALLOWED
    }


def _collection_names(tree: ast.AST) -> set[str]:
    """The texts given to a ``collection(...)`` call or a ``*COLLECTION*``
    constant."""
    named: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if called == "collection":
                named += [*node.args, *(keyword.value for keyword in node.keywords)]
        elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any("COLLECTION" in getattr(target, "id", "") for target in targets):
                named.append(node.value)
    return {
        part.value
        for value in named
        for part in ast.walk(value)
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    }


def agent_collection_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    return {
        (path.relative_to(root).as_posix(), name)
        for top in ROOM_CHAT
        for path in _source_files(root, top)
        for name in _collection_names(ast.parse(path.read_text()))
        if name in AGENT_COLLECTIONS
    }


# -- the rules on the real tree ---------------------------------------------------


def test_package_imports_only_its_allowlist():
    assert outward_violations() == set()


def test_nothing_outside_the_package_imports_it():
    assert inward_violations() == set()


def test_answers_are_reached_only_from_the_facade():
    assert answers_violations() == set()


def test_room_chat_imports_no_core_module():
    assert room_chat_import_violations() == set()


def test_room_chat_reads_no_agent_collection():
    assert agent_collection_violations() == set()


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
        ("orchestrator_composition.py", "chat.orchestrator.turns"),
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


def test_room_chat_rules_refuse_the_agent_module_and_its_collections(tmp_path):
    root = _tree(
        tmp_path,
        {
            **_PACKAGE_INIT,
            "agent/__init__.py": "",
            "common/__init__.py": "",
            "conversation/__init__.py": "",
            "conversation/scope.py": (
                "from agent import AgentFacade\n"
                "from common import dto\n"
                "GROUPS_COLLECTION: str = 'agent_groups'\n"
            ),
            "delivery/__init__.py": "",
            "room_files/__init__.py": (
                "def read(mongo):\n"
                "    mongo.collection('room_files')\n"
                "    return mongo.collection('agents'), {'agents': 1}\n"
            ),
        },
    )

    assert room_chat_import_violations(root) == {("conversation/scope.py", "agent")}
    assert agent_collection_violations(root) == {
        ("conversation/scope.py", "agent_groups"),
        ("room_files/__init__.py", "agents"),
    }
