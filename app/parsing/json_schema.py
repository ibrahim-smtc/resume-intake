"""The small JSON-schema builders both extraction schemas use (resume/schema.py, jd/jd_schema.py)."""


def obj(props: dict) -> dict:
    """Critical: Perfox silently drops fields not listed in `required`.
    Every property defined here is automatically added to `required`.
    """
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


def string(description: str = "") -> dict:
    return {"type": "string", "description": description}


def array(items: dict, description: str = "") -> dict:
    return {"type": "array", "items": items, "description": description}
