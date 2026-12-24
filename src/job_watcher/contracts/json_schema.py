"""Strict inference schemas can require fields that stay optional on historical wires."""

from copy import deepcopy


def strict_output_schema(schema):
    result = deepcopy(schema)

    def visit(value):
        if isinstance(value, dict):
            value.pop("default", None)
            if "properties" in value:
                value["required"] = list(value["properties"])
                value["additionalProperties"] = False
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(result)
    return result
