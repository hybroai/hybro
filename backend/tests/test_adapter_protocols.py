import ast
import sys
import tomllib
from pathlib import Path
from typing import get_type_hints
from unittest.mock import MagicMock

from common.protocols import AgentCardResolver, LLMGateway
from llm_gateway.gateway import LLMProviderAdapter


def test_adapter_implementations_satisfy_runtime_protocols():
    from a2a_adapter import AgentCardResolverImpl
    from llm_gateway import LLMGatewayImpl, ModelRegistryImpl

    fake_client = MagicMock()
    registry = ModelRegistryImpl()

    assert isinstance(AgentCardResolverImpl(client=fake_client), AgentCardResolver)
    assert isinstance(
        LLMGatewayImpl(model_registry=registry, providers={"openai": MagicMock()}),
        LLMGateway,
    )


def test_adapter_top_level_exports_are_explicit():
    import a2a_adapter
    import llm_gateway
    from a2a_adapter import AgentCardResolverImpl
    from llm_gateway import (
        LLMGatewayImpl,
        ModelRegistryImpl,
        provider_unavailable_message,
    )
    from llm_gateway.errors import (
        provider_unavailable_message as gateway_provider_unavailable_message,
    )

    assert AgentCardResolverImpl is a2a_adapter.AgentCardResolverImpl
    assert LLMGatewayImpl is llm_gateway.LLMGatewayImpl
    assert ModelRegistryImpl is llm_gateway.ModelRegistryImpl
    assert provider_unavailable_message is gateway_provider_unavailable_message
    assert set(a2a_adapter.__all__) == {"AgentCardResolverImpl"}
    assert set(llm_gateway.__all__) == {
        "LLMGatewayImpl",
        "ModelRegistryImpl",
        "provider_unavailable_message",
    }


def test_llm_gateway_provider_mapping_is_typed_to_provider_protocol():
    from llm_gateway.gateway import LLMGatewayImpl

    hints = get_type_hints(LLMGatewayImpl.__init__)

    assert hints["providers"] == dict[str, LLMProviderAdapter] | None


def test_llm_gateway_impl_satisfies_public_gateway_protocol():
    from llm_gateway.gateway import LLMGatewayImpl

    assert isinstance(
        LLMGatewayImpl(model_registry=MagicMock(), providers={"openai": MagicMock()}),
        LLMGateway,
    )


def test_adapter_subpackages_are_packaged():
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    packages = set(pyproject["tool"]["setuptools"]["packages"])

    assert {
        "a2a_adapter",
        "llm_gateway",
        "llm_gateway.providers",
        "llm_gateway.services",
    }.issubset(packages)


def test_a2a_adapter_import_boundary():
    allowed_roots = set(sys.stdlib_module_names) | {
        "__future__",
        "a2a",
        "aiohttp",
        "common",
        "dal",
        # A2A 1.0 is protobuf-based, so the adapter boundary legitimately reads
        # and writes protobuf messages via google.protobuf (json_format, struct_pb2).
        "google",
        "httpx",
        "httpx_sse",
    }
    forbidden_roots = {
        "config",
        "container",
        "database",
        "infrastructure",
        "main",
        "models",
        "modules",
        "services",
    }

    _assert_import_boundary(
        Path("a2a_adapter"),
        allowed_roots,
        forbidden_roots,
    )


def test_llm_gateway_import_boundary():
    # The gateway owns Provider transport, OAuth token exchange and image
    # validation, so it may use these declared transport/image libraries.
    allowed_roots = set(sys.stdlib_module_names) | {
        "PIL",
        "__future__",
        "aioboto3",
        "common",
        "dal",
        "google",
        "httpx",
        "httpx_sse",
        "imagesize",
        "jsonschema",
        "llm_gateway",
        "openai",
        "pydantic",
    }
    forbidden_roots = {
        "config",
        "container",
        "database",
        "infrastructure",
        "main",
        "models",
        "modules",
        "services",
    }

    _assert_import_boundary(Path("llm_gateway"), allowed_roots, forbidden_roots)


def test_llm_gateway_provider_sdks_are_limited_to_provider_adapters():
    provider_sdk_roots = {"aioboto3", "google", "openai"}
    provider_dir = Path("llm_gateway/providers")
    violations: list[str] = []

    for path in Path("llm_gateway").rglob("*.py"):
        if path.is_relative_to(provider_dir):
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            imported_roots: set[str] = set()
            if isinstance(node, ast.Import):
                imported_roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level:
                continue
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots = {node.module.split(".")[0]}

            leaked = imported_roots & provider_sdk_roots
            if leaked:
                violations.append(f"{path}: {sorted(leaked)}")

    assert not violations, (
        "Provider SDK imports must stay under llm_gateway/providers:\n"
        + "\n".join(violations)
    )


def _assert_import_boundary(
    package_path: Path,
    allowed_roots: set[str],
    forbidden_roots: set[str],
) -> None:
    assert package_path.exists(), f"{package_path} does not exist"

    paths = (
        [package_path] if package_path.is_file() else sorted(package_path.rglob("*.py"))
    )
    for path in paths:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            imported_roots: set[str] = set()
            if isinstance(node, ast.Import):
                imported_roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level:
                continue
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots = {node.module.split(".")[0]}

            assert imported_roots.isdisjoint(forbidden_roots), (
                f"{path} imports forbidden root {imported_roots & forbidden_roots}"
            )
            unexpected = imported_roots - allowed_roots
            assert not unexpected, f"{path} imports unexpected root {unexpected}"
