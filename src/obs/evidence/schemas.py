"""Strict JSON decoding and structural checks for vendored evidence schemas."""
import json
import re


def matches(value, schema, documents, document, *, pattern=re.search):
    """Check only the keywords used by the pinned schemas. Callers check formats."""
    def check(item, rule, source):
        return matches(item, rule, documents, source, pattern=pattern)

    if '$ref' in schema:
        file, _, pointer = schema['$ref'].partition('#')
        document = file or document
        target = documents[document]
        for key in pointer.lstrip('/').split('/') if pointer else []:
            target = target[key.replace('~1', '/').replace('~0', '~')]
        if not check(value, target, document):
            return False
    types = dict(object=dict, array=list, string=str, integer=int, boolean=bool, null=type(None))
    if 'type' in schema and type(value) is not types[schema['type']]:
        return False
    if 'const' in schema and (type(value) is not type(schema['const']) or value != schema['const']):
        return False
    if 'enum' in schema and value not in schema['enum']:
        return False
    for key, want in [('allOf', lambda n, size: n == size),
                      ('anyOf', lambda n, size: n > 0), ('oneOf', lambda n, size: n == 1)]:
        if key in schema and not want(sum(check(value, s, document) for s in schema[key]), len(schema[key])):
            return False
    if 'not' in schema and check(value, schema['not'], document):
        return False
    if 'if' in schema:
        branch = 'then' if check(value, schema['if'], document) else 'else'
        if not check(value, schema.get(branch, {}), document):
            return False
    if isinstance(value, dict):
        props = schema.get('properties', {})
        if (not set(schema.get('required', ())) <= value.keys() or
                (schema.get('additionalProperties') is False and value.keys() - props.keys())):
            return False
        if 'propertyNames' in schema and any(not check(k, schema['propertyNames'], document) for k in value):
            return False
        if len(value) < schema.get('minProperties', 0):
            return False
        extra = schema.get('additionalProperties')
        if isinstance(extra, dict) and any(not check(value[k], extra, document) for k in value.keys() - props.keys()):
            return False
        if any(not check(v, props[k], document) for k, v in value.items() if k in props):
            return False
    if isinstance(value, list):
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', float('inf')):
            return False
        if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            return False
        if 'items' in schema and any(not check(v, schema['items'], document) for v in value):
            return False
    if isinstance(value, str):
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', float('inf')):
            return False
        if 'pattern' in schema and pattern(schema['pattern'], value) is None:
            return False
    if type(value) is int and value < schema.get('minimum', value):
        return False
    return True


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError('duplicate JSON key')
        out[key] = value
    return out


def decode(raw):
    def constant(value):
        raise ValueError('non-JSON constant')
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=constant)
