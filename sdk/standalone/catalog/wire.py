"""Encode projected JSON values without rounding any source number."""
import json


class Number(str):
    """A numeric token returned by the JSON decoder, including its exponent."""


def _unique_members(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON member")
        result[name] = value
    return result


def _invalid_constant(_):
    raise ValueError("Invalid JSON number")


def loads(raw):
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw, parse_int=Number, parse_float=Number,
                      parse_constant=_invalid_constant, object_pairs_hook=_unique_members)


def _tokens(value):
    if isinstance(value, Number):
        # Instances come from the JSON grammar, not from converting a float.
        yield str(value)
    elif isinstance(value, dict):
        yield "{"
        for index, (name, item) in enumerate(value.items()):
            if index:
                yield ","
            yield json.dumps(name, ensure_ascii=True)
            yield ":"
            yield from _tokens(item)
        yield "}"
    elif isinstance(value, list):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield from _tokens(item)
        yield "]"
    else:
        yield json.dumps(value, ensure_ascii=True, allow_nan=False)


def dumps(value):
    return "".join(_tokens(value))
