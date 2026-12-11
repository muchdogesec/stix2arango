import json
import os
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest
from stix2arango.services.arangodb_service import (
    ArangoDBService,
    VersionlessArangoDBService,
)
from stix2arango.stix2arango.stix2arango import Stix2Arango


def test_is_large_file():
    s2a = Stix2Arango(
        file="some-file",
        database="s2a_tests",
        collection="test_run",
        is_large_file=True,
    )
    with (
        patch("stix2arango.stix2arango.stix2arango.BundleLoader") as mock_bundle_loader,
        patch.object(Stix2Arango, "run_with_bundle") as mock_run_with_bundle,
    ):
        mocked_bundle = mock_bundle_loader.return_value
        mocked_bundle.chunks = [1, 2, 3]
        mocked_bundle.bundle_id = "my-bundle"
        s2a.run()
        mock_run_with_bundle.assert_has_calls(
            [
                call(dict(type="bundle", objects=x, id="my-bundle"))
                for x in mock_bundle_loader.return_value.chunks
            ]
        )


def test_file_normal():
    data = {"type": "bundle", "id": "some-id", "objects": []}
    f = Path("some-file")
    f.write_text(json.dumps(data))
    s2a = Stix2Arango(
        file=f.name, database="s2a_tests", collection="test_run", is_large_file=False
    )
    with (
        patch("stix2arango.stix2arango.stix2arango.BundleLoader") as mock_bundle_loader,
        patch.object(Stix2Arango, "run_with_bundle") as mock_run_with_bundle,
    ):
        s2a.run()
        mock_bundle_loader.assert_not_called()
        mock_run_with_bundle.assert_called_once_with(data)


def test_add_object_alter_fn():
    s2a = Stix2Arango(
        file="", database="s2a_tests", collection="test_run", is_large_file=False
    )
    with pytest.raises(ValueError):
        s2a.add_object_alter_fn(None)

    with pytest.raises(ValueError):
        s2a.add_object_alter_fn(["some", "array", 1])


def test_init__uses_correct_service():
    s2a = Stix2Arango(
        file="", database="s2a_tests", collection="test_run", is_large_file=False
    )
    assert s2a.arango_service_class == ArangoDBService

    s2a_versionless = Stix2Arango(
        file="",
        database="s2a_tests",
        collection="test_run",
        is_large_file=False,
        versioning_mode="versionless",
    )
    assert s2a_versionless.arango_service_class == VersionlessArangoDBService

    s2a_default = Stix2Arango(
        file="",
        database="s2a_tests",
        collection="test_run",
        is_large_file=False,
        versioning_mode="default",
    )
    assert s2a_default.arango_service_class == ArangoDBService


def test_alter_functions():
    s2a = Stix2Arango(
        file="", database="s2a_tests", collection="test_run", is_large_file=False
    )
    fn1 = MagicMock()
    fn2 = MagicMock()
    fn3 = lambda x: 1 / 0
    bundle = {
        "type": "bundle",
        "id": "some-id",
        "objects": [
            {"id": "obj--1", "type": "some-type"},
            {"id": "obj--2", "type": "some-type"},
        ],
    }
    s2a.add_object_alter_fn(fn1)
    s2a.add_object_alter_fn(fn2)
    s2a.add_object_alter_fn(fn3)
    s2a.run(data=bundle)
    fn1.assert_has_calls([call(x) for x in bundle["objects"]], any_order=True)
    fn2.assert_has_calls([call(x) for x in bundle["objects"]], any_order=True)


@pytest.mark.parametrize("streamed", [False, True])
def test_atomic_replacement_rolls_back_prior_graph_on_upload_failure(streamed):
    importer = Stix2Arango(
        file="unused.json" if streamed else "",
        database="s2a_tests",
        collection=f"atomic_replacement_{uuid.uuid4().hex}",
        is_large_file=streamed,
    )
    vertices = importer.arango.db.collection(importer.core_collection_vertex)
    original = {"_key": "old-report", "type": "report", "id": "report--old"}
    vertices.insert(original)

    def remove_existing(service):
        service.db.collection(importer.core_collection_vertex).delete(original["_key"])

    def run_replacement(**callbacks):
        objects = [{"type": "report", "id": "report--new"}]
        if streamed:
            with patch("stix2arango.stix2arango.stix2arango.BundleLoader") as loader:
                loader.return_value.chunks = [objects, []]
                loader.return_value.bundle_id = "test-bundle"
                importer.run(before_upload=remove_existing, **callbacks)
        else:
            importer.run(data={"type": "bundle", "objects": objects}, before_upload=remove_existing, **callbacks)

    def new_report_keys():
        return importer.arango.execute_raw_query(
            "FOR d IN @@vertices FILTER d.id == 'report--new' RETURN d._key",
            bind_vars={"@vertices": importer.core_collection_vertex},
        )

    failure = RuntimeError("upload interrupted")
    outcomes = [([], []), failure] if streamed else [failure]
    with patch.object(importer, "map_relationships", side_effect=outcomes):
        with pytest.raises(RuntimeError, match="upload interrupted"):
            run_replacement()

    assert vertices.has(original["_key"])
    assert not new_report_keys()

    finalized = []

    def fail_after_upload(service):
        finalized.append(service.db.collection(importer.core_collection_vertex).count())
        assert not service.db.collection(importer.core_collection_vertex).has(original["_key"])
        assert len(new_report_keys()) == 1
        raise RuntimeError("index write interrupted")

    with pytest.raises(RuntimeError, match="index write interrupted"):
        run_replacement(after_upload=fail_after_upload)
    assert len(finalized) == 1
    assert vertices.has(original["_key"])
    assert not new_report_keys()

    after_upload = MagicMock()
    run_replacement(after_upload=after_upload)
    after_upload.assert_called_once_with(importer.arango)
    assert not vertices.has(original["_key"])
    assert len(new_report_keys()) == 1


def test_resolve_embedded_relationships_from_existing_graph():
    importer = object.__new__(Stix2Arango)
    importer.core_collection_vertex = "test_vertices"
    importer.core_collection_edge = "test_edges"
    importer.object_key_mapping = {"source": "test_vertices/source-key"}
    importer.arango = MagicMock()
    importer.arango.execute_raw_query.side_effect = [
        [("prior-identity", "test_vertices/identity-key")],
        [("prior-relationship", "test_edges/relation-key")],
    ]
    shared_identity = {"source_ref": "source", "target_ref": "prior-identity"}
    shared_relationship = {"source_ref": "source", "target_ref": "prior-relationship"}
    missing = {"source_ref": "source", "target_ref": "absent"}

    edges, keys = importer.resolve_embedded_relationships(
        [shared_identity, shared_relationship, missing],
    )

    assert edges == [shared_identity, shared_relationship]
    assert keys == {
        "source": "test_vertices/source-key",
        "prior-identity": "test_vertices/identity-key",
        "prior-relationship": "test_edges/relation-key",
    }
    assert importer.object_key_mapping == {"source": "test_vertices/source-key"}
    assert [call.kwargs["bind_vars"] for call in importer.arango.execute_raw_query.call_args_list] == [
        {"@collection": "test_vertices", "references": ["absent", "prior-identity", "prior-relationship"]},
        {"@collection": "test_edges", "references": ["absent", "prior-relationship"]},
    ]
