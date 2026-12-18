"""Cross-module import boundaries.

A domain module imports another domain module only through its package root
or its ``protocols`` module. ``a2a_adapter`` is the A2A SDK boundary and is
open to every module. ``common`` and ``models`` import no domain module, and
``dal`` imports none outside the listed debt. ``api_gateway`` has its own
boundary test; ``container.py`` and ``orchestrator_composition.py`` are the
composition root and are not scanned by the domain rule.

The debt allowlists are exact: an entry that no longer matches a real import
fails the test, so they can only shrink. They are tracked as cleanup debt.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

DOMAIN_MODULES = frozenset(
    {
        "account",
        "agent",
        "approval",
        "chat",
        "conversation",
        "delivery",
        "diagnostics",
        "execution",
        "instance_settings",
        "jobs",
        "llm_gateway",
        "local_agents",
        "policy",
        "room_files",
        "session",
        "source",
    }
)
SHARED_ROOTS = ("common", "models")
DAL_ROOT = "dal"

# (importing file, imported module) pairs that reach past another module's
# package root or protocols.
DOMAIN_IMPORT_DEBT = frozenset(
    {
        ("jobs/orchestrator_workers.py", "execution.adapters.canary_metrics"),
        ("local_agents/card_probe.py", "agent.url_utils"),
    }
)

# Persistence adapters that still import domain types.
DAL_IMPORT_DEBT: frozenset[str] = frozenset()


def _is_module(root: Path, dotted: str) -> bool:
    path = root.joinpath(*dotted.split("."))
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def imported_modules(path: Path, *, root: Path = ROOT) -> set[str]:
    """Every module a file imports, including submodules named by ``from``.

    ``from a import b`` imports the submodule ``a.b`` when ``a/b.py`` or
    ``a/b/__init__.py`` exists; relative imports resolve against the file's
    package.
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    package = list(path.relative_to(root).parent.parts)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            if not module:
                continue
            modules.add(module)
            for alias in node.names:
                submodule = f"{module}.{alias.name}"
                if alias.name != "*" and _is_module(root, submodule):
                    modules.add(submodule)
    return modules


def _source_files(root: Path, top: str) -> list[Path]:
    return sorted(
        path for path in (root / top).rglob("*.py") if "__pycache__" not in path.parts
    )


def domain_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    violations: set[tuple[str, str]] = set()
    for top in sorted(DOMAIN_MODULES):
        for path in _source_files(root, top):
            for module in imported_modules(path, root=root):
                target = module.split(".", 1)[0]
                if target not in DOMAIN_MODULES or target == top:
                    continue
                if module in {target, f"{target}.protocols"}:
                    continue
                violations.add((path.relative_to(root).as_posix(), module))
    return violations


def domain_imports_from(root: Path, tops: tuple[str, ...]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for top in tops:
        for path in _source_files(root, top):
            for module in imported_modules(path, root=root):
                if module.split(".", 1)[0] in DOMAIN_MODULES:
                    found.add((path.relative_to(root).as_posix(), module))
    return found


def test_domain_modules_import_only_package_roots_and_protocols():
    assert domain_violations() == DOMAIN_IMPORT_DEBT


def test_common_and_models_import_no_domain_module():
    assert domain_imports_from(ROOT, SHARED_ROOTS) == set()


def test_dal_imports_no_domain_module_outside_the_debt():
    files = {path for path, _module in domain_imports_from(ROOT, (DAL_ROOT,))}
    assert files == DAL_IMPORT_DEBT


# -- the model loop's old homes -------------------------------------------------

# Module paths the model loop had in ``execution``. It is now
# ``chat/orchestrator/loop/``, and no re-export may bring one back. Each names a
# module that held code: a leftover ``__pycache__`` makes a bare package
# importable.
MODEL_LOOP_SHIMS = (
    "execution.adapters.profiles",
    "execution.model_loop.loop",
    "execution.orchestrator.compaction",
    "execution.orchestrator.context",
    "execution.orchestrator.model_runtime",
    "execution.orchestrator.streaming",
)


@pytest.mark.parametrize("module", MODEL_LOOP_SHIMS)
def test_the_model_loop_is_gone_from_the_core(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


# -- scanner self-tests ---------------------------------------------------------


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for relative, source in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    return tmp_path


def test_scanner_resolves_both_import_forms_to_submodules(tmp_path):
    root = _tree(
        tmp_path,
        {
            "execution/__init__.py": "",
            "execution/engine.py": (
                "import llm_gateway.errors\n"
                "from llm_gateway import gateway, LLMGatewayImpl\n"
                "from agent import protocols\n"
                "from agent import AgentFacade\n"
            ),
            "llm_gateway/__init__.py": "",
            "llm_gateway/errors.py": "",
            "llm_gateway/gateway.py": "",
            "agent/__init__.py": "",
            "agent/protocols.py": "",
        },
    )

    assert imported_modules(root / "execution/engine.py", root=root) == {
        "llm_gateway.errors",
        "llm_gateway",
        "llm_gateway.gateway",
        "agent",
        "agent.protocols",
    }
    assert domain_violations(root) == {
        ("execution/engine.py", "llm_gateway.errors"),
        ("execution/engine.py", "llm_gateway.gateway"),
    }


def test_scanner_resolves_relative_imports_inside_the_package(tmp_path):
    root = _tree(
        tmp_path,
        {
            "chat/__init__.py": "",
            "chat/service.py": "from .facade import ChatFacade\nfrom . import facade\n",
            "chat/facade.py": "",
        },
    )

    assert imported_modules(root / "chat/service.py", root=root) == {
        "chat",
        "chat.facade",
    }
    assert domain_violations(root) == set()


def test_scanner_ignores_build_copies_and_unscanned_roots(tmp_path):
    root = _tree(
        tmp_path,
        {
            "build/lib/chat/service.py": "from execution.engine import run\n",
            "container.py": "from execution.engine import run\n",
            "execution/__init__.py": "",
            "execution/engine.py": "",
        },
    )

    assert domain_violations(root) == set()


# -- No agent call starts past the owner's check rules -------------------------


def _attribute_uses(root: Path, names: set[str]) -> set[tuple[str, str, str]]:
    """Every ``receiver.name`` in production code: the file, the receiver's
    last part and the name. A use that is not a call counts too, so a method
    handed on as a value is found."""
    uses: set[tuple[str, str, str]] = set()
    tops = [
        p.name
        for p in root.iterdir()
        if p.is_dir() and p.name not in _NOT_PRODUCTION and p.name[0] != "."
    ]
    paths = [path for top in tops for path in _source_files(root, top)]
    for path in [*root.glob("*.py"), *paths]:
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, ast.Attribute) and node.attr in names:
                receiver = ast.unparse(node.value).rsplit(".", 1)[-1]
                uses.add((path.relative_to(root).as_posix(), receiver, node.attr))
    return uses


_NOT_PRODUCTION = {"tests", "scripts", "docs", "build"}


def test_only_the_owner_wait_starts_a_run():
    """``OwnerWait`` asks the rules; another caller would skip them."""
    assert _attribute_uses(ROOT, {"schedule_orchestration", "start_orchestration"}) == {
        ("session/owner_wait.py", "_engine", "schedule_orchestration")
    }


def test_only_a_session_send_admits_a_message_to_the_engine():
    uses = _attribute_uses(ROOT, {"execute"})

    assert {use for use in uses if "engine" in use[1]} == {
        ("session/facade.py", "_engine", "execute")
    }
    # The kernel's own calls of its tool runtime; a new receiver is looked at.
    assert {use for use in uses if "engine" not in use[1]} == {
        ("execution/orchestrator/a2a_runtime/runtime.py", "self", "execute"),
        ("execution/orchestrator/kernel.py", "tool_runtime", "execute"),
    }


def test_the_attribute_scan_finds_calls_and_handed_on_methods(tmp_path):
    root = _tree(
        tmp_path,
        {
            "session/a.py": "self._engine.execute(x)\n",
            "jobs/b.py": "run(facade.execute)\n",
            "container.py": "engine.execute(x)\n",
        },
    )

    assert _attribute_uses(root, {"execute"}) == {
        ("session/a.py", "_engine", "execute"),
        ("jobs/b.py", "facade", "execute"),
        ("container.py", "engine", "execute"),
    }
