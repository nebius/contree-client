"""Nullable map entries retain their types and conversion behavior."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from api_generator.golang.naming import go_type
from api_generator.ir import SchemaConverter
from api_generator.js.emitter import dump_type, parse_type, ts_type
from api_generator.loader import load_spec
from api_generator.python.emitter import (
    render_dump_value,
    render_parse_value,
    render_type_ref,
)


@pytest.mark.parametrize(
    ("value_schema", "python", "typescript", "go"),
    [
        (
            {"type": "string"},
            "dict[str, str]",
            "Record<string, string>",
            "map[string]string",
        ),
        (
            {"type": "string", "nullable": True},
            "dict[str, str | None]",
            "Record<string, string | null>",
            "map[string]*string",
        ),
        (
            {"type": "string", "format": "date-time", "nullable": True},
            "dict[str, datetime | None]",
            "Record<string, Date | null>",
            "map[string]*time.Time",
        ),
    ],
)
def test_map_value_types(spec_source, value_schema, python, typescript, go):
    converter = SchemaConverter(load_spec(spec_source))
    type_ref, nullable = converter.field_type(
        "Sample", "values", {"type": "object", "additionalProperties": value_schema}
    )

    assert not nullable
    assert render_type_ref(type_ref) == python
    assert ts_type(type_ref) == typescript
    assert go_type(type_ref) == go


def test_nullable_datetime_map_conversion(spec_source):
    converter = SchemaConverter(load_spec(spec_source))
    type_ref, _ = converter.field_type(
        "Sample",
        "values",
        {
            "type": "object",
            "additionalProperties": {
                "type": "string",
                "format": "date-time",
                "nullable": True,
            },
        },
    )
    wire = {"missing": None, "present": "2026-11-01T12:00:00+00:00"}
    parsed = eval(
        render_parse_value(type_ref, "wire"),
        {"wire": wire, "parse_datetime": datetime.fromisoformat},
    )
    assert parsed == {
        "missing": None,
        "present": datetime(2026, 11, 1, 12, tzinfo=timezone.utc),
    }
    assert eval(render_dump_value(type_ref, "parsed"), {"parsed": parsed}) == wire

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for generated JavaScript conversion")
    source = f"""
        import assert from "node:assert/strict";
        const parseDatetime = (value) => new Date(value);
        const wire = {json.dumps(wire)};
        const parsed = {parse_type(type_ref, "wire")};
        assert.equal(parsed.missing, null);
        assert.ok(parsed.present instanceof Date);
        const dumped = {dump_type(type_ref, "parsed")};
        assert.deepEqual(dumped, {{
            missing: null, present: "2026-11-01T12:00:00.000Z"
        }});
    """
    subprocess.run([node, "--input-type=module", "-e", source], check=True)
