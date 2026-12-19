import bisect, json, os, re, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from versions import order as _order, ECOSYSTEMS
from dashboard import PAGE as DASHBOARD_PAGE
import planner

PKG_RE = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
ID_RE = re.compile(r'[A-Za-z0-9_.:-]{1,64}')
VER_RE = re.compile(r'(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})')
POLICY = os.environ.get('POLICY', '')
VARIANT = os.environ.get('VARIANT', 'look')
NEWLY_W = float(os.environ.get('NEWLY_W', '1'))
LIKE_W = float(os.environ.get('LIKE_W', '0.5'))
URGENT = float(os.environ.get('URGENT', '3'))
GAP = float(os.environ.get('GAP', '0.5'))


class RawJson:
    __slots__ = ('data',)

    def __init__(self, obj):
        self.data = json.dumps(obj).encode()


class Html:
    __slots__ = ('data',)

    def __init__(self, text):
        self.data = text.encode('utf-8')


def strip_eco(x):
    """A stage-2 response as a stage-1 service wrote it (no ecosystem anywhere)."""
    if isinstance(x, dict):
        return {k: strip_eco(v) for k, v in x.items() if k not in ('ecosystem', 'requires')}
    if isinstance(x, list):
        return [strip_eco(v) for v in x]
    return x


def strip_req(x):
    """A stage-3 response as a stage-2 service wrote it (no `requires`)."""
    if isinstance(x, dict):
        return {k: strip_req(v) for k, v in x.items() if k != 'requires'}
    if isinstance(x, list):
        return [strip_req(v) for v in x]
    return x


class Err(Exception):
    def __init__(self, status, code, msg=''):
        self.status, self.code, self.msg = status, code, msg or code


def V(msg='invalid'):
    return Err(422, 'validation_failed', msg)


def isint(x):
    return isinstance(x, int) and not isinstance(x, bool)


def parse_ver(eco, s):
    """Sort key of version text `s` in ecosystem `eco`, or 422."""
    if not isinstance(s, str):
        raise V('version')
    try:
        return _order(eco, s)
    except ValueError:
        raise V('version')


def veco(b):
    """The ecosystem a body names (default plain), or 422."""
    e = b.get('ecosystem', 'plain')
    if not isinstance(e, str) or e not in ECOSYSTEMS:
        raise V('ecosystem')
    return e


def vstr_pkg(s):
    if not isinstance(s, str) or not PKG_RE.fullmatch(s):
        raise V('package')
    return s


def vid(s):
    if not isinstance(s, str) or not ID_RE.fullmatch(s):
        raise V('id')
    return s


def vday(x):
    if not isint(x) or x < 0:
        raise V('day')
    return x


def exact(body, required, optional=()):
    if not isinstance(body, dict):
        raise V('body')
    for k in body:
        if k not in required and k not in optional:
            raise V('unknown field ' + str(k))
    for k in required:
        if k not in body:
            raise V('missing ' + k)


def vwindows(w):
    if not isinstance(w, list) or not w or any(not isint(x) or not 0 <= x <= 6 for x in w) or len(set(w)) != len(w):
        raise V('windows')
    return list(w)


def vcrit(c):
    if not isint(c) or not 1 <= c <= 5:
        raise V('criticality')
    return c


def in_ranges(rngs, v):
    for lo, hi in rngs:
        if (lo is None or v >= lo) and (hi is None or v < hi):
            return True
    return False


def fixdays(sev):
    return 7 if sev >= 90 else 30 if sev >= 70 else 90 if sev >= 40 else 180


class State:
    def __init__(self, reset=None):
        self.reset_body = reset
        self.teams = {}
        self.tok = {}        # token -> caller
        self.tok_of = {}     # caller -> token
        self.ever = set()
        self.deps = {}
        self.releases = {}   # (eco, pkg) -> {order: (text, day)}
        self.rel_sorted = {}  # (eco, pkg) -> sorted list of (order, text)
        self.yanked = {}     # (eco, pkg) -> set of orders
        self.freezes = {}    # deployment -> [(from, until)]
        self.advs = {}
        self.adv_by_pkg = {}
        self.exps = {}       # (dep, adv) -> dict(opened, fix_by)
        self.exp_by_dep = {}  # dep -> set of adv ids
        self.plans = {}
        self.highest = 0
        self.idem = {}
        self.sorted_keys = None
        self._base = {}
        self.cache = {}
        self.contain = {}   # pkg -> {vstr: frozenset(aids)}
        self.candcache = {}
        self.wver = 0       # bumped by what changes the closing versions: releases, yanks, advisories
        self.reqs = {}      # (key, order) -> tuple of (required key, lo, hi)
        self.hist = {}      # did -> [(day, criticality, windows, last_scan_day, packages, viah)]
        self.histd = {}     # did -> [day of each hist entry]
        self.eps = {}       # did -> {aid: [[opened, closed|None], ...]}
        self.snaps = {}      # day -> (rows at the end of that day, first day with other rows)
        self.snapkeys = []
        self.pcache = {}     # responses to reads of days before the highest (final)
        self.floor = 0      # as_of below this is refused (history before an import of an older export)
        if reset:
            for t in reset['teams']:
                self.teams[t['team_id']] = True
                self._settok('team:' + t['team_id'], t['token'])
            self._settok('feed', reset['feed_token'])
            self._settok('scanner', reset['scanner_token'])
            self._settok('ops', reset['ops_token'])
            for d in reset['deployments']:
                self.deps[d['deployment_id']] = dict(team_id=d['team_id'], criticality=d['criticality'],
                                                     windows=list(d['windows']), packages={}, last_scan_day=None,
                                                     viah=[None])
                self.snap(d['deployment_id'], -1)

    def snap(self, did, day):
        """Remember what the deployment looks like at the end of `day` (latest state of the day wins)."""
        d = self.deps[did]
        ent = (day, d['criticality'], tuple(d['windows']), d['last_scan_day'], d['packages'], d['viah'])
        h = self.hist.setdefault(did, [])
        hd = self.histd.setdefault(did, [])
        if hd and hd[-1] == day:
            h[-1] = ent
        else:
            h.append(ent)
            hd.append(day)

    def at(self, did, day):
        hd = self.histd[did]
        return self.hist[did][bisect.bisect_right(hd, day) - 1]

    def via_map(self, packages, viah):
        """{key: [top-level package names]} for the packages a deployment runs (computed once per scan)."""
        v = viah[0]
        if v is None:
            reqs = self.reqs
            edges = {}
            required = set()
            for k, (vs, vt) in packages.items():
                es = [r[0] for r in reqs.get((k, vt), ()) if r[0] in packages]
                edges[k] = es
                required.update(es)
            v = {k: set() for k in packages}
            for top in sorted(set(packages) - required):
                seen, stack = set(), [top]
                while stack:
                    k = stack.pop()
                    if k not in seen:
                        seen.add(k)
                        v[k].add(top[1])
                        stack.extend(edges[k])
            v = {k: sorted(n) for k, n in v.items()}
            viah[0] = v
        return v

    def _settok(self, caller, token):
        old = self.tok_of.get(caller)
        if old is not None:
            self.tok.pop(old, None)
        self.tok[token] = caller
        self.tok_of[caller] = token
        self.ever.add(token)

    # ---- records
    def dep_rec(self, did):
        d = self.deps[did]
        return {'deployment_id': did, 'team_id': d['team_id'], 'criticality': d['criticality'],
                'windows': list(d['windows']),
                'packages': [{'ecosystem': p[0], 'package': p[1], 'version': d['packages'][p][0]}
                             for p in sorted(d['packages'])],
                'last_scan_day': d['last_scan_day']}

    def dep_rec_at(self, did, day):
        d = self.deps[did]
        _, crit, wins, lsd, pk, _ = self.at(did, day)
        return {'deployment_id': did, 'team_id': d['team_id'], 'criticality': crit,
                'windows': list(wins),
                'packages': [{'ecosystem': p[0], 'package': p[1], 'version': pk[p][0]} for p in sorted(pk)],
                'last_scan_day': lsd}

    def adv_rec(self, aid):
        a = self.advs[aid]
        return {'advisory_id': aid, 'ecosystem': a['package'][0], 'package': a['package'][1], 'ranges': a['ranges_raw'], 'severity': a['severity'],
                'likelihood': a['likelihood'], 'published_day': a['published_day'], 'exploited_day': a['exploited_day']}

    def exp_rec(self, key):
        did, aid = key
        e = self.exps[key]
        a = self.advs[aid]
        return {'deployment_id': did, 'advisory_id': aid, 'ecosystem': a['package'][0], 'package': a['package'][1],
                'version': self.deps[did]['packages'][a['package']][0], 'opened_day': e['opened'],
                'fix_by': e['fix_by'], 'exploited': a['exploited_day'] is not None,
                'overdue': self.highest > e['fix_by'],
                'via': self.via_map(self.deps[did]['packages'], self.deps[did]['viah'])[a['package']]}

    def rows_end_of(self, as_of):
        """All exposures open at the end of `as_of`, sorted by deployment then advisory, as tuples
        (did, aid, criticality, fix_by, exploited, opened, version, via)."""
        out = []
        advs = self.advs
        for d in sorted(self.eps):
            em = self.eps[d]
            if not em:
                continue
            ent = self.at(d, as_of)
            pk = ent[4]
            via = None
            for aid in sorted(em):
                eps = em[aid]
                opened = None
                for i in range(len(eps) - 1, -1, -1):
                    o, c = eps[i]
                    if o <= as_of and (c is None or c > as_of):
                        opened = o
                        break
                if opened is None:
                    continue
                a = advs[aid]
                key = a['package']
                if via is None:
                    via = self.via_map(pk, ent[5])
                ed = a['exploited_day']
                out.append((d, aid, ent[1], opened + fixdays(a['severity']), ed is not None and ed <= as_of,
                            opened, pk[key][0], via[key]))
        return out

    def keep_snapshot(self, day, rows, nxt):
        if day not in self.snaps:
            bisect.insort(self.snapkeys, day)
        self.snaps[day] = (rows, nxt)

    def past_rows(self, as_of, team=None, did=None, eco=None):
        ck = ('past', as_of, team, did, eco)
        hit = self.cache.get(ck)
        if hit is not None:
            return hit
        rows = None
        if as_of < self.highest:
            i = bisect.bisect_right(self.snapkeys, as_of) - 1
            if i >= 0:
                r, nxt = self.snaps[self.snapkeys[i]]
                if as_of < nxt:
                    rows = r
            if rows is None:
                rows = self.rows_end_of(as_of)
                self.keep_snapshot(as_of, rows, as_of + 1)
        else:
            rows = self.rows_end_of(as_of)
        if team is not None or did is not None or eco is not None:
            deps = self.deps
            advs = self.advs
            rows = [r for r in rows if (did is None or r[0] == did)
                    and (team is None or deps[r[0]]['team_id'] == team)
                    and (eco is None or advs[r[1]]['package'][0] == eco)]
        self.cache[ck] = rows
        return rows

    def past_row(self, r, as_of):
        a = self.advs[r[1]]
        return {'deployment_id': r[0], 'advisory_id': r[1], 'ecosystem': a['package'][0],
                'package': a['package'][1], 'version': r[6], 'opened_day': r[5],
                'fix_by': r[3], 'exploited': r[4], 'overdue': as_of > r[3], 'via': r[7]}

    def weight(self, did, aid, d, fix_by):
        a = self.advs[aid]
        w = self.deps[did]['criticality'] * a['severity']
        if a['exploited_day'] is not None and a['exploited_day'] <= d:
            w *= 10
        if d > fix_by:
            w *= 5
        return w

    # ---- exposure maintenance
    def holding(self, did):
        out = set()
        pk = self.deps[did]['packages']
        for p, (_, vt) in pk.items():
            for aid in self.adv_by_pkg.get(p, ()):
                if in_ranges(self.advs[aid]['ranges'], vt):
                    out.add(aid)
        return out

    def refresh_dep(self, did, day):
        self.sorted_keys = None
        now = self.holding(did)
        cur = self.exp_by_dep.setdefault(did, set())
        for aid in list(cur):
            if aid not in now:
                cur.discard(aid)
                del self.exps[(did, aid)]
                self.eps[did][aid][-1][1] = day
        for aid in now:
            if aid not in cur:
                cur.add(aid)
                self.exps[(did, aid)] = {'opened': day, 'fix_by': day + fixdays(self.advs[aid]['severity'])}
                self.eps.setdefault(did, {}).setdefault(aid, []).append([day, None])

    def rweight(self, did, aid, d, fix_by):
        a = self.advs[aid]
        w = self.deps[did]['criticality'] * a['severity']
        if a['exploited_day'] is not None and a['exploited_day'] <= d:
            w *= 10
        else:
            w *= 1 + 9 * a['likelihood'] / 1000.0 * LIKE_W
        if d > fix_by:
            w *= 5
        elif d + 7 > fix_by:
            w *= URGENT
        return w

    def day_base(self, day):
        b = {}
        for a, av in self.advs.items():
            w = av['severity']
            if av['exploited_day'] is not None and av['exploited_day'] <= day:
                w *= 10
            b[a] = w
        return b

    def contain_map(self, key):
        m = self.contain.get(key)
        if m is None:
            m = {}
            advs = self.adv_by_pkg.get(key, ())
            for vt, vs in self.rel_sorted.get(key, ()):
                m[vt] = frozenset(a for a in advs if in_ranges(self.advs[a]['ranges'], vt))
            self.contain[key] = m
        return m

    def frozen(self, did, day):
        for lo, hi in self.freezes.get(did, ()):
            if lo <= day <= hi:
                return True
        return False

    def next_gap(self, did, day):
        """Days from `day` to the deployment's next unfrozen window day (capped at 14)."""
        wins = self.deps[did]['windows']
        for k in range(1, 15):
            d2 = day + k
            if d2 % 7 in wins and not self.frozen(did, d2):
                return k
        return 14

    def dep_candidates(self, did):
        """{key: (opens, vers)} for the deployment: running packages with an open exposure that
        some released, unyanked, newer version closes. Kept until the deployment is scanned or a
        release, yank or advisory changes the world."""
        d = self.deps[did]
        ck = self.candcache.get(did)
        if ck is not None and ck[0] == self.wver and ck[1] == d.get('ver', 0):
            return ck[2]
        res = {}
        open_ids = self.exp_by_dep.get(did)
        if open_ids:
            bypkg = {}
            for aid in open_ids:
                bypkg.setdefault(self.advs[aid]['package'], []).append(aid)
            for key in sorted(bypkg):
                cur = d['packages'][key][1]
                opens = bypkg[key]
                cmap = self.contain_map(key)
                gone = self.yanked.get(key, ())
                vers = []
                lst = self.rel_sorted.get(key, ())
                for i in range(bisect.bisect_right(lst, (cur, '\U0010ffff')), len(lst)):
                    vt, vs = lst[i]
                    if vt in gone:
                        continue
                    if not cmap[vt].issuperset(opens):
                        vers.append((vt, vs))
                if vers:
                    res[key] = (opens, vers)
        self.candcache[did] = (self.wver, d.get('ver', 0), res)
        return res

    def candidates(self, day):
        """{(did, key): (opens, [(order, text)])} for every deployment the plan may touch today:
        in its windows and not frozen."""
        out = {}
        for did in sorted(self.deps):
            d = self.deps[did]
            if day % 7 not in d['windows'] or self.frozen(did, day):
                continue
            for key, v in self.dep_candidates(did).items():
                out[(did, key)] = v
        return out

    def make_plan(self, day, slots):
        return planner.make_plan(self, day, slots)


# ---------------- persistence
class Store:
    def __init__(self, d):
        try:
            os.makedirs(d, exist_ok=True)
            test = os.path.join(d, '.w')
            open(test, 'w').close()
        except OSError:
            d = os.path.join(os.getcwd(), 'data')
            os.makedirs(d, exist_ok=True)
        self.dir = d
        self.path = os.path.join(d, 'journal.log')
        self.fd = None

    def load(self):
        if not os.path.exists(self.path):
            return None, []
        reset, entries = None, []
        good = 0
        with open(self.path, 'rb') as f:
            data = f.read()
        pos = 0
        first = True
        while pos < len(data):
            nl = data.find(b'\n', pos)
            if nl < 0:
                break
            try:
                obj = json.loads(data[pos:nl])
            except Exception:
                break
            if first:
                reset = obj.get('reset')
                first = False
            else:
                entries.append(obj)
            pos = nl + 1
            good = pos
        if good < len(data):
            with open(self.path, 'r+b') as f:
                f.truncate(good)
                os.fsync(f.fileno())
        self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        return reset, entries

    def rewrite(self, reset, entries):
        tmp = self.path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write((json.dumps({'reset': reset}) + '\n').encode())
            for e in entries:
                f.write((json.dumps(e) + '\n').encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        dfd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
        if self.fd is not None:
            os.close(self.fd)
        self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)

    def write_batch(self, data):
        import time
        t0 = time.time()
        while data:
            n = os.write(self.fd, data)
            data = data[n:]
        os.fdatasync(self.fd)
        if time.time() - t0 > 0.2 and os.environ.get('SLOWLOG'):
            print('SLOW fdatasync', round(time.time() - t0, 3), file=sys.stderr, flush=True)

    def append(self, entry):
        import time
        t0 = time.time()
        os.write(self.fd, (json.dumps(entry) + '\n').encode())
        os.fdatasync(self.fd)
        if time.time() - t0 > 0.2 and os.environ.get('SLOWLOG'):
            print('SLOW fdatasync', round(time.time() - t0, 3), file=sys.stderr, flush=True)


# ---------------- routes
ROUTES = [
    ('POST', re.compile(r'/tokens'), {'ops'}, 'tokens'),
    ('POST', re.compile(r'/releases'), {'feed'}, 'releases'),
    ('POST', re.compile(r'/advisories'), {'feed'}, 'advisories'),
    ('POST', re.compile(r'/advisories/([^/]+)/exploited'), {'feed'}, 'exploited'),
    ('GET', re.compile(r'/advisories/([^/]+)'), {'ops'}, 'get_adv'),
    ('POST', re.compile(r'/deployments/([^/]+)/scans'), {'scanner'}, 'scans'),
    ('POST', re.compile(r'/deployments/([^/]+)/changes'), {'ops'}, 'changes'),
    ('GET', re.compile(r'/deployments/([^/]+)'), {'ops', 'team'}, 'get_dep'),
    ('GET', re.compile(r'/exposures'), {'ops', 'team'}, 'exposures'),
    ('POST', re.compile(r'/plans'), {'ops'}, 'plans'),
    ('POST', re.compile(r'/yanks'), {'feed'}, 'yanks'),
    ('POST', re.compile(r'/freezes'), {'ops', 'team'}, 'freezes'),
    ('GET', re.compile(r'/summary'), {'ops'}, 'summary'),
]


def canon(x):
    return json.dumps(x, sort_keys=True, separators=(',', ':'))


def validate_reset(b):
    exact(b, ['teams', 'deployments', 'feed_token', 'scanner_token', 'ops_token'])
    if not isinstance(b['teams'], list) or not isinstance(b['deployments'], list):
        raise V()
    toks = set()

    def tk(t):
        if not isinstance(t, str) or not t or t in toks:
            raise V('token')
        toks.add(t)
    tids = set()
    for t in b['teams']:
        exact(t, ['team_id', 'token'])
        if not isinstance(t['team_id'], str) or not ID_RE.fullmatch(t['team_id']) or t['team_id'] in tids:
            raise V('team_id')
        tids.add(t['team_id'])
        tk(t['token'])
    for k in ('feed_token', 'scanner_token', 'ops_token'):
        tk(b[k])
    dids = set()
    for d in b['deployments']:
        exact(d, ['deployment_id', 'team_id', 'criticality', 'windows'])
        if not isinstance(d['deployment_id'], str) or not ID_RE.fullmatch(d['deployment_id']) or d['deployment_id'] in dids:
            raise V('deployment_id')
        dids.add(d['deployment_id'])
        if d['team_id'] not in tids if isinstance(d['team_id'], str) else True:
            raise V('team_id')
        vcrit(d['criticality'])
        vwindows(d['windows'])


class Service:
    def __init__(self):
        self.lock = threading.Lock()
        self.replay_result = None
        self.compat = 0
        self.importing = False
        self.pastlock = threading.Lock()
        self.cv = threading.Condition()
        self.iolock = threading.Lock()
        self.pending = []
        self.seq = 0
        self.durable = 0
        self.store = Store(os.environ.get('DATA_DIR', '/data'))
        reset, entries = self.store.load()
        self.entries = entries
        self.st = State(reset)
        self.replaying = True
        for e in entries:
            self.run_entry(self.st, e)
        self.replaying = False
        if self.store.fd is None:
            self.store.rewrite(None, [])
        threading.Thread(target=self.committer, daemon=True).start()

    def committer(self):
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
                batch, self.pending = self.pending, []
                upto = self.seq
            with self.iolock:
                self.store.write_batch(b''.join(batch))
            with self.cv:
                if upto > self.durable:
                    self.durable = upto
                self.cv.notify_all()

    def enqueue(self, entry):
        with self.cv:
            self.pending.append((json.dumps(entry) + '\n').encode())
            self.seq += 1
            self.cv.notify_all()

    def wait_durable(self, need):
        with self.cv:
            while self.durable < need:
                self.cv.wait()

    def discard_pending(self):
        with self.cv:
            self.pending = []
            self.durable = self.seq
            self.cv.notify_all()

    # replay one journal entry on a state, returns status
    def run_entry(self, st, e):
        self.replay_result = e.get('r')
        self.compat = 1 if e.get('v1') else 2 if e.get('v2') else 0
        try:
            res = self.pipeline(st, e['c'], e['m'], e['p'], {}, e['b'], e['k'])
        finally:
            self.replay_result = None
            self.compat = 0
        if e.get('v1') or e.get('v2'):
            st.floor = st.highest      # the history before an older export is not known
        return res[0][0]

    def reset(self, body):
        validate_reset(body)
        self.st = State(body)
        self.entries = []
        with self.iolock:
            self.discard_pending()
            self.store.rewrite(body, [])

    def export(self):
        return {'format': 'exposure-export', 'version': 3, 'reset': self.st.reset_body, 'journal': self.entries}

    def do_import(self, doc):
        if not isinstance(doc, dict) or doc.get('format') != 'exposure-export' or doc.get('version') not in (1, 2, 3) \
                or set(doc) != {'format', 'version', 'reset', 'journal'} or not isinstance(doc['journal'], list):
            raise V('import')
        try:
            if doc['reset'] is not None:
                validate_reset(doc['reset'])
            self.importing = True
            st = State(doc['reset'])
            base = {'c', 'm', 'p', 'b', 'k', 's'}
            legacy = {1: 'v1', 2: 'v2'}.get(doc['version'])
            journal = []
            for e in doc['journal']:
                if not isinstance(e, dict) or not base <= set(e) or not set(e) <= base | {'r', 'v1', 'v2'}:
                    raise V()
                if legacy:
                    e = dict({k: v for k, v in e.items() if k not in ('v1', 'v2')}, **{legacy: True})
                if self.run_entry(st, e) != e['s']:
                    raise V()
                journal.append(e)
        except Err:
            raise V('import')
        except Exception:
            raise V('import')
        finally:
            self.importing = False
        self.st = st
        self.entries = journal
        with self.iolock:
            self.discard_pending()
            self.store.rewrite(doc['reset'], self.entries)

    # ---- request pipeline (after auth)
    def pipeline(self, st, caller, method, path, query, body, key):
        """returns (status, payload, journal_flag)"""
        route = None
        for m, rx, roles, name in ROUTES:
            if m == method:
                mm = rx.fullmatch(path)
                if mm:
                    route = (name, mm.groups())
                    break
        name, ids = route
        # path ids
        if name in ('get_adv', 'exploited'):
            if ids[0] not in st.advs:
                raise Err(404, 'not_found')
        elif name in ('scans', 'changes', 'get_dep'):
            did = ids[0]
            if did not in st.deps or (caller.startswith('team:') and st.deps[did]['team_id'] != caller[5:]):
                raise Err(404, 'not_found')
        if method == 'GET':
            return getattr(self, 'h_' + name)(st, caller, ids, query), False
        # body validation
        nb = getattr(self, 'v_' + name)(body)
        # idempotency
        fp = canon([path, body])
        rk = (caller, key)
        if rk in st.idem:
            p, status, resp = st.idem[rk]
            if p != fp:
                raise Err(409, 'idempotency_key_reuse')
            return (status, resp), False
        try:
            if nb['day'] < st.highest:
                raise Err(409, 'stale_time')
            pre = None
            if nb['day'] > st.highest and not self.replaying and not self.importing \
                    and st.highest not in st.snaps:
                pre = (st.highest, st.rows_end_of(st.highest))     # the end of the day that is closing
            out = getattr(self, 'h_' + name)(st, caller, ids, nb)
            status, resp = out
            if pre is not None:
                st.keep_snapshot(pre[0], pre[1], nb['day'])
            st.highest = nb['day']
            st.cache = {}
        except Err as e:
            status, resp = e.status, {'error': {'code': e.code, 'message': e.msg}}
        if self.compat == 1:
            resp = strip_eco(resp)
        elif self.compat == 2:
            resp = strip_req(resp)
        st.idem[rk] = (fp, status, resp)
        return (status, resp), True

    # ---- validators
    def v_tokens(self, b):
        if not isinstance(b, dict):
            raise V()
        if ('role' in b) == ('team_id' in b):
            raise V()
        exact(b, ['token', 'day'], ['role', 'team_id'])
        vday(b['day'])
        if not isinstance(b['token'], str) or not b['token']:
            raise V('token')
        if 'role' in b and b['role'] not in ('feed', 'scanner'):
            raise V('role')
        if 'team_id' in b and not isinstance(b['team_id'], str):
            raise V('team_id')
        return b

    def v_releases(self, b):
        exact(b, ['package', 'version', 'day'], ['ecosystem', 'requires'])
        eco = veco(b)
        vstr_pkg(b['package'])
        parse_ver(eco, b['version'])
        vday(b['day'])
        if 'requires' in b:
            r = b['requires']
            if not isinstance(r, list) or len(r) > 10:
                raise V('requires')
            seen = set()
            for x in r:
                exact(x, ['package', 'range'])
                vstr_pkg(x['package'])
                if x['package'] == b['package'] or x['package'] in seen:
                    raise V('requires package')
                seen.add(x['package'])
                g = x['range']
                exact(g, ['introduced', 'fixed'])
                lo = None if g['introduced'] is None else parse_ver(eco, g['introduced'])
                hi = None if g['fixed'] is None else parse_ver(eco, g['fixed'])
                if lo is not None and hi is not None and not lo < hi:
                    raise V('range order')
        return b

    def v_yanks(self, b):
        exact(b, ['package', 'version', 'day'], ['ecosystem'])
        return self.v_releases(b)

    def v_freezes(self, b):
        exact(b, ['deployment_id', 'from', 'until', 'day'])
        if not isinstance(b['deployment_id'], str):
            raise V('deployment_id')
        vday(b['day'])
        vday(b['from'])
        vday(b['until'])
        if b['from'] < b['day'] or b['until'] < b['from']:
            raise V('freeze days')
        return b

    def v_advisories(self, b):
        exact(b, ['advisory_id', 'package', 'ranges', 'severity', 'likelihood', 'day'], ['ecosystem'])
        eco = veco(b)
        vid(b['advisory_id'])
        vstr_pkg(b['package'])
        r = b['ranges']
        if not isinstance(r, list) or not 1 <= len(r) <= 10:
            raise V('ranges')
        for x in r:
            exact(x, ['introduced', 'fixed'])
            lo = None if x['introduced'] is None else parse_ver(eco, x['introduced'])
            hi = None if x['fixed'] is None else parse_ver(eco, x['fixed'])
            if lo is not None and hi is not None and not lo < hi:
                raise V('range order')
        if not isint(b['severity']) or not 0 <= b['severity'] <= 100:
            raise V('severity')
        if not isint(b['likelihood']) or not 0 <= b['likelihood'] <= 1000:
            raise V('likelihood')
        vday(b['day'])
        return b

    def v_exploited(self, b):
        exact(b, ['day'])
        vday(b['day'])
        return b

    def v_scans(self, b):
        exact(b, ['day', 'packages'])
        vday(b['day'])
        if not isinstance(b['packages'], list):
            raise V('packages')
        seen = set()
        for p in b['packages']:
            exact(p, ['package', 'version'], ['ecosystem'])
            eco = veco(p)
            vstr_pkg(p['package'])
            parse_ver(eco, p['version'])
            if (eco, p['package']) in seen:
                raise V('duplicate package')
            seen.add((eco, p['package']))
        return b

    def v_changes(self, b):
        exact(b, ['day'], ['criticality', 'windows'])
        vday(b['day'])
        if 'criticality' not in b and 'windows' not in b:
            raise V('nothing to change')
        if 'criticality' in b:
            vcrit(b['criticality'])
        if 'windows' in b:
            vwindows(b['windows'])
        return b

    def v_plans(self, b):
        exact(b, ['day', 'slots'])
        vday(b['day'])
        if not isint(b['slots']) or not 0 <= b['slots'] <= 1000:
            raise V('slots')
        return b

    # ---- handlers
    def h_tokens(self, st, caller, ids, b):
        if 'team_id' in b:
            if b['team_id'] not in st.teams:
                raise Err(404, 'not_found')
            target = 'team:' + b['team_id']
            out = {'team_id': b['team_id'], 'day': b['day']}
        else:
            target = b['role']
            out = {'role': b['role'], 'day': b['day']}
        if b['token'] in st.ever:
            raise Err(409, 'token_taken')
        st._settok(target, b['token'])
        return 200, {'token': out}

    def h_releases(self, st, caller, ids, b):
        eco = b.get('ecosystem', 'plain')
        key = (eco, b['package'])
        o = _order(eco, b['version'])
        if o in st.releases.get(key, {}):
            raise Err(409, 'already_released')
        st.releases.setdefault(key, {})[o] = (b['version'], b['day'])
        lst = st.rel_sorted.setdefault(key, [])
        lst.append((o, b['version']))
        lst.sort()
        st.contain.pop(key, None)
        st.wver += 1
        req = b.get('requires') or []
        if req:
            st.reqs[(key, o)] = tuple(
                ((eco, x['package']), None if x['range']['introduced'] is None else _order(eco, x['range']['introduced']),
                 None if x['range']['fixed'] is None else _order(eco, x['range']['fixed'])) for x in req)
        return 201, {'release': {'ecosystem': eco, 'package': b['package'], 'version': b['version'], 'day': b['day'],
                                 'requires': [{'package': x['package'], 'range': {'introduced': x['range']['introduced'],
                                                                                  'fixed': x['range']['fixed']}} for x in req]}}

    def h_yanks(self, st, caller, ids, b):
        eco = b.get('ecosystem', 'plain')
        key = (eco, b['package'])
        o = _order(eco, b['version'])
        rel = st.releases.get(key, {}).get(o)
        if rel is None:
            raise Err(409, 'unknown_release')
        if o in st.yanked.get(key, ()):
            raise Err(409, 'already_yanked')
        st.yanked.setdefault(key, set()).add(o)
        st.wver += 1
        return 200, {'yank': {'ecosystem': eco, 'package': b['package'], 'version': rel[0], 'day': b['day']}}

    def h_freezes(self, st, caller, ids, b):
        did = b['deployment_id']
        d = st.deps.get(did)
        if d is None or (caller.startswith('team:') and d['team_id'] != caller[5:]):
            raise Err(404, 'not_found')
        st.freezes.setdefault(did, []).append((b['from'], b['until']))
        return 201, {'freeze': {'deployment_id': did, 'from': b['from'], 'until': b['until'], 'day': b['day']}}

    def h_advisories(self, st, caller, ids, b):
        aid = b['advisory_id']
        if aid in st.advs:
            raise Err(409, 'already_exists')
        eco = b.get('ecosystem', 'plain')
        key = (eco, b['package'])
        rng = [(None if r['introduced'] is None else _order(eco, r['introduced']),
                None if r['fixed'] is None else _order(eco, r['fixed'])) for r in b['ranges']]
        st.advs[aid] = {'package': key, 'ranges': rng, 'ranges_raw': [dict(r) for r in b['ranges']],
                        'severity': b['severity'], 'likelihood': b['likelihood'],
                        'published_day': b['day'], 'exploited_day': None}
        st.adv_by_pkg.setdefault(key, []).append(aid)
        st.wver += 1
        st.contain.pop(key, None)
        st.sorted_keys = None
        for did, d in st.deps.items():
            v = d['packages'].get(key)
            if v is not None and in_ranges(rng, v[1]):
                st.exp_by_dep.setdefault(did, set()).add(aid)
                st.exps[(did, aid)] = {'opened': b['day'], 'fix_by': b['day'] + fixdays(b['severity'])}
                st.eps.setdefault(did, {}).setdefault(aid, []).append([b['day'], None])
        return 201, {'advisory': st.adv_rec(aid)}

    def h_exploited(self, st, caller, ids, b):
        a = st.advs[ids[0]]
        if a['exploited_day'] is not None:
            raise Err(409, 'already_exploited')
        a['exploited_day'] = b['day']
        return 200, {'advisory': st.adv_rec(ids[0])}

    def h_get_adv(self, st, caller, ids, q):
        return 200, {'advisory': st.adv_rec(ids[0])}

    def h_scans(self, st, caller, ids, b):
        did = ids[0]
        pk = {}
        for p in b['packages']:
            eco = p.get('ecosystem', 'plain')
            o = _order(eco, p['version'])
            if o not in st.releases.get((eco, p['package']), {}):
                raise Err(409, 'unknown_release')
            pk[(eco, p['package'])] = (p['version'], o)
        d = st.deps[did]
        d['packages'] = pk
        d['viah'] = [None]
        d['ver'] = d.get('ver', 0) + 1
        d['last_scan_day'] = b['day']
        st.refresh_dep(did, b['day'])
        st.snap(did, b['day'])
        return 200, {'deployment': st.dep_rec(did)}

    def h_changes(self, st, caller, ids, b):
        d = st.deps[ids[0]]
        if 'criticality' in b:
            d['criticality'] = b['criticality']
        if 'windows' in b:
            d['windows'] = list(b['windows'])
        st.snap(ids[0], b['day'])
        return 200, {'deployment': st.dep_rec(ids[0])}

    def as_of_arg(self, st, q):
        if 'as_of' not in q:
            return None
        s = q['as_of']
        if not re.fullmatch(r'[0-9]{1,9}', s):
            raise V('as_of')
        v = int(s)
        if v > st.highest or v < st.floor:
            raise V('as_of')
        return v

    def h_get_dep(self, st, caller, ids, q):
        ck = ('dep', ids[0], q.get('as_of'))
        c = st.cache.get(ck) or st.pcache.get(ck)
        if c is None:
            a = self.as_of_arg(st, q)
            rec = st.dep_rec(ids[0]) if a is None else st.dep_rec_at(ids[0], a)
            c = (200, RawJson({'deployment': rec}))
            self.remember(st, ck, c, a)
        return c

    def remember(self, st, ck, c, a):
        if a is not None and a < st.highest:
            if len(st.pcache) > 600:
                st.pcache.pop(next(iter(st.pcache)))
            st.pcache[ck] = c
        else:
            st.cache[ck] = c

    def h_plans(self, st, caller, ids, b):
        if b['day'] in st.plans:
            raise Err(409, 'already_planned')
        rr = self.replay_result
        if rr is not None:       # replaying a journal entry: the plan was already computed
            st.plans[b['day']] = True
            return 201, rr
        ups = st.make_plan(b['day'], b['slots'])
        st.plans[b['day']] = True
        return 201, {'plan': {'day': b['day'], 'slots': b['slots'], 'upgrades': ups}}

    def h_summary(self, st, caller, ids, q):
        ck = ('summary', q.get('as_of'))
        c = st.cache.get(ck) or st.pcache.get(ck)
        if c is None:
            a = self.as_of_arg(st, q)
            status, obj = self._summary(st) if a is None else self._summary_at(st, a)
            c = (status, RawJson(obj))
            self.remember(st, ck, c, a)
        return c

    def _summary_at(self, st, a):
        n = od = ex = risk = 0
        for did, aid, crit, fb, e, _, _, _ in st.past_rows(a):
            n += 1
            w = crit * st.advs[aid]['severity']
            if e:
                w *= 10
                ex += 1
            if a > fb:
                w *= 5
                od += 1
            risk += w
        return 200, {'day': a, 'open_exposures': n, 'overdue': od, 'exploited_open': ex, 'risk': risk}

    def _summary(self, st):
        d = st.highest
        n = od = ex = risk = 0
        for (did, aid), e in st.exps.items():
            n += 1
            if d > e['fix_by']:
                od += 1
            if st.advs[aid]['exploited_day'] is not None:
                ex += 1
            risk += st.weight(did, aid, d, e['fix_by'])
        return 200, {'day': d, 'open_exposures': n, 'overdue': od, 'exploited_open': ex, 'risk': risk}

    def h_exposures(self, st, caller, ids, q):
        ck = ('exp', caller if caller.startswith('team:') else 'ops', tuple(sorted(q.items())))
        c = st.cache.get(ck) or st.pcache.get(ck)
        if c is None:
            status, obj = self._exposures(st, caller, ids, q)
            c = (status, RawJson(obj))
            a = int(q['as_of']) if 'as_of' in q and q['as_of'].isdigit() else None
            self.remember(st, ck, c, a)
        return c

    def _exposures(self, st, caller, ids, q):
        did = q.get('deployment_id')
        if did is not None:
            if did not in st.deps or (caller.startswith('team:') and st.deps[did]['team_id'] != caller[5:]):
                raise Err(404, 'not_found')
        limit = 100
        if 'limit' in q:
            s = q['limit']
            if not re.fullmatch(r'[0-9]{1,6}', s) or not 1 <= int(s) <= 500:
                raise V('limit')
            limit = int(s)
        after = None
        if 'after' in q:
            parts = q['after'].split('/')
            if len(parts) != 2 or not ID_RE.fullmatch(parts[0]) or not ID_RE.fullmatch(parts[1]):
                raise V('after')
            after = tuple(parts)
        eco = None
        if 'ecosystem' in q:
            eco = q['ecosystem']
            if eco not in ECOSYSTEMS:
                raise V('ecosystem')
        team = caller[5:] if caller.startswith('team:') else None
        as_of = self.as_of_arg(st, q)
        if as_of is not None:
            rows = st.past_rows(as_of, team, did, eco)
            i = bisect.bisect_right(rows, (after[0], after[1], float('inf'))) if after is not None else 0
            sl = rows[i:i + limit + 1]
            return 200, {'exposures': [st.past_row(r, as_of) for r in sl[:limit]], 'has_more': len(sl) > limit}
        if did is not None:
            allk = sorted((did, a) for a in st.exp_by_dep.get(did, ()))
        else:
            if st.sorted_keys is None:
                st.sorted_keys = sorted(st.exps)
            allk = st.sorted_keys
        i = bisect.bisect_right(allk, after) if after is not None else 0
        out = []
        n = len(allk)
        while i < n and len(out) <= limit:
            k = allk[i]
            i += 1
            if team is not None and st.deps[k[0]]['team_id'] != team:
                continue
            if eco is not None and st.advs[k[1]]['package'][0] != eco:
                continue
            out.append(k)
        more = len(out) > limit
        return 200, {'exposures': [st.exp_rec(k) for k in out[:limit]], 'has_more': more}

    # ---- entry from HTTP
    def handle(self, method, rawpath, headers, raw):
        p0 = urlparse(rawpath).path
        if p0 == '/health' and method == 'GET':
            return 200, {'status': 'ok'}
        if p0 in ('/dashboard', '/dashboard/') and method == 'GET':
            return 200, Html(DASHBOARD_PAGE)
        res = self.fast_get(method, rawpath, headers)
        if res is None:
            res = self._handle(method, rawpath, headers, raw)
        with self.cv:
            need = self.seq
        self.wait_durable(need)   # nothing is answered before everything it could reflect is on disk
        return res

    def fast_get(self, method, rawpath, headers):
        """Serve an already-cached read without taking the mutation lock."""
        if method != 'GET':
            return None
        u = urlparse(rawpath)
        path = u.path
        st = self.st
        auth = headers.get('Authorization') or ''
        if not auth.startswith('Bearer '):
            return None
        caller = st.tok.get(auth[7:])
        if caller is None:
            return None
        team = caller[5:] if caller.startswith('team:') else None
        if path == '/summary':
            if caller != 'ops':
                return None
            q = self.qdict(u.query)
            if q is None:
                return None
            hit = st.cache.get(('summary', q.get('as_of'))) or st.pcache.get(('summary', q.get('as_of')))
            return hit or self.past_read(st, 'summary', caller, (), q)
        if path == '/exposures':
            if team is None and caller != 'ops':
                return None
            q = {}
            for k, v in parse_qs(u.query, keep_blank_values=True).items():
                if len(v) != 1:
                    return None
                q[k] = v[0]
            k = ('exp', caller if team else 'ops', tuple(sorted(q.items())))
            return st.cache.get(k) or st.pcache.get(k) or self.past_read(st, 'exposures', caller, (), q)
        if path.startswith('/deployments/') and path.count('/') == 2:
            did = path[13:]
            d = st.deps.get(did)
            if d is None or (team is not None and d['team_id'] != team) or (team is None and caller != 'ops'):
                return None
            q = self.qdict(u.query)
            if q is None:
                return None
            hit = st.cache.get(('dep', did, q.get('as_of'))) or st.pcache.get(('dep', did, q.get('as_of')))
            return hit or self.past_read(st, 'get_dep', caller, (did,), q)
        return None

    def past_read(self, st, name, caller, ids, q):
        """A read of a day that has ended needs nothing a later request can change, so it is
        answered without the mutation lock; anything unusual goes the ordinary way."""
        s = q.get('as_of')
        if s is None or not re.fullmatch(r'[0-9]{1,9}', s):
            return None
        a = int(s)
        if not st.floor <= a < st.highest:
            return None
        try:
            with self.pastlock:          # one fill at a time: concurrent cold fills only slow each other
                return getattr(self, 'h_' + name)(st, caller, ids, q)
        except Exception:
            return None

    @staticmethod
    def qdict(qs):
        q = {}
        for k, v in parse_qs(qs, keep_blank_values=True).items():
            if len(v) != 1:
                return None
            q[k] = v[0]
        return q

    def _handle(self, method, rawpath, headers, raw):
        u = urlparse(rawpath)
        path = u.path
        try:
            if path.startswith('/_test/'):
                with self.lock:
                    return self.test_endpoint(method, path, raw)
            route = None
            for m, rx, roles, name in ROUTES:
                if m == method and rx.fullmatch(path):
                    route = (roles, name)
                    break
            if route is None:
                raise Err(404, 'not_found')
            with self.lock:
                st = self.st
                auth = headers.get('Authorization') or ''
                if not auth.startswith('Bearer ') or auth[7:] not in st.tok:
                    raise Err(401, 'unauthenticated')
                caller = st.tok[auth[7:]]
                role = 'team' if caller.startswith('team:') else caller
                if role not in route[0]:
                    raise Err(403, 'forbidden')
                body = key = None
                query = {}
                if method == 'POST':
                    # path-id checks come before body parsing; pipeline does them, so pre-check here
                    self.precheck(st, caller, method, path)
                    try:
                        body = json.loads(raw.decode('utf-8')) if raw else None
                    except Exception:
                        body = _BAD
                    key = headers.get('Idempotency-Key')
                else:
                    for k, v in parse_qs(u.query, keep_blank_values=True).items():
                        if len(v) != 1:
                            raise V('repeated ' + k)
                        query[k] = v[0]
                if method == 'POST':
                    if body is _BAD or body is None:
                        # validators raise on non-dict; run validation via pipeline on a sentinel
                        body = {'__bad__': 1} if body is _BAD else body
                    if key is not None and not 1 <= len(key) <= 200:
                        key = None
                    if key is None:
                        # body validation outranks key validation; still must be 422 either way
                        raise V('Idempotency-Key')
                    (status, resp), journal = self.pipeline(st, caller, method, path, query, body, key)
                    if journal:
                        e = {'c': caller, 'm': method, 'p': path, 'b': body, 'k': key, 's': status}
                        if path == '/plans' and status == 201:
                            e['r'] = resp
                        self.enqueue(e)
                        self.entries.append(e)
                    return status, resp
                (status, resp), _ = self.pipeline(st, caller, method, path, query, body, key)
                return status, resp
        except Err as e:
            return e.status, {'error': {'code': e.code, 'message': e.msg}}

    def precheck(self, st, caller, method, path):
        for m, rx, roles, name in ROUTES:
            if m == method:
                mm = rx.fullmatch(path)
                if mm:
                    ids = mm.groups()
                    if name == 'exploited' and ids[0] not in st.advs:
                        raise Err(404, 'not_found')
                    if name in ('scans', 'changes') and ids[0] not in st.deps:
                        raise Err(404, 'not_found')
                    return

    def test_endpoint(self, method, path, raw):
        try:
            if path == '/_test/reset' and method == 'POST':
                self.reset(self.parse(raw))
                return 204, None
            if path == '/_test/export' and method == 'GET':
                return 200, self.export()
            if path == '/_test/import' and method == 'POST':
                self.do_import(self.parse(raw))
                return 204, None
        except Err as e:
            return e.status, {'error': {'code': e.code, 'message': e.msg}}
        return 404, {'error': {'code': 'not_found', 'message': 'not found'}}

    def parse(self, raw):
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception:
            raise V('json')


_BAD = object()

SVC = None


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_any(self):
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n) if n else b''
        import time
        t0 = time.time()
        try:
            status, payload = SVC.handle(self.command, self.path, self.headers, raw)
            dt = time.time() - t0
            if dt > 0.2 and os.environ.get('SLOWLOG'):
                print('SLOW', self.command, self.path, round(dt, 3), file=sys.stderr, flush=True)
        except Exception as e:
            import traceback
            traceback.print_exc()
            status, payload = 500, {'error': {'code': 'internal', 'message': str(e)}}
        body = b'' if payload is None else payload.data if isinstance(payload, (RawJson, Html)) else json.dumps(payload).encode()
        self.send_response(status)
        if isinstance(payload, Html):
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:")
        elif body:
            self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_any


class Srv(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


if __name__ == '__main__':
    SVC = Service()
    Srv(('0.0.0.0', int(os.environ.get('PORT', '8080'))), H).serve_forever()
