"""Dashboard submission boundary: no real gateway or network calls."""
import uuid
import io
import json
from types import SimpleNamespace
import pytest

from local_dashboard_v3_candidate import formal_city_gateway as gateway


def request():
    return {'request_id': str(uuid.uuid4()), 'place_id': '0428380'}


def test_default_denies_goodyear_without_formal_gateway():
    with pytest.raises(gateway.Unavailable):
        gateway.submit(request())


def test_successful_receipt_does_not_claim_search_started():
    payload = request()
    receipt = gateway.submit(payload, lambda incoming: dict(incoming, task_id='test-task', state='accepted'))
    assert receipt['execution_state'] == 'unknown'
    assert receipt['place_id'] == '0428380'


def test_timeout_and_mismatched_receipt_are_unknown_not_retry():
    payload = request()
    calls = []
    def failure(incoming):
        calls.append(incoming)
        raise TimeoutError()
    with pytest.raises(gateway.OutcomeUnknown):
        gateway.submit(payload, failure)
    assert len(calls) == 1
    with pytest.raises(gateway.OutcomeUnknown):
        gateway.submit(payload, lambda incoming: dict(incoming, place_id='0428465', task_id='x', state='accepted'))


@pytest.mark.parametrize('payload', [
    {}, {'request_id': 'not-a-uuid', 'place_id': '0428380'},
    {'request_id': '00000000-0000-0000-0000-000000000000', 'place_id': 'bad'},
    {'request_id': '00000000-0000-0000-0000-000000000000', 'place_id': '0428380', 'start': True},
])
def test_invalid_request_never_reaches_transport(payload):
    called = []
    with pytest.raises(ValueError):
        gateway.submit(payload, lambda value: called.append(value))
    assert not called


def test_dashboard_route_is_session_guarded_and_unavailable_by_default(tmp_path):
    from local_dashboard_v3_candidate.server import Dashboard, handler
    app = Dashboard(tmp_path / 'store', tmp_path / 'unused.db')
    cls = handler(app)
    payload = json.dumps(request()).encode()

    def dispatch(authenticated):
        obj = cls.__new__(cls)
        obj.server = SimpleNamespace(server_address=('127.0.0.1', 8793))
        obj.path = '/api/formal-city-submit'
        obj.headers = {'Host': '127.0.0.1:8793', 'Content-Type': 'application/json',
                       'Content-Length': str(len(payload))}
        if authenticated:
            obj.headers.update({'Cookie': 'dashboard_session=' + app.cookie,
                                'X-Dashboard-Token': app.csrf})
        obj.rfile = io.BytesIO(payload)
        captured = []
        obj.send = lambda status, body, **kwargs: captured.append((status, body))
        obj.do_POST()
        return captured[0]

    assert dispatch(False)[0] == 403
    status, body = dispatch(True)
    assert status == 503
    assert body['accepted'] is False
