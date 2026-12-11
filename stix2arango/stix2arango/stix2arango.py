from contextlib import contextmanager, nullcontext
from datetime import datetime
import os
import json

import logging
from pathlib import Path
import pkgutil
import re
import time
import uuid

from .bundle_loader import BundleLoader

from .. import config
from tqdm import tqdm
from ..services.arangodb_service import ArangoDBService, VersionlessArangoDBService
from jsonschema import validate
from arango.collection import StandardCollection
import arango.exceptions


from .. import utils

module_logger = logging.getLogger("data_ingestion_service")
SMO_TYPES = ["marking-definition", "extension-definition", "language-content"]
LARGE_FILE_SIZE = 80 * 1024 * 1024


class Stix2Arango:
    EMBEDDED_RELATIONSHIP_RE = re.compile(r"([a-z\-_]+)[_\-]refs{0,1}")
    filename = "bundle.json"
    ARANGODB_URL = f"http://{config.ARANGODB_HOST}:{config.ARANGODB_PORT}"

    # Class-level hooks - stored as tuples: (hook_fn, fail_on_error)
    _pre_upload_hooks = []
    _post_upload_hooks = []
    arango_service_class : type[ArangoDBService] = ArangoDBService

    def __init__(
        self,
        database,
        collection,
        file,
        create_collection=True,
        create_db=True,
        stix2arango_note="",
        ignore_embedded_relationships=False,
        ignore_embedded_relationships_sro=True,
        ignore_embedded_relationships_smo=True,
        include_embedded_relationships_attributes=None,
        bundle_id=None,
        username=config.ARANGODB_USERNAME,
        password=config.ARANGODB_PASSWORD,
        host_url=ARANGODB_URL,
        is_large_file=False,
        skip_default_indexes=False,
        create_taxii_views=True,
        versioning_mode='default',
        require_resolved_embedded_references=False,
        **kwargs,
    ):
        """
        `modify_fn` should modify in-place, returned value is discarded
        """

        self.alter_functions = []
        self.versioning_mode = versioning_mode
        if self.versioning_mode == 'versionless':
            self.arango_service_class = VersionlessArangoDBService

        self.core_collection_vertex, self.core_collection_edge = (
            utils.get_vertex_and_edge_collection_names(collection)
        )
        EDGE_COLLECTIONS = [self.core_collection_edge]
        VERTEX_COLLECTIONS = [self.core_collection_vertex]

        self.arango = self.arango_service_class(
            database,
            VERTEX_COLLECTIONS,
            EDGE_COLLECTIONS,
            create=create_collection,
            create_db=create_db,
            username=username,
            password=password,
            host_url=host_url,
            **kwargs,
        )

        self.arangodb_extra_data = {}

        self.file = file
        self._is_large_file = is_large_file
        self.note = stix2arango_note or ""
        self.identity_ref = utils.load_file_from_url(config.STIX2ARANGO_IDENTITY).copy()
        self.default_ref_objects = [
            utils.load_file_from_url(link).copy()
            for link in config.MARKING_DEFINITION_REFS + config.IDENTITY_REFS
        ]
        self.bundle_id = bundle_id
        self.require_resolved_embedded_references = require_resolved_embedded_references
        self.ignore_embedded_relationships = ignore_embedded_relationships
        self.ignore_embedded_relationships_smo = ignore_embedded_relationships_smo
        self.ignore_embedded_relationships_sro = ignore_embedded_relationships_sro
        self.include_embedded_relationships_attributes = (
            include_embedded_relationships_attributes
        )
        self.object_key_mapping = {}
        self._atomic_upload = False
        if create_collection:
            self.create_s2a_indexes()
            if not skip_default_indexes:
                self.create_default_indexes()
            if create_taxii_views:
                self.create_taxii_views()

        if self.file:
            self.filename = Path(self.file).name

    @property
    def is_large_file(self):
        return self._is_large_file or os.path.getsize(self.file) > LARGE_FILE_SIZE

    def alter_objects(self, objects: list[dict]):
        for obj in objects:
            obj.update(self.arangodb_extra_data)
            # Apply instance-level alter functions
            for fn in self.alter_functions:
                try:
                    fn(obj)
                except Exception as e:
                    logging.warning(f"alter function {fn} failed on {obj}")
                    logging.warning(
                        f"alter function {fn} failed on {obj}", exc_info=True
                    )

    def _run_pre_upload_hooks(self, collection_name: str, objects: list[dict]):
        self.alter_objects(objects)
        # Apply class-level pre-upload hooks (run on entire list)
        for hook_fn, fail_on_error in self._pre_upload_hooks:
            try:
                hook_fn(self, collection_name, objects)
            except Exception as e:
                logging.warning(f"pre-upload hook {hook_fn} failed")
                logging.warning(f"pre-upload hook {hook_fn} failed", exc_info=True)
                if fail_on_error:
                    raise

    def add_object_alter_fn(self, modify_fn):
        if not callable(modify_fn):
            raise ValueError("Bad modification function passed")
        self.alter_functions.append(modify_fn)

    @classmethod
    def register_pre_upload_hook(cls, hook_fn, fail_on_error=False):
        """Register a class-level pre-upload hook that modifies objects before upload.

        Args:
            hook_fn: A callable that takes (instance, collection_name, objects) and modifies them in-place.
                     - instance: The Stix2Arango instance
                     - collection_name: The name of the collection being uploaded to
                     - objects: List of object dicts to modify
                     The return value is ignored.
            fail_on_error: If True, an exception in this hook will stop the entire process.
                          If False (default), exceptions are logged but processing continues.

        Example:
            def add_custom_field(instance, collection_name, objects):
                for obj in objects:
                    obj['_custom_field'] = 'value'
                    obj['_collection'] = collection_name

            Stix2Arango.register_pre_upload_hook(add_custom_field, fail_on_error=True)
        """
        if not callable(hook_fn):
            raise ValueError("Hook must be callable")
        cls._pre_upload_hooks.append((hook_fn, fail_on_error))

    @classmethod
    def register_post_upload_hook(cls, hook_fn, fail_on_error=False):
        """Register a class-level post-upload hook that runs after objects are uploaded.

        Args:
            hook_fn: A callable that takes (instance, collection_name, objects, **kwargs).
                     Positional arguments:
                     - instance: The Stix2Arango instance
                     - collection_name: The name of the collection uploaded to
                     - objects: List of objects that were uploaded

                     Keyword arguments:
                     - inserted_ids: List of IDs of newly inserted objects
                     - existing_objects: Dict of existing objects
            fail_on_error: If True, an exception in this hook will stop the entire process.
                          If False (default), exceptions are logged but processing continues.

        Example:
            def log_upload(instance, collection_name, objects, **kwargs):
                inserted_ids = kwargs.get('inserted_ids', [])
                print(f"Uploaded {len(inserted_ids)} objects to {collection_name}")

            Stix2Arango.register_post_upload_hook(log_upload, fail_on_error=True)
        """
        if not callable(hook_fn):
            raise ValueError("Hook must be callable")
        cls._post_upload_hooks.append((hook_fn, fail_on_error))

    @classmethod
    def clear_pre_upload_hooks(cls):
        """Clear all registered pre-upload hooks."""
        cls._pre_upload_hooks.clear()

    @classmethod
    def clear_post_upload_hooks(cls):
        """Clear all registered post-upload hooks."""
        cls._post_upload_hooks.clear()

    def _run_post_upload_hooks(
        self, collection_name, objects, inserted_ids, existing_objects
    ):
        """Run all registered post-upload hooks."""
        logging.info(f"Running {len(self._post_upload_hooks)} post-upload hooks")
        for i, (hook_fn, fail_on_error) in enumerate(self._post_upload_hooks, start=1):
            logging.info(f"Running {i} of {len(self._post_upload_hooks)} post-upload hook {hook_fn}")
            try:
                hook_fn(
                    self,
                    collection_name,
                    objects,
                    inserted_ids=inserted_ids,
                    existing_objects=existing_objects,
                )
            except Exception as e:
                logging.warning(f"post-upload hook {hook_fn} failed")
                logging.warning(f"post-upload hook {hook_fn} failed", exc_info=True)
                if fail_on_error:
                    raise

    def create_s2a_indexes(self):
        for name, collection in self.arango.collections.items():
            collection.add_index(
                dict(
                    type="persistent",
                    name="s2a_search",
                    sparse=False,
                    fields=[
                        "id",
                        "modified",
                        "_is_latest",
                    ],
                    inBackground=True,
                    storedValues=["_record_modified", "_key", "_id"],
                )
            )
            
            version_index_name = 's2a_unique_constraint'
            version_index_fields = ['id', '_record_md5_hash']

            collection.add_index(
                dict(
                    type="persistent",
                    name=version_index_name,
                    unique=True,
                    fields=version_index_fields,
                    inBackground=True,
                )
            )
            if name.endswith("_edge_collection"):
                collection.add_index(
                    dict(
                        type="persistent",
                        name="s2a_search_edge",
                        sparse=True,
                        fields=[
                            "_from",
                            "_is_latest",
                        ],
                        inBackground=True,
                        storedValues=["_id"],
                    )
                )

    def create_analyzer(self, *args, **kwargs):
        try:
            return self.arango.db.create_analyzer(*args, **kwargs)
        except arango.exceptions.AnalyzerCreateError as e:
            if e.error_code != 10:
                raise

    def create_taxii_views(self):
        views = set()
        self.create_analyzer(
            name="date_transform",
            analyzer_type="aql",
            features=[],
            properties={
                "queryString": "RETURN DATE_TIMESTAMP(@param)*1000 + TO_NUMBER(LAST(REGEX_MATCHES(@param, '.+\\\\.(\\\\d{6}).*')))%1000",
                "collapsePositions": False,
                "keepNull": True,
                "batchSize": 1000,
                "memoryLimit": 10485760,
                "returnType": "number",
            },
        )
        for name, collection in self.arango.collections.items():
            logging.info(f"creating taxii index for {name}")
            collection.add_index(
                dict(
                    type="inverted",
                    name="taxii_search",
                    sparse=True,
                    fields=[
                        dict(name="_record_created", analyzer="date_transform"),
                        "modified",
                        "id",
                        "_taxii.visible",
                        "_taxii.last",
                        "_taxii.first",
                        "spec_version",
                        "type",
                    ],
                    inBackground=True,
                    storedValues=["_key", "_created"],
                    primarySort={
                        "fields": [{"field": "_record_created", "direction": "asc"}]
                    },
                )
            )
            views.add(
                "ats__"
                + name.removesuffix("_vertex_collection").removesuffix(
                    "_edge_collection"
                )
            )

    def create_default_indexes(self):
        for name, collection in self.arango.collections.items():
            module_logger.info(
                f"creating indexes for collection {collection.db_name}/{name}"
            )
            time = int(datetime.now().timestamp())

            collection.add_index(
                dict(
                    type="persistent",
                    fields=["id"],
                    storedValues=[
                        "modified",
                        "created",
                        "type",
                        "_record_modified",
                        "spec_version",
                        "_record_md5_hash",
                    ],
                    inBackground=True,
                    name=f"by_stix_id_{time}",
                )
            )
            collection.add_index(
                dict(
                    type="persistent",
                    fields=["id", "type"],
                    storedValues=[
                        "modified",
                        "created",
                        "_record_modified",
                        "spec_version",
                        "_record_md5_hash",
                    ],
                    inBackground=True,
                    name=f"by_stix_id_type_{time}",
                )
            )
            collection.add_index(
                dict(
                    type="persistent",
                    fields=["modified", "created"],
                    storedValues=[
                        "type",
                        "_record_modified",
                        "id",
                        "spec_version",
                        "_record_md5_hash",
                    ],
                    inBackground=True,
                    name=f"by_stix_version_{time}",
                )
            )
            collection.add_index(
                dict(
                    type="persistent",
                    fields=["type"],
                    storedValues=[
                        "modified",
                        "created",
                        "_record_modified",
                        "id",
                        "spec_version",
                        "_record_md5_hash",
                    ],
                    inBackground=True,
                    name=f"by_stix_type_{time}",
                )
            )
            collection.add_index(
                dict(
                    type="persistent",
                    fields=["_record_modified", "_record_created"],
                    storedValues=[
                        "modified",
                        "created",
                        "type",
                        "id",
                        "spec_version",
                        "_record_md5_hash",
                    ],
                    inBackground=True,
                    name=f"by_insertion_time_{time}",
                )
            )
            if name.endswith("_edge_collection"):
                collection.add_index(
                    dict(
                        type="persistent",
                        fields=["source_ref", "target_ref", "relationship_type"],
                        storedValues=[
                            "modified",
                            "created",
                            "type",
                            "_record_modified",
                            "spec_version",
                            "_record_md5_hash",
                            "id",
                        ],
                        inBackground=True,
                        name=f"relation_from_{time}",
                    )
                )
                collection.add_index(
                    dict(
                        type="persistent",
                        fields=["target_ref", "source_ref", "relationship_type"],
                        storedValues=[
                            "modified",
                            "created",
                            "type",
                            "_record_modified",
                            "spec_version",
                            "_record_md5_hash",
                            "id",
                        ],
                        inBackground=True,
                        name=f"relation_to_{time}",
                    )
                )
                collection.add_index(
                    dict(
                        type="persistent",
                        fields=["relationship_type", "target_ref", "source_ref"],
                        storedValues=[
                            "modified",
                            "created",
                            "type",
                            "_record_modified",
                            "spec_version",
                            "_record_md5_hash",
                            "id",
                        ],
                        inBackground=True,
                        name=f"relation_type_{time}",
                    )
                )

    def default_objects(self):
        object_list = self.default_ref_objects
        for obj in json.loads(
            pkgutil.get_data("stix2arango", "templates/marking-definition.json")
        ):
            object_list.append(obj)
        return object_list

    def _upload_transaction(self):
        if self._atomic_upload:
            return nullcontext()
        return self.arango.transactional(
            exclusive=[self.core_collection_edge, self.core_collection_vertex]
        )

    def process_bundle_into_graph(
        self, objects_in, notes=None, is_default_objects=False
    ):
        module_logger.info(f"Reading vertex from file {self.file} now")

        objects = []
        insert_data = []  # That would be the overall statement
        for obj in tqdm(objects_in, desc="upload_vertices"):
            if obj.get("type") == "relationship":
                continue
            obj.setdefault("_stix2arango_note", notes or self.note)
            obj["_record_md5_hash"] = utils.generate_md5(obj)
            if not is_default_objects:
                obj["_bundle_id"] = self.bundle_id or ""
                obj["_file_name"] = self.filename or ""
                obj.update(self.arangodb_extra_data)
            objects.append(obj)
            insert_data.append(
                [obj.get("type"), obj.get("id"), True if "modified" in obj else False]
            )

        self._run_pre_upload_hooks(self.core_collection_vertex, objects)

        module_logger.info(
            f"Inserting objects into database. Total objects: {len(objects)}"
        )
        with self._upload_transaction():
            inserted_object_ids, existing_objects = (
                self.arango.insert_several_objects_chunked(
                    objects, self.core_collection_vertex
                )
            )
            deprecated_key_ids = self.arango.update_is_latest_several_chunked(
                inserted_object_ids,
                self.core_collection_vertex,
                self.core_collection_edge,
            )

        self.update_object_key_mapping(
            self.core_collection_vertex, objects, existing_objects
        )

        # Run post-upload hooks
        self._run_post_upload_hooks(
            self.core_collection_vertex, objects, inserted_object_ids, existing_objects
        )

        return inserted_object_ids, existing_objects, deprecated_key_ids

    def update_object_key_mapping(self, collection, objects, existing_objects={}):
        for obj in objects:
            db_key = existing_objects.get(f"{obj['id']};{obj['_record_md5_hash']}")
            if not db_key and obj.get("_key"):
                db_key = f"{collection}/{obj['_key']}"
            if db_key:
                self.object_key_mapping[obj["id"]] = db_key

    def map_relationships(self, filename, objects_in):

        module_logger.info("Mapping Prebuilt Relationship Objects -> ")
        objects = []
        inserted_data = []
        obj: dict
        for obj in tqdm(objects_in, desc="upload_edges"):
            if obj.get("type") == "relationship":

                source_ref = obj.get("source_ref")
                target_ref = obj.get("target_ref")

                obj.setdefault("_from", f"{self.core_collection_vertex}/{source_ref}")
                obj.setdefault("_to", f"{self.core_collection_vertex}/{target_ref}")
                obj["_bundle_id"] = self.bundle_id or ""
                obj["_file_name"] = filename
                obj.setdefault("_is_ref", False)
                obj.setdefault("_stix2arango_note", self.note)
                # obj['_record_md5_hash'] = utils.generate_md5(obj)
                obj.update(self.arangodb_extra_data)
                objects.append(obj)
                inserted_data.append(
                    [
                        obj.get("type"),
                        obj.get("id"),
                        True if "modified" in obj else False,
                    ]
                )

        self._run_pre_upload_hooks(self.core_collection_edge, objects)

        module_logger.info(
            f"Inserting relationship into database. Total objects: {len(objects)}"
        )
        with self._upload_transaction():
            inserted_object_ids, existing_objects = (
                self.arango.insert_relationships_chunked(
                    objects, self.object_key_mapping, self.core_collection_edge
                )
            )
            deprecated_key_ids = self.arango.update_is_latest_several_chunked(
                inserted_object_ids,
                self.core_collection_edge,
                self.core_collection_edge,
            )
        self.update_object_key_mapping(
            self.core_collection_edge, objects, existing_objects
        )

        # Run post-upload hooks
        self._run_post_upload_hooks(
            self.core_collection_edge, objects, inserted_object_ids, existing_objects
        )

        return inserted_object_ids, deprecated_key_ids

    def resolve_embedded_relationships(self, relationships):
        endpoints = {
            edge[field] for edge in relationships for field in ("source_ref", "target_ref")
        }
        keys = {endpoint: self.object_key_mapping[endpoint]
                for endpoint in endpoints if endpoint in self.object_key_mapping}
        query = """
        FOR doc IN @@collection OPTIONS {indexHint: "s2a_search", forceIndexHint: true}
            FILTER doc.id IN @references AND doc._is_latest == true
            SORT doc._record_created, doc._key
            RETURN [doc.id, doc._id]
        """
        for collection in (self.core_collection_vertex, self.core_collection_edge):
            for batch in utils.chunked(sorted(endpoints - keys.keys()), 5000):
                keys.update(self.arango.execute_raw_query(
                    query, bind_vars={"@collection": collection, "references": batch},
                ))
        resolved = [
            edge for edge in relationships
            if edge["source_ref"] in keys and edge["target_ref"] in keys
        ]
        omitted = len(relationships) - len(resolved)
        if omitted:
            module_logger.warning("Skipped %d generated relationships with unresolved endpoints", omitted)
        return resolved, keys

    def map_embedded_relationships(self, bundle_objects, inserted_object_ids):
        objects = []
        for obj in tqdm(bundle_objects, desc="upload_embedded_edges"):
            if obj["id"] not in inserted_object_ids:
                continue
            if self.include_embedded_relationships_attributes:
                pass
            elif (
                self.ignore_embedded_relationships_smo and obj["type"] in SMO_TYPES
            ) or (
                self.ignore_embedded_relationships_sro and obj["type"] == "relationship"
            ):
                continue

            for ref_type, targets in utils.get_embedded_refs(
                obj, attributes=self.include_embedded_relationships_attributes
            ):
                utils.create_relationship_obj(
                    obj=obj,
                    source=obj.get("id"),
                    targets=targets,
                    relationship=ref_type,
                    arango_obj=self,
                    bundle_id=self.bundle_id or "",
                    insert_statement=objects,
                    extra_data=self.arangodb_extra_data,
                )

        edge_keys = self.object_key_mapping
        if self.require_resolved_embedded_references:
            objects, edge_keys = self.resolve_embedded_relationships(objects)

        module_logger.info(
            f"Inserting embedded relationship into database. Total objects: {len(objects)}"
        )

        self._run_pre_upload_hooks(self.core_collection_edge, objects)
        inserted_object_ids = []
        existing_objects = {}
        for chunk in utils.chunked(objects, 20_000):
            with self._upload_transaction():
                inserted, existing = self.arango.insert_relationships_chunked(
                    chunk, edge_keys, self.core_collection_edge
                )
                inserted_object_ids.extend(inserted)
                existing_objects.update(existing)
        self.arango.update_is_latest_several_chunked(
            inserted_object_ids, self.core_collection_edge, self.core_collection_edge
        )

        # Run post-upload hooks
        self._run_post_upload_hooks(
            self.core_collection_edge, objects, inserted_object_ids, existing_objects
        )

        return inserted_object_ids, existing_objects

    def import_default_objects(self):
        self.process_bundle_into_graph(
            self.default_objects(),
            notes="automatically imported on collection creation",
            is_default_objects=True,
        )

    def run(self, data=None, *, before_upload=None, after_upload=None):
        """Import a bundle, optionally replacing graph data in the same transaction.

        Each supplied callback receives the transaction-bound ArangoDBService.
        The after-upload callback runs once, after every chunk and before commit.
        A callback failure aborts the graph transaction. Callback graph writes
        must use the current importer vertex and edge collections.
        """
        if not data and not self.file:
            raise Exception("file or data must be passed")

        if not data:
            if self.is_large_file:
                module_logger.info("using large file mode")
                os.makedirs("db_loader_tempfiles", exist_ok=True)
                bundle_loader = BundleLoader(
                    self.file, db_path=f"db_loader_tempfiles/mydb_{time.time()}.sqlite"
                )
                with self._replacement_transaction(before_upload, after_upload):
                    for chunk in bundle_loader.chunks:
                        self.run_with_bundle(
                            {
                                "type": "bundle",
                                "objects": chunk,
                                "id": bundle_loader.bundle_id,
                            }
                        )
                return
            else:
                module_logger.info("using regular file mode")
                with open(self.file, "r") as input_file:
                    file_data = input_file.read()
                    try:
                        data = json.loads(file_data)
                        self.bundle_id = self.bundle_id or data["id"]
                    except Exception as e:
                        raise Exception("Invalid file type")
                try:
                    validate(instance=data, schema=config.json_schema)
                except Exception as e:
                    raise Exception("Invalid File structure")

        if after_upload is not None:
            self.run_with_bundle(data, before_upload=before_upload, after_upload=after_upload)
        elif before_upload is not None:
            self.run_with_bundle(data, before_upload=before_upload)
        else:
            self.run_with_bundle(data)

    def run_with_bundle(self, bundle_dict, *, before_upload=None, after_upload=None):
        if bundle_dict.get("type", None) != "bundle":
            raise Exception("Provided file is not a STIX bundle. Aborted")

        all_objects = bundle_dict["objects"]
        with self._replacement_transaction(before_upload, after_upload):
            self._upload_bundle_objects(all_objects)

    @contextmanager
    def _replacement_transaction(self, before_upload, after_upload):
        if before_upload is None and after_upload is None:
            yield
            return

        with self._upload_transaction():
            self._atomic_upload = True
            try:
                if before_upload is not None:
                    before_upload(self.arango)
                yield
                if after_upload is not None:
                    after_upload(self.arango)
            finally:
                self._atomic_upload = False

    def _upload_bundle_objects(self, all_objects):
        module_logger.info(
            f"Loading default objects from url and store into {self.core_collection_vertex}"
        )
        self.import_default_objects()

        module_logger.info(
            f"Load objects from file: {self.file} and store into {self.core_collection_vertex}"
        )
        # Pre-upload hooks will be called within process_bundle_into_graph and map_relationships
        inserted_object_ids, _, deprecated_key_ids1 = self.process_bundle_into_graph(
            all_objects
        )
        module_logger.info("Mapping relationships now -> ")
        inserted_relationship_ids, deprecated_key_ids2 = self.map_relationships(
            self.filename, all_objects
        )

        if (
            not self.ignore_embedded_relationships
        ) or self.include_embedded_relationships_attributes:
            module_logger.info(
                "Creating new embedded relationships using _refs and _ref"
            )
            self.map_embedded_relationships(
                all_objects, inserted_object_ids + inserted_relationship_ids
            )

        with self._upload_transaction():
            self.arango.deprecate_relationships(
                deprecated_key_ids1, self.core_collection_edge
            )
            self.arango.deprecate_relationships(
                deprecated_key_ids2, self.core_collection_edge
            )


def pre_upload_hook(fail_on_error=False):
    """Decorator to register a function as a pre-upload hook.

    Args:
        fail_on_error: If True, exceptions in this hook will stop the entire process.
                      If False (default), exceptions are logged but processing continues.

    Example:
        @pre_upload_hook(fail_on_error=True)
        def add_metadata(instance, collection_name, objects):
            for obj in objects:
                obj['_custom_field'] = 'value'
    """

    def decorator(func):
        Stix2Arango.register_pre_upload_hook(func, fail_on_error=fail_on_error)
        return func

    return decorator


def post_upload_hook(fail_on_error=False):
    """Decorator to register a function as a post-upload hook.

    Args:
        fail_on_error: If True, exceptions in this hook will stop the entire process.
                      If False (default), exceptions are logged but processing continues.

    Example:
        @post_upload_hook(fail_on_error=True)
        def log_stats(instance, collection_name, objects, **kwargs):
            inserted_ids = kwargs.get('inserted_ids', [])
            print(f"Inserted {len(inserted_ids)} objects")
    """
    def decorator(func):
        Stix2Arango.register_post_upload_hook(func, fail_on_error=fail_on_error)
        return func

    return decorator
