import tomllib
from pathlib import Path
from unittest.mock import MagicMock

from common.protocols import (
    MongoChangeStream,
    MongoCollection,
    MongoDAL,
)


def test_dal_implementations_satisfy_runtime_protocols():
    from dal import (
        MongoCollectionAdapter,
        MongoDALImpl,
    )

    assert isinstance(MongoDALImpl(database=MagicMock()), MongoDAL)
    assert isinstance(MongoCollectionAdapter(MagicMock()), MongoCollection)


def test_mongo_collection_protocol_covers_repository_operations():
    required = {
        "find_one",
        "find",
        "find_one_and_update",
        "insert_one",
        "insert_many",
        "update_one",
        "update_many",
        "delete_one",
        "delete_many",
        "count",
        "aggregate",
        "create_index",
        "create_indexes",
        "index_information",
        "drop_index",
        "bulk_write",
        "distinct",
        "watch",
    }
    assert required.issubset(set(MongoCollection.__dict__))


def test_mongo_change_stream_protocol_is_exported():
    import common.protocols as protocols
    from common.protocols import dal_protocols

    assert protocols.MongoChangeStream is MongoChangeStream
    assert dal_protocols.MongoChangeStream is MongoChangeStream
    assert "MongoChangeStream" in protocols.__all__
    assert "MongoChangeStream" in dal_protocols.__all__


def test_dal_top_level_exports_are_explicit():
    import dal

    assert set(dal.__all__) == {
        "MongoCollectionAdapter",
        "MongoDALImpl",
    }


def test_dal_subpackages_are_packaged():
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    packages = set(pyproject["tool"]["setuptools"]["packages"])

    assert {
        "dal",
        "dal.mongo",
    }.issubset(packages)
