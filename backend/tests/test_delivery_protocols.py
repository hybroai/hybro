import ast
import asyncio
import importlib
import inspect
import tomllib
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest

FORBIDDEN_DELIVERY_ROOTS = {
    "a2a_adapter",
    "agent",
    "api",
    "config",
    "container",
    "dal",
    "database",
    "execution",
    "hub_runtime_bridge",
    "infrastructure",
    "jobs",
    "llm_gateway",
    "main",
    "models",
    "modules",
    "platform_module",
    "chat",
    "conversation",
    "services",
}

PRODUCTION_REVERSE_IMPORT_ROOTS = [
    Path("main.py"),
    Path("a2a_adapter"),
    Path("agent"),
    Path("common"),
    Path("config"),
    Path("dal"),
    Path("database"),
    Path("execution"),
    Path("hub_runtime_bridge"),
    Path("infrastructure"),
    Path("jobs"),
    Path("llm_gateway"),
    Path("models"),
    Path("modules"),
    Path("platform_module"),
    Path("chat"),
    Path("conversation"),
    Path("services"),
    Path("api_gateway"),
]


def _python_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.exists():
        return []
    return sorted(p for p in path.rglob("*.py") if "__pycache__" not in p.parts)


def _static_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _attribute_chain(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _attribute_chain(node.value)
        if base:
            return f"{base}.{node.attr}"
    return None


def test_delivery_package_skeleton_and_config_exports():
    delivery = importlib.import_module("delivery")

    from delivery.config import DeliveryConfig
    from delivery.types import TaskRunner

    if getattr(delivery, "__all__", []) != []:
        assert delivery.__all__ == [
            "DeliveryFacade",
            "EventPublisherImpl",
            "SSETransportImpl",
        ]

    config = DeliveryConfig()
    assert config.heartbeat_interval_seconds == 30.0
    assert config.sse_connection_queue_maxsize == 100
    assert config.shutdown_drain_seconds == 5.0
    assert config.terminal_reservation_ttl_seconds == 30
    assert config.terminal_processing_statuses == frozenset(
        {
            "completed",
            "failed",
            "canceled",
            "rejected",
            "expired",
            "rate_limited",
            "error",
        }
    )

    assert callable(TaskRunner)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("heartbeat_interval_seconds", 0),
        ("sse_connection_queue_maxsize", 0),
        ("shutdown_drain_seconds", 0),
        ("terminal_dedup_ttl_seconds", 0),
        ("terminal_reservation_ttl_seconds", 0),
        ("terminal_dedup_cache_maxsize", 0),
    ],
)
def test_delivery_config_rejects_invalid_values(field, value):
    from delivery.config import DeliveryConfig

    with pytest.raises(ValueError):
        DeliveryConfig(**{field: value})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"terminal_processing_statuses": "failed,completed"},
        {"terminal_processing_statuses": frozenset()},
        {"terminal_processing_statuses": frozenset({" "})},
        {"terminal_processing_statuses": frozenset({"failed", 1})},
    ],
)
def test_delivery_config_rejects_invalid_combinations(kwargs):
    from delivery.config import DeliveryConfig

    with pytest.raises(ValueError):
        DeliveryConfig(**kwargs)


def test_delivery_config_normalizes_terminal_statuses():
    from delivery.config import DeliveryConfig

    config = DeliveryConfig(terminal_processing_statuses={" Completed ", "FAILED"})

    assert config.terminal_processing_statuses == frozenset({"completed", "failed"})


def test_common_settings_expose_delivery_config_fields():
    from common.config.loader import Settings
    from delivery.config import DeliveryConfig

    settings = Settings()
    values = {
        field: getattr(settings, field) for field in DeliveryConfig.__dataclass_fields__
    }

    assert DeliveryConfig(**values) == DeliveryConfig()

    custom = Settings(
        terminal_processing_statuses="Done, FAILED",
    )
    assert custom.terminal_processing_statuses == frozenset({"done", "failed"})


def test_delivery_packages_are_registered():
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    packages = set(pyproject["tool"]["setuptools"]["packages"])

    assert {"delivery", "delivery.sse"}.issubset(packages)


def test_sse_transport_connect_is_sync_async_iterator_factory():
    from delivery.types import SSETransport

    assert inspect.iscoroutinefunction(SSETransport.connect) is False


def test_delivery_facade_exports_and_protocol_conformance():
    import delivery
    from common.protocols import EventPublisher
    from delivery import DeliveryFacade, EventPublisherImpl, SSETransportImpl
    from delivery.types import SSETransport

    assert delivery.__all__ == [
        "DeliveryFacade",
        "EventPublisherImpl",
        "SSETransportImpl",
    ]
    assert isinstance(EventPublisherImpl, type)
    assert isinstance(SSETransportImpl, type)
    assert DeliveryFacade is delivery.DeliveryFacade
    assert isinstance(EventPublisherImpl.__new__(EventPublisherImpl), EventPublisher)
    assert isinstance(SSETransportImpl.__new__(SSETransportImpl), SSETransport)


def test_tracing_helpers_preserve_explicit_trace_context():
    from common.observability import (
        bind_log_context,
        get_current_trace_id,
        traced_create_task,
    )

    async def read_trace_id():
        await asyncio.sleep(0)
        return get_current_trace_id()

    async def run():
        assert get_current_trace_id() is None
        with bind_log_context(trace_id="trace-123"):
            task = traced_create_task(read_trace_id(), name="delivery-test-task")
            assert task.get_name() == "delivery-test-task"
            assert await task == "trace-123"
        assert get_current_trace_id() is None

    asyncio.run(run())


def test_delivery_import_boundary():
    delivery_root = Path("delivery")
    assert delivery_root.exists()

    for path in _python_files(delivery_root):
        tree = ast.parse(path.read_text(), filename=str(path))
        imported_common_config_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in FORBIDDEN_DELIVERY_ROOTS, path
                    if alias.name in {"common.config", "common.config.loader"}:
                        imported_common_config_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in FORBIDDEN_DELIVERY_ROOTS, path
                if node.module in {"common.config", "common.config.loader"}:
                    imported = {alias.name for alias in node.names}
                    assert "settings" not in imported, path
            elif isinstance(node, ast.Call):
                call_name = _attribute_chain(node.func)
                if call_name in {"importlib.import_module", "__import__"} and node.args:
                    target = _static_string(node.args[0])
                    if target:
                        root = target.split(".")[0]
                        assert root not in FORBIDDEN_DELIVERY_ROOTS, path
                        assert target not in {
                            "common.config",
                            "common.config.loader",
                        }, path
            elif isinstance(node, ast.Attribute) and node.attr == "settings":
                chain = _attribute_chain(node.value)
                assert chain not in imported_common_config_aliases, path
                assert chain not in {"common.config", "common.config.loader"}, path


def test_business_modules_do_not_import_delivery_concretes():
    for root in PRODUCTION_REVERSE_IMPORT_ROOTS:
        for path in _python_files(root):
            if path == Path("container.py"):
                continue
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported = {alias.name.split(".")[0] for alias in node.names}
                    assert "delivery" not in imported, path
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert node.module.split(".")[0] != "delivery", path
                elif isinstance(node, ast.Call):
                    call_name = _attribute_chain(node.func)
                    if (
                        call_name in {"importlib.import_module", "__import__"}
                        and node.args
                    ):
                        target = _static_string(node.args[0])
                        assert not (target and target.split(".")[0] == "delivery"), path


def test_delivery_background_tasks_use_traced_task_runner():
    for path in _python_files(Path("delivery")):
        tree = ast.parse(path.read_text(), filename=str(path))
        asyncio_aliases = {"asyncio"}
        create_task_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "asyncio":
                        asyncio_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "asyncio":
                for alias in node.names:
                    if alias.name == "create_task":
                        create_task_names.add(alias.asname or alias.name)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                assert node.func.id not in create_task_names, path
            if isinstance(node.func, ast.Attribute) and node.func.attr == "create_task":
                owner = _attribute_chain(node.func.value)
                assert owner not in asyncio_aliases, path
                assert owner != "loop", path


class _FakeTransport:
    def __init__(self):
        self.closed = False
        self.draining = False
        self.open_connections = 0

    async def close_all_connections(self):
        self.closed = True

    def set_draining(self, draining: bool):
        self.draining = draining

    def active_connection_count(self) -> int:
        return self.open_connections


def _make_facade():
    from delivery.config import DeliveryConfig
    from delivery.facade import DeliveryFacade

    transport = _FakeTransport()
    facade = DeliveryFacade(
        event_publisher=object(),
        sse_transport=transport,
        config=DeliveryConfig(),
        instance_id="worker-1",
    )
    return facade, transport


@pytest.mark.asyncio
async def test_delivery_facade_stop_closes_the_open_streams():
    facade, transport = _make_facade()

    await facade.stop()

    assert transport.closed is True


def test_container_delivery_factories_and_config_mapping():
    from common.protocols import EventPublisher
    from container import (
        DeliveryDeps,
        create_delivery_config,
        create_delivery_deps,
        create_delivery_facade,
    )
    from delivery.config import DeliveryConfig
    from delivery.facade import DeliveryFacade
    from delivery.types import SSETransport

    values = {
        field: getattr(DeliveryConfig(), field)
        for field in DeliveryConfig.__dataclass_fields__
    }
    values.update(
        {
            "heartbeat_interval_seconds": 2.5,
            "sse_connection_queue_maxsize": 23,
            "shutdown_drain_seconds": 1.25,
            "terminal_dedup_ttl_seconds": 43,
            "terminal_reservation_ttl_seconds": 4,
            "terminal_dedup_cache_maxsize": 46,
            "terminal_processing_statuses": "Done, FAILED",
        }
    )
    config = create_delivery_config(SimpleNamespace(**values))

    assert config.heartbeat_interval_seconds == 2.5
    assert config.sse_connection_queue_maxsize == 23
    assert config.terminal_reservation_ttl_seconds == 4
    assert config.terminal_processing_statuses == frozenset({"done", "failed"})

    facade = create_delivery_facade(
        config=DeliveryConfig(),
        instance_id="worker-1",
        id_factory=lambda: "conn-1",
    )
    deps = create_delivery_deps(facade)

    assert isinstance(facade, DeliveryFacade)
    assert isinstance(deps, DeliveryDeps)
    assert [field.name for field in fields(DeliveryDeps)] == [
        "event_publisher",
        "sse_transport",
    ]
    assert deps.event_publisher is facade.event_publisher
    assert deps.sse_transport is facade.sse_transport
    assert isinstance(deps.event_publisher, EventPublisher)
    assert isinstance(deps.sse_transport, SSETransport)


def test_main_does_not_import_or_instantiate_concrete_dal():
    forbidden_names = {"MongoDALImpl"}
    tree = ast.parse(Path("main.py").read_text(), filename="main.py")
    invalid_collection_calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] != "dal"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] != "dal"
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden_names
            assert not node.id.endswith("DALImpl")
        elif isinstance(node, ast.Attribute):
            assert node.attr != "cancelled_messages_collection"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "collection"
        ):
            if not (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "mongo_dal"
            ):
                invalid_collection_calls.append(f"line {node.lineno}")

    assert not invalid_collection_calls


def test_main_does_not_construct_legacy_sse_broker():
    tree = ast.parse(Path("main.py").read_text(), filename="main.py")
    forbidden_names = {"create_event_broker"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".", 1)[0] != "infrastructure"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] != "infrastructure"
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden_names


@pytest.mark.asyncio
async def test_drain_without_open_streams_returns_at_once():
    facade, transport = _make_facade()
    loop = asyncio.get_running_loop()
    started = loop.time()

    await facade.drain(timeout=5.0)

    assert transport.draining is True
    assert loop.time() - started < 0.5


@pytest.mark.asyncio
async def test_drain_waits_until_the_last_stream_closes():
    facade, transport = _make_facade()
    transport.open_connections = 1

    async def close_later():
        await asyncio.sleep(0.2)
        transport.open_connections = 0

    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.gather(facade.drain(timeout=5.0), close_later())

    assert 0.2 <= loop.time() - started < 1.0


@pytest.mark.asyncio
async def test_drain_gives_up_at_its_timeout():
    facade, transport = _make_facade()
    transport.open_connections = 2
    loop = asyncio.get_running_loop()
    started = loop.time()

    await facade.drain(timeout=0.3)

    assert 0.3 <= loop.time() - started < 1.0
    assert transport.open_connections == 2


@pytest.mark.asyncio
async def test_the_shutdown_drain_step_bounds_the_facade_drain():
    import container

    class Facade:
        def __init__(self):
            self.drained = []

        async def drain(self, timeout):
            self.drained.append(timeout)

    facade = Facade()
    await container.drain_delivery_streams(facade, 5.0)
    assert facade.drained == [5.0]
    # Without delivery there is nothing to drain and no wait.
    await asyncio.wait_for(container.drain_delivery_streams(None, 5.0), 0.5)
