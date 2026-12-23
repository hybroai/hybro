from __future__ import annotations

import ast
import tomllib
from pathlib import Path

from chat.orchestrator.contracts.models import OrchestratorRunState

ROOT = Path(__file__).parents[1]
MODEL_LOOP = ROOT / "chat" / "orchestrator" / "loop"


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                package_parts = list(path.relative_to(ROOT).with_suffix("").parts[:-1])
                keep = max(0, len(package_parts) - node.level + 1)
                resolved = ".".join([*package_parts[:keep], module]).strip(".")
                modules.add(resolved)
            elif module:
                modules.add(module)
    return modules


def test_every_scanned_directory_holds_python_files():
    """``glob`` gives nothing for a directory that does not exist."""
    for directory in (
        MODEL_LOOP,
        ROOT / "llm_gateway",
        ROOT / "a2a_adapter",
        ROOT / "api_gateway",
        ROOT / "jobs",
        ROOT / "chat",
        ROOT / "conversation",
    ):
        assert list(directory.glob("*.py")), directory


def test_model_loop_does_not_import_runtime_adapters():
    forbidden_roots = {
        "fastapi",
        "motor",
        "pymongo",
        "redis",
        "sse_starlette",
        "google",
        "openai",
    }
    violations = []
    for path in MODEL_LOOP.glob("*.py"):
        for module in imported_modules(path):
            if any(
                module == root or module.startswith(f"{root}.")
                for root in forbidden_roots
            ):
                violations.append(f"{path.relative_to(ROOT)} imports {module}")
    assert violations == []


def test_llm_gateway_does_not_import_chat_or_room_models():
    violations = []
    for path in (ROOT / "llm_gateway").rglob("*.py"):
        for module in imported_modules(path):
            if module == "chat" or module.startswith("chat."):
                violations.append(f"{path.relative_to(ROOT)} imports {module}")
            if module == "conversation" or module.startswith("conversation."):
                violations.append(f"{path.relative_to(ROOT)} imports {module}")
    assert violations == []


def test_a2a_adapter_does_not_import_orchestrator_policy():
    violations = []
    for path in (ROOT / "a2a_adapter").rglob("*.py"):
        for module in imported_modules(path):
            if module == "chat.orchestrator" or module.startswith("chat.orchestrator."):
                violations.append(f"{path.relative_to(ROOT)} imports {module}")
    assert violations == []


def test_loop_context_has_no_product_dependencies():
    # The loop is part of the bundled orchestrator and imports its package.
    forbidden = {
        "a2a",
        "a2a_adapter",
        "conversation",
        "motor",
        "pymongo",
        "redis",
        "sse_starlette",
        "openai",
    }
    path = MODEL_LOOP / "context.py"
    assert not {
        module
        for module in imported_modules(path)
        if any(module == root or module.startswith(f"{root}.") for root in forbidden)
    }, path


def test_gateway_provider_inventory_is_closed_and_gemini_dependency_is_removed():
    providers = (ROOT / "llm_gateway" / "providers" / "__init__.py").read_text()
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    dependencies = pyproject["project"]["dependencies"]
    assert "OpenAIProvider" in providers
    assert "DeepSeekProvider" in providers
    assert "GeminiProvider" not in providers
    assert not (ROOT / "llm_gateway" / "providers" / "gemini_provider.py").exists()
    assert not any(dependency.startswith("google-genai") for dependency in dependencies)


def test_profile_contracts_do_not_import_legacy_executors():
    source = (MODEL_LOOP / "profiles.py").read_text()
    assert "QueueExecutor" not in source
    assert "SupervisorExecutor" not in source
    assert "queue_executor" not in source
    assert "supervisor_executor" not in source


def test_run_model_excludes_forbidden_semantic_state():
    forbidden = {
        "goal_families",
        "goal_family",
        "goal_revision",
        "required_obligations",
        "remaining_required_obligations",
        "completion_evidence",
        "completion_waivers",
        "semantic_blockers",
        "planner_validation_failures",
        "semantic_retry_fingerprints",
        "disposition_lineage",
        "required_fields",
        "goal_fingerprint",
        "result_fingerprint",
    }
    models = [
        OrchestratorRunState,
        *[
            field.annotation
            for field in OrchestratorRunState.model_fields.values()
            if isinstance(field.annotation, type)
            and hasattr(field.annotation, "model_fields")
        ],
    ]
    fields = {
        field_name
        for model in models
        for field_name in getattr(model, "model_fields", {})
    }
    source = "\n".join(path.read_text() for path in MODEL_LOOP.glob("*.py"))

    assert fields.isdisjoint(forbidden)
    for name in forbidden:
        assert f"{name}:" not in source
