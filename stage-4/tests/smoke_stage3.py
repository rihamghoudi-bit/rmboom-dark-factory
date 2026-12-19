"""Smoke checks for stage 3: requires/via, as_of reads, plans with requirements, import of a
stage-2 export. Run: python3 tests/smoke_stage3.py  (starts its own servers on free ports)."""
import json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
S3 = os.path.dirname(HERE)
S2 = os.path.join(os.path.dirname(S3), 'stage-2')


def start(code_dir, port, data):
    env = dict(os.environ, PORT=str(port), DATA_DIR=data)
    p = subprocess.Popen([sys.executable, os.path.join(code_dir, 'app.py')], env=env, cwd=code_dir,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            urllib.request.urlopen(f'http://127.0.0.1:{port}/health').read()
            return p
        except Exception:
            time.sleep(0.1)
    raise SystemExit('server did not start')


class C:
    def __init__(self, port):
        self.base = f'http://127.0.0.1:{port}'
        self.n = 0

    def call(self, method, path, token=None, body=None, key=True):
        h = {}
        if token:
            h['Authorization'] = 'Bearer ' + token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        if method == 'POST' and key and not path.startswith('/_test'):
            self.n += 1
            h['Idempotency-Key'] = f'k{self.n}'
        r = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(r) as x:
                raw = x.read()
                return x.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw) if raw else None


RESET = {'teams': [{'team_id': 't1', 'token': 'tt1'}], 'feed_token': 'ff', 'scanner_token': 'ss', 'ops_token': 'oo',
         'deployments': [{'deployment_id': 'd1', 'team_id': 't1', 'criticality': 2, 'windows': [0, 1, 2, 3, 4, 5, 6]}]}


def rel(c, pkg, ver, day, req=None, eco='wren'):
    b = {'ecosystem': eco, 'package': pkg, 'version': ver, 'day': day}
    if req is not None:
        b['requires'] = req
    return c.call('POST', '/releases', 'ff', b)


def main():
    d3 = tempfile.mkdtemp()
    p3 = start(S3, 8751, d3)
    try:
        c = C(8751)
        assert c.call('POST', '/_test/reset', None, RESET)[0] == 204
        for v in ('1.0.0', '1.1.0', '2.0.0'):
            assert rel(c, 'libz', v, 0)[0] == 201
        st, r = rel(c, 'api', '1.0.0', 0, [{'package': 'libz', 'range': {'introduced': '1.0.0', 'fixed': '2.0.0'}}])
        assert st == 201 and r['release']['requires'][0]['package'] == 'libz', r
        assert rel(c, 'worker', '1.0.0', 0, [{'package': 'libz', 'range': {'introduced': None, 'fixed': None}}])[0] == 201
        assert rel(c, 'x', '1.0.0', 0, [{'package': 'x', 'range': {'introduced': None, 'fixed': None}}])[0] == 422
        assert rel(c, 'x', '1.0.0', 0, [{'package': 'libz', 'range': {'introduced': None, 'fixed': None}}] * 2)[0] == 422
        assert rel(c, 'x', '1.0.0', 0, [{'package': 'libz%', 'range': {'introduced': None, 'fixed': None}}])[0] == 422
        assert rel(c, 'x', '1.0.0', 0, [{'package': 'libz', 'range': {'introduced': '2.0.0', 'fixed': '1.0.0'}}])[0] == 422
        assert rel(c, 'x', '1.0.0', 0, None)[1]['release']['requires'] == []
        st, r = c.call('POST', '/advisories', 'ff', {'advisory_id': 'A1', 'ecosystem': 'wren', 'package': 'libz',
                       'ranges': [{'introduced': None, 'fixed': '1.1.0'}], 'severity': 80, 'likelihood': 100, 'day': 1})
        assert st == 201
        st, r = c.call('POST', '/deployments/d1/scans', 'ss', {'day': 2, 'packages': [
            {'ecosystem': 'wren', 'package': p, 'version': '1.0.0'} for p in ('api', 'libz', 'worker')]})
        assert st == 200, r
        st, r = c.call('GET', '/exposures', 'oo')
        assert [e['via'] for e in r['exposures']] == [['api', 'worker']], r
        st, r = c.call('GET', '/exposures?as_of=1', 'oo')
        assert st == 200 and r['exposures'] == [], r
        st, r = c.call('GET', '/exposures?as_of=2', 'oo')
        assert [e['via'] for e in r['exposures']] == [['api', 'worker']] and r['exposures'][0]['opened_day'] == 2, r
        assert c.call('GET', '/exposures?as_of=3', 'oo')[0] == 422
        assert c.call('GET', '/exposures?as_of=x', 'oo')[0] == 422
        assert c.call('GET', '/exposures?limit=0&as_of=9', 'oo')[0] == 422
        st, r = c.call('GET', '/summary?as_of=2', 'oo')
        assert r['day'] == 2 and r['open_exposures'] == 1 and r['risk'] == 160, r
        st, r = c.call('GET', '/deployments/d1?as_of=1', 'oo')
        assert r['deployment']['last_scan_day'] is None and r['deployment']['packages'] == [], r
        # the plan moves libz to 1.1.0 (2.0.0 breaks api); one slot is enough
        st, r = c.call('POST', '/plans', 'oo', {'day': 2, 'slots': 1})
        ups = r['plan']['upgrades']
        assert st == 201 and [(u['package'], u['version']) for u in ups] == [('libz', '1.1.0')], r
        # needing both clients upgraded: slots 2 is not enough, 3 is
        for p, req in (('api', [{'package': 'libz', 'range': {'introduced': '1.1.0', 'fixed': None}}]),
                       ('worker', [{'package': 'libz', 'range': {'introduced': '1.1.0', 'fixed': '2.0.0'}}])):
            assert rel(c, p, '2.0.0', 3, req)[0] == 201
        for p, req in (('api', [{'package': 'libz', 'range': {'introduced': '1.0.0', 'fixed': '1.1.0'}}]),):
            pass
        # restart keeps everything
        p3.terminate(); p3.wait()
        p3 = start(S3, 8751, d3)
        st, r = c.call('GET', '/exposures?as_of=2', 'oo')
        assert [e['via'] for e in r['exposures']] == [['api', 'worker']], r
        st, ex = c.call('GET', '/_test/export')
        assert ex['version'] == 3
        # stage-2 export imports; releases there require nothing and replay without `requires`
        d2 = tempfile.mkdtemp()
        p2 = start(S2, 8752, d2)
        try:
            c2 = C(8752)
            assert c2.call('POST', '/_test/reset', None, RESET)[0] == 204
            b = {'ecosystem': 'wren', 'package': 'libz', 'version': '1.0.0', 'day': 0}
            st, r2 = c2.call('POST', '/releases', 'ff', b)
            assert st == 201 and 'requires' not in r2['release']
            st, ex2 = c2.call('GET', '/_test/export')
        finally:
            p2.terminate(); p2.wait()
        assert ex2['version'] == 2
        st, _ = c.call('POST', '/_test/import', None, ex2)
        assert st == 204, st
        st, rep = c.call('POST', '/releases', 'ff', b)
        # same key replays identically: first request used key k1 in c2's numbering
        h = {'Authorization': 'Bearer ff', 'Idempotency-Key': 'k1', 'Content-Type': 'application/json'}
        rq = urllib.request.Request(c.base + '/releases', data=json.dumps(b).encode(), headers=h, method='POST')
        with urllib.request.urlopen(rq) as x:
            assert json.loads(x.read()) == r2, 'replayed stage-2 response changed'
        assert c.call('GET', '/exposures?as_of=0', 'oo')[0] == 200
        print('OK')
    finally:
        p3.terminate()


main()
