"""The obs-postmortem/1 metadata block an investigation carries, and the bounds it checks."""
from decimal import Decimal
import json
import math
import re

from obs.work import activity

HOUR = activity.HOUR_MS
SOURCE = 'obs:postmortem:'
# Revision 2 removes off-task stretches from the clock; the obs-postmortem/1
# block keeps its six fields and carries this value.
METHOD_VERSION = 2
TASK_ID = re.compile(r'[a-z][a-z0-9]{1,7}-[0-9a-f]{6}\Z')
FIELDS = {'source_task_id', 'covered_task_ids', 'activation_cutoff_ms', 'as_of_ms',
          'threshold_hours', 'method_version'}


def hours(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value)) or value <= 0):
        raise ValueError('threshold_hours must be finite and positive')
    return Decimal(str(value)) * HOUR


def _ms(value):
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError('UTC bounds must be integer milliseconds')
    return value


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate metadata key: ' + key)
        result[key] = value
    return result


def metadata(body):
    """Parse exactly one obs-postmortem/1 fence, refusing ambiguous coverage."""
    if not isinstance(body, str) or len(re.findall(r'^```obs-postmortem[^\n]*', body, re.M)) != 1:
        raise ValueError('expected exactly one obs-postmortem/1 metadata block')
    block = re.search(r'^```obs-postmortem/1\n(.*?)\n```[ \t]*$', body, re.M | re.S)
    if not block:
        raise ValueError('expected a closed obs-postmortem/1 metadata block')
    try:
        data = json.loads(block[1], object_pairs_hook=_pairs)
    except (ValueError, TypeError) as exc:
        raise ValueError('invalid metadata JSON') from exc
    if not isinstance(data, dict) or set(data) != FIELDS:
        raise ValueError('metadata requires exactly the six obs-postmortem/1 fields')
    source, ids = data['source_task_id'], data['covered_task_ids']
    if not isinstance(source, str) or not TASK_ID.fullmatch(source):
        raise ValueError('source_task_id must be a canonical task id')
    if (not isinstance(ids, list) or not ids or any(not isinstance(i, str)
            or not TASK_ID.fullmatch(i) for i in ids) or len(set(ids)) != len(ids)
            or source not in ids):
        raise ValueError('covered_task_ids must be unique canonical ids including the source')
    if type(data['method_version']) is not int or data['method_version'] != METHOD_VERSION:
        raise ValueError('unsupported method_version')
    hours(data['threshold_hours'])
    if _ms(data['activation_cutoff_ms']) >= _ms(data['as_of_ms']):
        raise ValueError('activation_cutoff_ms must precede as_of_ms')
    return data
