"""Smoke checks for stage 4: amendments, withdrawals, since, late scans, known, acceptances, import of a
stage-3 export. Run: python3 tests/smoke_stage4.py  (starts its own servers on free ports)."""
import json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
S4 = os.path.dirname(HERE)
S3 = os.path.join(os.path.dirname(S4), 'stage-3')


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





def scan(c, day, ver, d='d1'):
    return c.call('POST', f'/deployments/{d}/scans', 'ss', {'day': day, 'packages': [{'package': 'libz', 'version': ver}]})


def adv(c, day=0):
    return c.call('POST', '/advisories', 'ff', {'advisory_id': 'A1', 'package': 'libz', 'severity': 50, 'likelihood': 10,
                                                 'ranges': [{'introduced': None, 'fixed': '1.1.0'}], 'day': day})


def main():
    d3, d4 = tempfile.mkdtemp(), tempfile.mkdtemp()
    p3 = start(S3, 8762, d3)
    p4 = start(S4, 8761, d4)
    try:
        c3, c = C(8762), C(8761)
        assert c3.call('POST', '/_test/reset', None, RESET)[0] == 204
        for v in ('1.0.0', '1.1.0', '1.2.0'):
            assert c3.call('POST', '/releases', 'ff', {'package': 'libz', 'version': v, 'day': 0})[0] == 201
        st, r3 = adv(c3)
        assert st == 201
        assert scan(c3, 3, '1.0.0')[0] == 200
        st, ex = c3.call('GET', '/_test/export')
        assert ex['version'] == 3
        assert c.call('POST', '/_test/import', None, ex)[0] == 204
        # the stage-3 response is repeated exactly
        h = {'Authorization': 'Bearer ff', 'Idempotency-Key': 'k4', 'Content-Type': 'application/json'}
        b = {'advisory_id': 'A1', 'package': 'libz', 'severity': 50, 'likelihood': 10,
             'ranges': [{'introduced': None, 'fixed': '1.1.0'}], 'day': 0}
        rq = urllib.request.Request(c.base + '/advisories', data=json.dumps(b).encode(), headers=h, method='POST')
        with urllib.request.urlopen(rq) as x:
            assert json.loads(x.read()) == r3, 'replayed stage-3 response changed'
        st, a = c.call('GET', '/advisories/A1', 'oo')
        assert a['advisory']['amended_day'] is None and a['advisory']['withdrawn_day'] is None
        c.n = 1000
        # old scans are stale after the import; known below the recorded day is refused
        assert scan(c, 2, '1.0.0')[0] == 409
        assert c.call('GET', '/exposures?as_of=3&known=2', 'oo')[0] == 422
        assert c.call('GET', '/exposures?as_of=3&known=3', 'oo')[0] == 200
        assert c.call('GET', '/exposures?known=3', 'oo')[0] == 422
        st, r = c.call('GET', '/exposures', 'oo')
        assert [(e['opened_day'], e['fix_by'], e['accepted_until']) for e in r['exposures']] == [(3, 93, None)], r
        # new surface
        st, r = c.call('POST', '/advisories/A1/amendments', 'ff', {'day': 5, 'severity': 95})
        assert st == 200 and r['advisory']['amended_day'] == 5 and r['advisory']['severity'] == 95
        assert c.call('POST', '/advisories/A1/amendments', 'ff', {'day': 5})[0] == 422
        st, r = c.call('GET', '/exposures', 'oo')
        assert r['exposures'][0]['fix_by'] == 10, r
        st, r = c.call('GET', '/exposures?as_of=4', 'oo')
        assert r['exposures'][0]['fix_by'] == 93, r
        # a late scan within 14 days rewrites a day; older is stale
        assert scan(c, 20, '1.0.0')[0] == 200
        assert scan(c, 6, '1.1.0')[0] == 200
        assert scan(c, 5, '1.1.0')[0] == 409
        st, r = c.call('GET', '/deployments/d1', 'oo')
        assert r['deployment']['last_scan_day'] == 20 and r['deployment']['packages'][0]['version'] == '1.0.0', r
        st, r = c.call('GET', '/exposures?as_of=6', 'oo')
        assert r['exposures'] == [], r      # the late scan of day 6 closes it from day 6 until the scan of day 20
        st, r = c.call('GET', '/exposures?as_of=20&known=20', 'oo')
        assert len(r['exposures']) == 1 and r['exposures'][0]['opened_day'] == 20, r
        assert c.call('POST', '/advisories/A1/exploited', 'ff', {'day': 20, 'since': 21})[0] == 422
        st, r = c.call('POST', '/advisories/A1/exploited', 'ff', {'day': 20, 'since': 2})
        assert st == 200 and r['advisory']['exploited_day'] == 2
        st, r = c.call('POST', '/acceptances', 'tt1', {'deployment_id': 'd1', 'advisory_id': 'A1', 'until': 40, 'day': 20})
        assert st == 201 and r['acceptance']['from'] == 20, r
        assert c.call('POST', '/acceptances', 'oo', {'deployment_id': 'd1', 'advisory_id': 'nope', 'until': 40, 'day': 20})[0] == 409
        st, r = c.call('GET', '/summary', 'oo')
        assert r['risk'] == 0 and r['overdue'] == 0 and r['open_exposures'] == 1, r
        assert c.call('POST', '/advisories/A1/withdrawal', 'ff', {'day': 21})[0] == 200
        assert c.call('POST', '/advisories/A1/withdrawal', 'ff', {'day': 21})[0] == 409
        assert c.call('GET', '/exposures', 'oo')[1]['exposures'] == []
        # restart keeps everything
        p4.terminate(); p4.wait()
        p4 = start(S4, 8761, d4)
        assert c.call('GET', '/exposures?as_of=20', 'oo')[1]['exposures'][0]['accepted_until'] == 40
        print('OK')
    finally:
        p3.terminate(); p4.terminate()


main()
