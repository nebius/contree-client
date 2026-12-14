from __future__ import annotations

import pytest

from api_generator.ir import (
    ArgumentPresence,
    BodyKind,
    ModelTrait,
    OperationDef,
    ParameterEncoding,
    ParameterLocation,
    ResponseMode,
    SchemaConverter,
    SpecIR,
    SuccessPolicy,
    TypeKind,
    TypeRef,
    build_ir,
)
from api_generator.loader import Spec, load_spec
from api_generator.python.emitter import render_operation_status


@pytest.fixture(scope="module")
def ir(spec_source: str) -> SpecIR:
    return build_ir(load_spec(spec_source))


def op_by_name(ir: SpecIR, name: str) -> OperationDef:
    for op in ir.operations:
        if op.name == name:
            return op
    raise AssertionError(f"operation {name!r} not generated")


def test_expected_operations_present(ir: SpecIR) -> None:
    names = {op.name for op in ir.operations}
    assert {
        "list_images",
        "delete_image_tag",
        "update_image_tag",
        "import_image",
        "upload_file",
        "list_files",
        "get_file",
        "check_file_exists",
        "spawn_instance",
        "list_operations",
        "get_operation_status",
        "cancel_operation",
        "iter_operation_events",
        "inspect_find_image_by_tag",
        "inspect_image",
        "inspect_image_download",
        "check_image_file",
        "inspect_image_archive",
        "check_image_archive",
        "inspect_image_list",
        "whoami",
    } <= names


def test_redirect_and_websocket_operations_skipped(ir: SpecIR) -> None:
    names = {op.name for op in ir.operations}
    assert "inspect_redirect" not in names
    assert "inspect_image_redirect" not in names
    assert "operation_attach" not in names


def test_sse_operation(ir: SpecIR) -> None:
    op = op_by_name(ir, "iter_operation_events")
    assert op.response.mode is ResponseMode.SSE
    assert op.response.type == TypeRef(TypeKind.MODEL, name="OperationEvent")
    assert op.response.resume_argument == "last_event_id"
    assert op.request.accept == "text/event-stream"
    arg_names = [arg.name for arg in op.arguments]
    assert arg_names[0] == "operation_id"
    assert "follow" in arg_names
    assert "last_event_id" in arg_names


def test_event_discriminators_cover_schema(ir: SpecIR, spec_source: str) -> None:
    spec = load_spec(spec_source)
    variants = dict(ir.event_data_variants)
    assert set(variants) == set(ir.event_type_values)
    payloads = spec.schemas["OperationEvent"]["properties"]["data"]["oneOf"]
    assert {variant.name for variant in variants.values()} == {
        payload["$ref"].rsplit("/", 1)[-1] for payload in payloads
    }
    event = next(model for model in ir.models if model.name == "OperationEvent")
    data = next(field for field in event.fields if field.name == "data")
    assert data.discriminator is not None
    assert data.discriminator.cases == ir.event_data_variants


def test_live_instance_operations(ir: SpecIR) -> None:
    for name, mode in (
        ("inspect_instance_list", ResponseMode.JSON),
        ("inspect_instance_grep", ResponseMode.JSON),
        ("inspect_instance_download", ResponseMode.BYTES),
        ("inspect_instance_archive", ResponseMode.BYTE_STREAM),
        ("check_instance_file", ResponseMode.STATUS_BOOL),
        ("check_instance_archive", ResponseMode.STATUS_BOOL),
        ("apply_instance_file", ResponseMode.EMPTY),
    ):
        operation = op_by_name(ir, name)
        assert operation.path.startswith("/operations/{operation_uuid}/")
        assert operation.response.mode is mode
        assert operation.arguments[0].name == "operation_uuid"
        assert operation.arguments[0].required

    upload = op_by_name(ir, "apply_instance_file")
    assert upload.http_method == "POST"
    assert not upload.request.idempotent
    assert upload.response.success_statuses == (204,)
    assert upload.request.body is not None
    assert upload.request.body.kind is BodyKind.JSON_INLINE
    assert {binding.wire_name for binding in upload.request.body.bindings} == {
        "file_uuid",
        "path",
        "unpack",
        "replace",
        "merge",
    }
    arguments = {argument.name: argument for argument in upload.arguments}
    assert arguments["file_uuid"].required
    assert arguments["path"].required
    for flag in ("unpack", "replace", "merge"):
        assert arguments[flag].type.kind is TypeKind.BOOLEAN
        assert arguments[flag].presence is ArgumentPresence.OMIT_IF_UNSET


def test_resource_limit_types(ir: SpecIR) -> None:
    models = {model.name: model for model in ir.models}
    for name in ("ProcessResourcesLimits", "InstanceResourcesLimits"):
        fields = {field.name: field for field in models[name].fields}
        for limit in ("cpu", "memory_mib", "memory_hard_mib", "address_space_mib"):
            assert fields[limit].type.kind is TypeKind.INTEGER
            nullable = name == "ProcessResourcesLimits" or limit != "cpu"
            assert fields[limit].nullable is nullable
            assert not fields[limit].required

    vm_memory = next(
        field
        for field in models["InstanceResourcesLimits"].fields
        if field.name == "vm_memory_mib"
    )
    assert vm_memory.type.kind is TypeKind.INTEGER
    assert not vm_memory.nullable
    assert not vm_memory.required

    for name, expected in (
        ("ExecSpec", "ProcessResourcesLimits"),
        ("InstanceSpawnRequest", "InstanceResourcesLimits"),
    ):
        field = next(
            field for field in models[name].fields if field.name == "resources_limits"
        )
        assert field.type == TypeRef(TypeKind.MODEL, name=expected)


def test_import_image_returns_uuid(ir: SpecIR) -> None:
    op = op_by_name(ir, "import_image")
    assert op.response.mode is ResponseMode.JSON
    assert op.response.type == TypeRef(TypeKind.STRING)
    assert op.response.json_path == ("uuid",)


def test_subprocess_create_returns_spid(ir: SpecIR) -> None:
    op = op_by_name(ir, "operation_subprocess_create")
    assert op.response.mode is ResponseMode.JSON
    assert op.response.type == TypeRef(TypeKind.INTEGER)
    assert op.response.json_path == ("spid",)


@pytest.mark.parametrize(
    "model_name", ["NetworkPolicy", "NetworkPolicyListItemSummary"]
)
def test_network_policy_response_fields(ir: SpecIR, model_name: str) -> None:
    model = next(model for model in ir.models if model.name == model_name)
    fields = {field.name: field for field in model.fields}

    assert fields["cidrs"].required
    assert fields["domains"].required
    assert not fields["sni"].required
    assert not fields["sni"].nullable


def test_network_policy_tag_list_preserves_envelope(ir: SpecIR) -> None:
    response = op_by_name(ir, "list_network_policy_tags").response
    assert response.mode is ResponseMode.JSON
    assert response.type == TypeRef(
        TypeKind.MODEL, name="ListNetworkPolicyTagsResponse"
    )
    assert response.json_path == ()
    assert response.success is SuccessPolicy.ANY_2XX
    assert response.success_statuses == (200,)
    model = next(
        model for model in ir.models if model.name == "ListNetworkPolicyTagsResponse"
    )
    assert len(model.fields) == 1
    tags = model.fields[0]
    assert tags.name == "tags"
    assert tags.required
    assert tags.type == TypeRef(
        TypeKind.LIST,
        arguments=(TypeRef(TypeKind.MODEL, name="NetworkPolicyTag"),),
    )


def test_network_policy_tag_returns_json_at_exact_302(ir: SpecIR) -> None:
    response = op_by_name(ir, "get_network_policy_tag").response
    assert response.mode is ResponseMode.JSON
    assert response.type == TypeRef(TypeKind.MODEL, name="NetworkPolicyTag")
    assert response.success is SuccessPolicy.EXACT
    assert response.success_statuses == (302,)
    assert response.json_path == ()
    assert response.header_name is None


def test_integer_path_param_is_semantic(ir: SpecIR) -> None:
    op = op_by_name(ir, "operation_subprocess")
    spid = next(arg for arg in op.arguments if arg.name == "spid")
    parameter = next(
        param for param in op.request.parameters if param.argument == "spid"
    )
    assert spid.type == TypeRef(TypeKind.INTEGER)
    assert spid.presence is ArgumentPresence.REQUIRED
    assert parameter.location is ParameterLocation.PATH


@pytest.mark.parametrize(
    ("operation_id", "operation_name", "endpoint", "uuid_param"),
    (
        (
            "inspectImageGrep",
            "inspect_image_grep",
            "/inspect/{image_uuid}/grep",
            "image_uuid",
        ),
        (
            "inspectInstanceGrep",
            "inspect_instance_grep",
            "/operations/{operation_uuid}/inspect/grep",
            "operation_uuid",
        ),
    ),
)
def test_grep_repeatable_query_params_accept_sequences(
    operation_id: str, operation_name: str, endpoint: str, uuid_param: str
) -> None:
    spec = make_synthetic_spec(
        {},
        paths={
            endpoint: {
                "get": {
                    "operationId": operation_id,
                    "parameters": [
                        {
                            "name": uuid_param,
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "pattern",
                            "in": "query",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "path",
                            "in": "query",
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "glob",
                            "in": "query",
                            "schema": {"type": "string"},
                        },
                    ],
                    "responses": {"204": {"description": "No content"}},
                }
            }
        },
    )
    op = op_by_name(build_ir(spec), operation_name)
    arguments = {argument.name: argument for argument in op.arguments}
    parameters = {parameter.argument: parameter for parameter in op.request.parameters}
    repeatable_type = TypeRef(
        TypeKind.UNION,
        arguments=(
            TypeRef(TypeKind.STRING),
            TypeRef(
                TypeKind.SEQUENCE,
                arguments=(TypeRef(TypeKind.STRING),),
            ),
        ),
    )

    assert arguments["pattern"].type == repeatable_type
    assert arguments["pattern"].presence is ArgumentPresence.REQUIRED
    for name in ("path", "glob"):
        assert arguments[name].type == repeatable_type
        assert arguments[name].presence is ArgumentPresence.OMIT_IF_NULL
        assert arguments[name].nullable

    for name in ("pattern", "path", "glob"):
        assert parameters[name].location is ParameterLocation.QUERY
        assert parameters[name].encoding is ParameterEncoding.IDENTITY
        assert parameters[name].repeatable


def test_download_has_buffered_and_streaming_bytes_behavior(ir: SpecIR) -> None:
    op = op_by_name(ir, "inspect_image_download")
    assert op.response.mode is ResponseMode.BYTES
    assert op.response.type == TypeRef(TypeKind.BYTES)


@pytest.mark.parametrize(
    ("operation_id", "operation_name", "endpoint", "content", "response_mode"),
    (
        (
            "inspectInstanceArchive",
            "inspect_instance_archive",
            "/operations/{operation_uuid}/inspect/archive",
            {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}},
            ResponseMode.BYTE_STREAM,
        ),
        (
            "inspectInstanceFile",
            "inspect_instance_list",
            "/operations/{operation_uuid}/inspect/list",
            {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/DirectoryList"}
                }
            },
            ResponseMode.JSON,
        ),
    ),
)
def test_live_inspection_matches_image_client_conventions(
    operation_id: str,
    operation_name: str,
    endpoint: str,
    content: dict,
    response_mode: ResponseMode,
) -> None:
    spec = make_synthetic_spec(
        {"DirectoryList": {"type": "object", "properties": {}}},
        paths={
            endpoint: {
                "get": {
                    "operationId": operation_id,
                    "parameters": [
                        {
                            "name": "operation_uuid",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {"200": {"content": content}},
                }
            }
        },
    )
    op = op_by_name(build_ir(spec), operation_name)
    assert op.path == endpoint
    assert op.response.mode is response_mode


def test_check_ops_return_bool(ir: SpecIR) -> None:
    for name in ("check_file_exists", "check_image_file", "check_image_archive"):
        response = op_by_name(ir, name).response
        assert response.mode is ResponseMode.STATUS_BOOL
        assert response.type == TypeRef(TypeKind.BOOLEAN)
        assert response.false_statuses == (404,)


def test_flag_param_is_bool(ir: SpecIR) -> None:
    op = op_by_name(ir, "list_images")
    tagged = next(arg for arg in op.arguments if arg.name == "tagged")
    parameter = next(
        param for param in op.request.parameters if param.argument == "tagged"
    )
    assert tagged.type == TypeRef(TypeKind.BOOLEAN)
    assert tagged.presence is ArgumentPresence.OMIT_IF_FALSE
    assert parameter.location is ParameterLocation.QUERY
    assert parameter.encoding is ParameterEncoding.ONE_IF_TRUE


def test_spawn_instance_flattens_body(ir: SpecIR) -> None:
    op = op_by_name(ir, "spawn_instance")
    arg_names = [arg.name for arg in op.arguments]
    assert arg_names[:2] == ["image", "command"]
    assert "env" in arg_names
    assert "files" in arg_names
    assert op.request.body is not None
    assert op.request.body.kind is BodyKind.JSON_MODEL
    assert op.request.body.model == TypeRef(
        TypeKind.MODEL,
        name="InstanceSpawnRequest",
    )
    assert {binding.argument for binding in op.request.body.bindings} == set(arg_names)


def test_body_arguments_preserve_presence_and_nullability(ir: SpecIR) -> None:
    op = op_by_name(ir, "spawn_instance")
    arguments = {argument.name: argument for argument in op.arguments}

    assert arguments["image"].presence is ArgumentPresence.REQUIRED
    assert not arguments["image"].nullable
    assert arguments["command"].presence is ArgumentPresence.OMIT_IF_UNSET
    assert arguments["command"].nullable
    assert arguments["env"].presence is ArgumentPresence.OMIT_IF_UNSET
    assert arguments["env"].nullable
    assert arguments["files"].presence is ArgumentPresence.OMIT_IF_UNSET
    assert not arguments["files"].nullable


def test_inline_body_preserves_nullable_optional_presence() -> None:
    spec = make_synthetic_spec(
        {},
        paths={
            "/sample": {
                "post": {
                    "operationId": "updateSample",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["name"],
                                    "properties": {
                                        "name": {"type": "string"},
                                        "note": {
                                            "type": "string",
                                            "nullable": True,
                                        },
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"204": {"description": "No content"}},
                }
            }
        },
    )
    op = op_by_name(build_ir(spec), "update_sample")
    arguments = {argument.name: argument for argument in op.arguments}

    assert op.request.body is not None
    assert op.request.body.kind is BodyKind.JSON_INLINE
    assert [
        (binding.wire_name, binding.argument) for binding in op.request.body.bindings
    ] == [("name", "name"), ("note", "note")]
    assert arguments["name"].presence is ArgumentPresence.REQUIRED
    assert not arguments["name"].nullable
    assert arguments["note"].presence is ArgumentPresence.OMIT_IF_UNSET
    assert arguments["note"].nullable


def test_binary_body_has_explicit_content_binding(ir: SpecIR) -> None:
    op = op_by_name(ir, "upload_file")
    content = next(argument for argument in op.arguments if argument.name == "content")

    assert content.type == TypeRef(
        TypeKind.UNION,
        arguments=(
            TypeRef(TypeKind.BYTES),
            TypeRef(TypeKind.BINARY_STREAM),
        ),
    )
    assert content.presence is ArgumentPresence.REQUIRED
    assert op.request.body is not None
    assert op.request.body.kind is BodyKind.BINARY
    assert [
        (binding.wire_name, binding.argument) for binding in op.request.body.bindings
    ] == [("content", "content")]


def test_parameter_encodings_are_semantic(ir: SpecIR) -> None:
    list_images = op_by_name(ir, "list_images")
    parameters = {
        parameter.argument: parameter for parameter in list_images.request.parameters
    }
    assert parameters["limit"].encoding is ParameterEncoding.STRING
    assert parameters["since"].encoding is ParameterEncoding.TIME
    assert parameters["tagged"].encoding is ParameterEncoding.ONE_IF_TRUE

    events = op_by_name(ir, "iter_operation_events")
    last_event_id = next(
        parameter
        for parameter in events.request.parameters
        if parameter.argument == "last_event_id"
    )
    assert last_event_id.wire_name == "Last-Event-Id"
    assert last_event_id.location is ParameterLocation.HEADER
    assert last_event_id.encoding is ParameterEncoding.STRING


def test_stream_response_modes_are_semantic(ir: SpecIR) -> None:
    download = op_by_name(ir, "inspect_image_download")
    archive = op_by_name(ir, "inspect_image_archive")
    events = op_by_name(ir, "iter_operation_events")

    assert download.response.mode is ResponseMode.BYTES
    assert download.response.type == TypeRef(TypeKind.BYTES)
    assert archive.response.mode is ResponseMode.BYTE_STREAM
    assert archive.response.type == TypeRef(TypeKind.BYTES)
    assert events.response.mode is ResponseMode.SSE
    assert events.response.type == TypeRef(TypeKind.MODEL, name="OperationEvent")


@pytest.mark.parametrize(
    ("operation_name", "iterator_name", "item_name", "items_path"),
    (
        ("list_images", "iter_images", "Image", ("images",)),
        ("list_files", "iter_files", "File", ("files",)),
        ("list_operations", "iter_operations", "OperationSummary", ()),
    ),
)
def test_pagination_is_part_of_operation_ir(
    ir: SpecIR,
    operation_name: str,
    iterator_name: str,
    item_name: str,
    items_path: tuple[str, ...],
) -> None:
    pagination = op_by_name(ir, operation_name).pagination

    assert pagination is not None
    assert pagination.iterator_name == iterator_name
    assert pagination.item_type == TypeRef(TypeKind.MODEL, name=item_name)
    assert pagination.items_path == items_path
    assert pagination.limit_argument == "limit"
    assert pagination.offset_argument == "offset"
    assert pagination.max_page_size == 1000


def test_text_param_skipped(ir: SpecIR) -> None:
    op = op_by_name(ir, "inspect_image_list")
    assert "text" not in [arg.name for arg in op.arguments]


def test_nested_models_synthesized(ir: SpecIR) -> None:
    names = set(ir.model_names)
    assert "FileSpec" in names
    assert "ImageImportRegistry" in names
    assert "OperationResult" in names
    assert "InstanceResultState" in names


def test_operation_instance_metadata_merged(ir: SpecIR) -> None:
    model = next(
        model for model in ir.models if model.name == "OperationInstanceMetadata"
    )
    field_names = {field.name for field in model.fields}
    assert {"command", "image", "result", "env"} <= field_names


def make_synthetic_spec(schemas: dict, *, paths: dict | None = None) -> Spec:
    status_enum = {"type": "string", "enum": ["SUCCESS", "FAILED"]}
    return Spec(
        {
            "info": {"version": "0"},
            "servers": [{"variables": {"baseUrl": {"default": "https://x.dev"}}}],
            "paths": paths or {},
            "components": {
                "schemas": {
                    "OperationSummary": {
                        "type": "object",
                        "properties": {"status": status_enum},
                    },
                    "EventDataCompletion": {
                        "type": "object",
                        "properties": {"status": status_enum},
                    },
                    "OperationEventType": {
                        "type": "string",
                        "enum": ["init"],
                    },
                    **schemas,
                }
            },
        },
        "",
    )


def response_spec(
    schema: dict, *, status: str = "200", schemas: dict | None = None
) -> Spec:
    return make_synthetic_spec(
        schemas or {},
        paths={
            "/sample": {
                "get": {
                    "operationId": "readSample",
                    "responses": {
                        status: {
                            "content": {"application/json": {"schema": schema}},
                        },
                    },
                },
            },
        },
    )


def test_inline_response_preserves_all_declared_fields() -> None:
    spec = response_spec(
        {
            "type": "object",
            "required": ["count"],
            "properties": {
                "count": {"type": "integer"},
                "next": {"type": "string", "nullable": True},
                "details": {
                    "type": "object",
                    "required": ["ready"],
                    "properties": {"ready": {"type": "boolean"}},
                },
            },
        }
    )
    ir = build_ir(spec)
    response = op_by_name(ir, "read_sample").response
    assert response.type == TypeRef(TypeKind.MODEL, name="ReadSampleResponse")
    assert response.json_path == ()
    model = next(model for model in ir.models if model.name == "ReadSampleResponse")
    fields = {field.name: field for field in model.fields}
    assert set(fields) == {"count", "next", "details"}
    assert fields["count"].required
    assert fields["count"].type == TypeRef(TypeKind.INTEGER)
    assert not fields["next"].required
    assert fields["next"].nullable
    assert fields["details"].type == TypeRef(
        TypeKind.MODEL, name="ReadSampleResponseDetails"
    )
    assert "ReadSampleResponseDetails" in ir.model_names


def test_inline_optional_scalar_is_not_unwrapped() -> None:
    ir = build_ir(
        response_spec(
            {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            }
        )
    )
    response = op_by_name(ir, "read_sample").response
    assert response.type == TypeRef(TypeKind.MODEL, name="ReadSampleResponse")
    assert response.json_path == ()


def test_inline_map_response_does_not_discard_values() -> None:
    spec = response_spec(
        {
            "type": "object",
            "additionalProperties": {"type": "string"},
        }
    )
    with pytest.raises(ValueError, match="unsupported inline response in readSample"):
        build_ir(spec)


def test_inline_response_name_collision_fails() -> None:
    spec = response_spec(
        {"type": "object", "properties": {"value": {"type": "string"}}},
        schemas={
            "ReadSampleResponse": {
                "type": "object",
                "properties": {"other": {"type": "boolean"}},
            },
        },
    )
    with pytest.raises(ValueError, match=r"ReadSampleResponse.*already exists"):
        build_ir(spec)


@pytest.mark.parametrize("status", ["200", "201", "302"])
def test_json_success_policy_preserves_declared_redirect_status(status: str) -> None:
    schema = {"type": "object", "properties": {"value": {"type": "string"}}}
    spec = response_spec(
        {"$ref": "#/components/schemas/Sample"},
        status=status,
        schemas={"Sample": schema},
    )
    response = op_by_name(build_ir(spec), "read_sample").response
    assert response.mode is ResponseMode.JSON
    assert response.type == TypeRef(TypeKind.MODEL, name="Sample")
    expected = SuccessPolicy.EXACT if status == "302" else SuccessPolicy.ANY_2XX
    assert response.success is expected
    assert response.success_statuses == (int(status),)


def test_inline_redirect_response_has_exact_status() -> None:
    spec = response_spec(
        {"type": "object", "properties": {"value": {"type": "string"}}},
        status="302",
    )
    response = op_by_name(build_ir(spec), "read_sample").response
    assert response.type == TypeRef(TypeKind.MODEL, name="ReadSampleResponse")
    assert response.success is SuccessPolicy.EXACT
    assert response.success_statuses == (302,)


def test_untyped_redirect_response_is_not_inferred_as_json() -> None:
    spec = make_synthetic_spec(
        {},
        paths={
            "/sample": {
                "get": {
                    "operationId": "readSample",
                    "responses": {"302": {"description": "Redirect"}},
                },
            },
        },
    )
    with pytest.raises(ValueError, match="cannot infer response kind for readSample"):
        build_ir(spec)


def synthetic_fields(schemas: dict, name: str = "Sample") -> dict[str, TypeRef]:
    spec = make_synthetic_spec(schemas)
    converter = SchemaConverter(spec)  # type: ignore[arg-type]
    converter.convert_object(name, spec.schemas[name])  # type: ignore[attr-defined]
    model = converter.model_by_name(name)
    return {field.name: field.type for field in model.fields}


def test_field_name_is_separate_from_wire_name() -> None:
    spec = make_synthetic_spec(
        {
            "Sample": {
                "type": "object",
                "properties": {"wireName": {"type": "string"}},
            }
        }
    )
    converter = SchemaConverter(spec)  # type: ignore[arg-type]
    converter.convert_object("Sample", spec.schemas["Sample"])  # type: ignore[attr-defined]
    (field,) = converter.model_by_name("Sample").fields

    assert field.name == "wire_name"
    assert field.wire_name == "wireName"


def test_scalar_types_are_semantic() -> None:
    fields = synthetic_fields(
        {
            "Sample": {
                "type": "object",
                "properties": {
                    "anything": {},
                    "text": {"type": "string"},
                    "count": {"type": "integer"},
                    "ratio": {"type": "number"},
                    "enabled": {"type": "boolean"},
                    "created_at": {"type": "string", "format": "date-time"},
                    "choice": {"type": "string", "enum": ["first", "second"]},
                },
            }
        }
    )

    assert fields == {
        "anything": TypeRef(TypeKind.ANY),
        "text": TypeRef(TypeKind.STRING),
        "count": TypeRef(TypeKind.INTEGER),
        "ratio": TypeRef(TypeKind.NUMBER),
        "enabled": TypeRef(TypeKind.BOOLEAN),
        "created_at": TypeRef(TypeKind.DATETIME),
        "choice": TypeRef(TypeKind.LITERAL, values=("first", "second")),
    }


def test_collection_types_have_semantic_arguments() -> None:
    child = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
    }
    fields = synthetic_fields(
        {
            "Child": child,
            "Sample": {
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "children": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/Child"},
                    },
                    "flags": {
                        "type": "object",
                        "additionalProperties": {"type": "boolean"},
                    },
                    "attributes": {"type": "object"},
                },
            },
        }
    )

    assert fields["names"] == TypeRef(
        TypeKind.LIST,
        arguments=(TypeRef(TypeKind.STRING),),
    )
    assert fields["children"] == TypeRef(
        TypeKind.LIST,
        arguments=(TypeRef(TypeKind.MODEL, name="Child"),),
    )
    assert fields["flags"] == TypeRef(
        TypeKind.MAP,
        arguments=(TypeRef(TypeKind.BOOLEAN),),
    )
    assert fields["attributes"] == TypeRef(
        TypeKind.MAP,
        arguments=(TypeRef(TypeKind.ANY),),
    )


def test_named_model_enum_and_alias_types_are_distinct() -> None:
    fields = synthetic_fields(
        {
            "Child": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
            },
            "Sample": {
                "type": "object",
                "properties": {
                    "child": {"$ref": "#/components/schemas/Child"},
                    "status": {
                        "type": "string",
                        "enum": ["SUCCESS", "FAILED"],
                    },
                    "event_type": {"$ref": "#/components/schemas/OperationEventType"},
                },
            },
        }
    )

    assert fields["child"] == TypeRef(TypeKind.MODEL, name="Child")
    assert fields["status"] == TypeRef(TypeKind.ENUM, name="OperationStatus")
    assert fields["event_type"] == TypeRef(
        TypeKind.ALIAS,
        name="OperationEventType",
    )


def test_scalar_unions_generalized() -> None:
    spec = make_synthetic_spec(
        {
            "Sample": {
                "type": "object",
                "properties": {
                    "one_of": {"oneOf": [{"type": "number"}, {"type": "string"}]},
                    "any_of": {"anyOf": [{"type": "boolean"}, {"type": "integer"}]},
                },
            }
        }
    )
    converter = SchemaConverter(spec)  # type: ignore[arg-type]
    converter.convert_object("Sample", spec.schemas["Sample"])  # type: ignore[attr-defined]
    sample = converter.model_by_name("Sample")
    fields = {field.name: field for field in sample.fields}
    assert fields["one_of"].type == TypeRef(
        TypeKind.UNION,
        arguments=(TypeRef(TypeKind.NUMBER), TypeRef(TypeKind.STRING)),
    )
    assert fields["any_of"].type == TypeRef(
        TypeKind.UNION,
        arguments=(TypeRef(TypeKind.BOOLEAN), TypeRef(TypeKind.INTEGER)),
    )


def test_object_union_without_override_fails_fast() -> None:
    spec = make_synthetic_spec(
        {
            "Sample": {
                "type": "object",
                "properties": {
                    "payload": {
                        "oneOf": [
                            {"type": "object"},
                            {"type": "string"},
                        ]
                    }
                },
            }
        }
    )
    converter = SchemaConverter(spec)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unsupported oneOf"):
        converter.convert_object("Sample", spec.schemas["Sample"])  # type: ignore[attr-defined]


def test_file_item_union_still_generic(ir: SpecIR) -> None:
    file_item = next(model for model in ir.models if model.name == "FileItem")
    fields = {field.name: field for field in file_item.fields}
    expected = TypeRef(
        TypeKind.UNION,
        arguments=(TypeRef(TypeKind.STRING), TypeRef(TypeKind.INTEGER)),
    )
    assert fields["owner"].type == expected
    assert fields["group"].type == expected


def test_operation_response_metadata_has_semantic_discriminator(ir: SpecIR) -> None:
    operation_response = next(
        model for model in ir.models if model.name == "OperationResponse"
    )
    metadata = next(
        field for field in operation_response.fields if field.name == "metadata"
    )

    instance = TypeRef(TypeKind.MODEL, name="OperationInstanceMetadata")
    image_import = TypeRef(TypeKind.MODEL, name="ImageImportMetadata")
    assert metadata.type == TypeRef(
        TypeKind.UNION,
        arguments=(instance, image_import),
    )
    assert metadata.discriminator is not None
    assert metadata.discriminator.parent_field == "kind"
    assert metadata.discriminator.cases == (("instance", instance),)
    assert metadata.discriminator.fallback == image_import
    assert metadata.discriminator.name is None


def test_operation_event_data_has_semantic_discriminator(ir: SpecIR) -> None:
    operation_event = next(
        model for model in ir.models if model.name == "OperationEvent"
    )
    data = next(field for field in operation_event.fields if field.name == "data")
    raw_payload = TypeRef(
        TypeKind.MAP,
        arguments=(TypeRef(TypeKind.ANY),),
    )

    assert data.type == TypeRef(
        TypeKind.UNION,
        arguments=(TypeRef(TypeKind.ALIAS, name="EventData"), raw_payload),
    )
    assert data.discriminator is not None
    assert data.discriminator.parent_field == "type"
    assert data.discriminator.name == "EventData"
    assert data.discriminator.fallback == raw_payload
    cases = dict(data.discriminator.cases)
    assert cases["stdout"] == TypeRef(TypeKind.MODEL, name="EventDataStream")
    assert cases["completion"] == TypeRef(
        TypeKind.MODEL,
        name="EventDataCompletion",
    )


def test_model_traits_describe_shared_semantics(ir: SpecIR) -> None:
    models = {model.name: model for model in ir.models}

    assert models["StreamRepr"].traits == frozenset({ModelTrait.STREAM_VALUE})
    assert models["EventDataStream"].traits == frozenset({ModelTrait.STREAM_VALUE})
    assert models["ClosableStreamRepr"].traits == frozenset({ModelTrait.STREAM_VALUE})
    assert models["FileSpec"].traits == frozenset({ModelTrait.FILE_MODE})
    assert models["GrepMatch"].traits == frozenset({ModelTrait.GREP_MATCH})
    assert models["GrepResult"].traits == frozenset({ModelTrait.GREP_RESULT})
    assert models["DirectoryList"].traits == frozenset({ModelTrait.DIRECTORY_LIST})
    assert models["OperationEvent"].traits == frozenset()


def test_find_image_by_tag_returns_image_uuid(ir: SpecIR) -> None:
    op = op_by_name(ir, "inspect_find_image_by_tag")
    assert op.response.mode is ResponseMode.LOCATION
    assert op.response.type == TypeRef(TypeKind.STRING)
    assert op.response.success is SuccessPolicy.EXACT
    assert op.response.success_statuses == (302,)
    assert op.response.header_name == "location"


def test_operation_status_renders_zero_one_many_sets() -> None:
    """P2-10: 0/1/N terminal statuses must all render valid Python."""

    def ir_with(statuses: list[str], terminal: list[str]) -> SpecIR:
        return SpecIR(
            default_base_url="",
            spec_text="",
            spec_sha256="",
            models=[],
            operations=[],
            event_type_values=[],
            status_values=statuses,
            terminal_status_values=terminal,
        )

    for statuses, terminal in (
        (["RUNNING"], []),
        (["RUNNING", "SUCCESS"], ["SUCCESS"]),
        (["A", "B", "C"], ["B", "C"]),
        (["SUCCESS"], ["SUCCESS"]),  # empty ACTIVE set
    ):
        source = render_operation_status(ir_with(statuses, terminal))
        compile(source, "<generated>", "exec")  # SyntaxError = failure
        assert "frozenset((,))" not in source
