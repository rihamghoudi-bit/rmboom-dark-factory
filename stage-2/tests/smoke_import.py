"""Stand-alone check: python3 tests/smoke_import.py (starts its own service)."""
import json, os, subprocess, sys, tempfile, time, urllib.request as u
port = 8311
d = tempfile.mkdtemp()
app = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app.py')
p = subprocess.Popen([sys.executable, app], env=dict(os.environ, PORT=str(port), DATA_DIR=d))
time.sleep(1)
def r(m, path, b=None, t=None, k=None, raw=None):
    h = {}
    if t: h['Authorization'] = 'Bearer ' + t
    if k: h['Idempotency-Key'] = k
    data = raw if raw is not None else (None if b is None else json.dumps(b).encode())
    q = u.Request(f'http://127.0.0.1:{port}' + path, data=data, method=m, headers=h)
    try:
        x = u.urlopen(q); body = x.read(); return x.status, json.loads(body) if body else None
    except u.HTTPError as e:
        body = e.read(); return e.code, json.loads(body) if body else None
try:
    R = {"teams": [{"team_id": "t1", "token": "T"}], "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0]}], "feed_token": "F", "scanner_token": "S", "ops_token": "O"}
    assert r('POST', '/_test/reset', R)[0] == 204
    first = r('POST', '/releases', {"package": "a", "version": "1.0.0", "day": 5}, 'F', 'k1')
    assert first[0] == 201
    exp = r('GET', '/_test/export')[1]
    assert r('POST', '/_test/reset', R)[0] == 204
    assert r('GET', '/summary', t='O')[1]['day'] == 0
    assert r('POST', '/_test/import', exp)[0] == 204
    assert r('GET', '/summary', t='O')[1]['day'] == 5
    assert r('POST', '/releases', {"package": "a", "version": "1.0.0", "day": 5}, 'F', 'k1') == first
    assert r('POST', '/releases', {"package": "a", "version": "1.0.0", "day": 5}, 'F', 'k2')[1]['error']['code'] == 'already_released'
    for bad in ({"x": 1}, [], {"format": "exposure-export", "version": 1, "reset": None, "journal": [{"c": "feed"}]}):
        assert r('POST', '/_test/import', bad)[0] == 422
    assert r('POST', '/_test/import', raw=b'not json')[0] == 422
    assert r('GET', '/summary', t='O')[1]['day'] == 5
    for mut in (lambda x: x['deployments'][0].update(deployment_id='bad id!'), lambda x: x['teams'][0].update(team_id='x' * 65),
                lambda x: x['deployments'][0].update(team_id='nope'), lambda x: x['deployments'][0].update(criticality=6),
                lambda x: x['deployments'][0].update(windows=[1, 1]), lambda x: x.update(ops_token='F'),
                lambda x: x['teams'].append(dict(x['teams'][0]))):
        b = json.loads(json.dumps(R)); mut(b)
        assert r('POST', '/_test/reset', b)[0] == 422, b
    assert r('GET', '/summary', t='O')[1]['day'] == 5
    print('OK')
finally:
    p.kill()
