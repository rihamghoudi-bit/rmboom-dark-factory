"""python3 tests/smoke_v1_import.py <stage-1 app.py> : export from a stage-1 service, import into this one."""
import json, os, subprocess, sys, tempfile, time, urllib.request as u
S1 = sys.argv[1]
S2 = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'app.py')
procs = []
def start(app, port):
    d = tempfile.mkdtemp()
    p = subprocess.Popen([sys.executable, app], env=dict(os.environ, PORT=str(port), DATA_DIR=d), cwd=os.path.dirname(app))
    procs.append(p); time.sleep(1.2)
def r(port, m, path, b=None, t=None, k=None):
    h = {}
    if t: h['Authorization'] = 'Bearer ' + t
    if k: h['Idempotency-Key'] = k
    q = u.Request(f'http://127.0.0.1:{port}' + path, data=None if b is None else json.dumps(b).encode(), method=m, headers=h)
    try:
        x = u.urlopen(q); body = x.read(); return x.status, json.loads(body) if body else None
    except u.HTTPError as e:
        body = e.read(); return e.code, json.loads(body) if body else None
try:
    start(S1, 8321); start(S2, 8322)
    R = {"teams": [{"team_id": "t1", "token": "T"}], "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 1, 2, 3, 4, 5, 6]}], "feed_token": "F", "scanner_token": "S", "ops_token": "O"}
    assert r(8321, 'POST', '/_test/reset', R)[0] == 204
    seen = {}
    def do(path, body, tok, key):
        seen[key] = (path, body, tok, r(8321, 'POST', path, body, tok, key))
    do('/releases', {"package": "libz", "version": "1.0.0", "day": 0}, 'F', 'k1')
    do('/releases', {"package": "libz", "version": "1.2.0", "day": 0}, 'F', 'k2')
    do('/advisories', {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}], "severity": 75, "likelihood": 100, "day": 1}, 'F', 'k3')
    do('/deployments/d1/scans', {"day": 2, "packages": [{"package": "libz", "version": "1.0.0"}]}, 'S', 'k4')
    do('/plans', {"day": 3, "slots": 2}, 'O', 'k5')
    do('/releases', {"package": "libz", "version": "1.2.0", "day": 3}, 'F', 'k6')   # refusal
    exp = r(8321, 'GET', '/_test/export')[1]
    assert exp['version'] == 1
    assert r(8322, 'POST', '/_test/import', exp)[0] == 204, 'import'
    for key, (path, body, tok, first) in seen.items():
        again = r(8322, 'POST', path, body, tok, key)
        assert again == first, (key, again, first)
    st, summ = r(8322, 'GET', '/summary', t='O')
    assert summ['day'] == 3 and summ['open_exposures'] == 1, summ
    st, ex = r(8322, 'GET', '/exposures', t='O')
    assert ex['exposures'][0]['ecosystem'] == 'plain' and ex['exposures'][0]['package'] == 'libz'
    assert r(8322, 'POST', '/yanks', {"package": "libz", "version": "1.2.0", "day": 4}, 'F', 'y1')[0] == 200
    exp2 = r(8322, 'GET', '/_test/export')[1]
    assert exp2['version'] == 2
    assert r(8322, 'POST', '/_test/reset', R)[0] == 204
    assert r(8322, 'POST', '/_test/import', exp2)[0] == 204
    for key, (path, body, tok, first) in seen.items():
        assert r(8322, 'POST', path, body, tok, key) == first, key
    print('OK')
finally:
    for p in procs: p.kill()
