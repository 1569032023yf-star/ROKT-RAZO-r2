"""Dashboard-side boundary for a future supported formal city task gateway.

The default installation has no transport. In particular, this module does not
open the production database, start a process, or interpret an HTTP timeout as
a rejection. A transport must be installed through the supported channel.
"""
import uuid

from . import places


class Unavailable(Exception):
    pass


class OutcomeUnknown(Exception):
    pass


def submit(payload, transport=None):
    if type(payload) is not dict or set(payload) != {'request_id', 'place_id'}:
        raise ValueError('invalid city submission')
    request_id, place_id = payload['request_id'], payload['place_id']
    try:
        if type(request_id) is not str or str(uuid.UUID(request_id)) != request_id:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError('invalid request identity') from None
    if type(place_id) is not str or len(place_id) != 7 or not place_id.isascii() or not place_id.isdigit():
        raise ValueError('invalid city identity')
    matches = [p for p in places.load() if p['id'] == place_id]
    if len(matches) != 1:
        raise ValueError('city identity is not unique')
    if transport is None:
        raise Unavailable('正式城市任务入口尚未接通，未提交。')
    try:
        receipt = transport({'request_id': request_id, 'place_id': place_id})
    except Exception as exc:
        raise OutcomeUnknown('提交结果未知；请使用相同请求编号查询，勿重复提交。') from exc
    required = {'request_id', 'place_id', 'task_id', 'state'}
    if (type(receipt) is not dict or set(receipt) != required
            or receipt['request_id'] != request_id or receipt['place_id'] != place_id
            or type(receipt['task_id']) is not str or not receipt['task_id']
            or receipt['state'] != 'accepted'):
        raise OutcomeUnknown('后台回执无法核实；提交结果未知，请勿重复提交。')
    # Accepted means queued, not running. Execution needs separate evidence.
    return dict(receipt, execution_state='unknown')
