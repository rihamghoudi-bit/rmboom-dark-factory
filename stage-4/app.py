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


NEW4 = ('amended_day', 'withdrawn_day', 'accepted_until')
DROP = {1: ('ecosystem', 'requires') + NEW4, 2: ('requires',) + NEW4, 3: NEW4}


def strip_keys(x, drop):
    """A response as an older service wrote it (without the fields it did not have)."""
    if isinstance(x, dict):
        return {k: strip_keys(v, drop) for k, v in x.items() if k not in drop}
    if isinstance(x, list):
        return [strip_keys(v, drop) for v in x]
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


INF = float('inf')
LATE = 14           # days a scan may lag behind the highest accepted day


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
        self.exps = {}       # (dep, adv) -> dict(opened, fix_by): the exposures that hold now
        self.exp_by_dep = {}  # dep -> set of adv ids
        self.plans = {}
        self.highest = 0
        self.idem = {}
        self.sorted_keys = None
        self._base = {}
        self.cache = {}      # responses of reads of the present (dropped by every accepted request)
        self.contain = {}   # pkg -> {vstr: frozenset(aids)}
        self.candcache = {}
        self.wver = 0       # bumped by what changes the closing versions: releases, yanks, advisories
        self.reqs = {}      # (key, order) -> tuple of (required key, lo, hi)
        self.pcache = {}     # responses to reads of days before the highest (dropped when the past changes)
        self.kcache = {}     # responses to reads of what was known (final)
        self.psnap = {}      # day -> per-deployment exposures open at the end of it, as known now
        self.late = []       # (seq, day, did) of the scans that reached back
        self.flags = []      # (seq, aid) of the exploit flags
        self.didlist = sorted(x['deployment_id'] for x in reset['deployments']) if reset else []
        self.didx = {x: i for i, x in enumerate(self.didlist)}
        self.kmade = {}      # (did, cutoff) -> exposure history of a deployment as known then
        self.pver = 0        # bumped whenever what is known about earlier days changes
        self.floor = 0      # as_of below this is refused (history before an import of an older export)
        self.scanfloor = 0  # scans dated before this are stale (after an import of an older export)
        self.kfloor = 0     # `known` below this is refused (same)
        self.seq = 0        # accepted requests so far
        self.cur_seq = 0    # the sequence number of the request being handled
        self.cuts = []      # [(highest after a request, accepted requests before it)]
        self.cutdays = []
        self.acc = {}       # (did, aid) -> [(from, until, seq)]
        self.acc_by_dep = {}  # did -> set of aids
        if reset:
            for t in reset['teams']:
                self.teams[t['team_id']] = True
                self._settok('team:' + t['team_id'], t['token'])
            self._settok('feed', reset['feed_token'])
            self._settok('scanner', reset['scanner_token'])
            self._settok('ops', reset['ops_token'])
            for d in reset['deployments']:
                self.deps[d['deployment_id']] = dict(
                    did=d['deployment_id'], team_id=d['team_id'], criticality=d['criticality'],
                    windows=list(d['windows']), packages={}, last_scan_day=None, viah=[None],
                    scans=[], ran=set(), held={}, made=[], lastev=0, ver=0,
                    settings=[(-1, 0, d['criticality'], tuple(d['windows']))])

    def cutoff(self, known):
        """The number of requests accepted before the first one dated after `known`, or None
        when no such request was accepted yet (everything so far counts)."""
        i = bisect.bisect_right(self.cutdays, known)
        return self.cuts[i][1] if i < len(self.cuts) else None

    def note_highest(self, day):
        if day > self.highest:
            self.cuts.append((day, self.seq))
            self.cutdays.append(day)
            self.highest = day

    def setting_at(self, d, day, c=None):
        s = d['settings']
        i = bisect.bisect_right(s, (day, INF))
        if c is not None:
            while i > 1 and s[i - 1][1] > c:
                i -= 1
        return s[i - 1]

    def scan_at(self, d, day):
        """(running packages, last scan day) of a deployment at the end of `day`, as known now."""
        s = d['scans']
        i = bisect.bisect_right(s, (day, INF))
        if i == 0:
            return {}, None
        return s[i - 1][2], s[i - 1][0]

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

    # ---- what is known, at a day and as of a cutoff
    def sev_at(self, a, day, c=None):
        s = None
        for r in a['revs']:
            if r[0] <= day and (c is None or r[1] <= c):
                s = r[3]
        return s

    def exploited_at(self, a, day, c=None):
        ed = a['exploited_day']
        if ed is None or (c is not None and a['exp_seq'] > c):
            return False
        return ed <= day

    def accepted_until(self, did, aid, day, c=None):
        lst = self.acc.get((did, aid))
        if not lst:
            return None
        best = None
        for f, u, sq in lst:
            if f <= day <= u and (c is None or sq <= c) and (best is None or u > best):
                best = u
        return best

    def accepted(self, did, aid, day):
        return self.acc.get((did, aid)) is not None and self.accepted_until(did, aid, day) is not None

    def dver(self, did, day):
        """What a cached answer about a deployment depends on: its scans and its accepted risk."""
        d = self.deps[did]
        acc = self.acc_by_dep.get(did)
        if not acc:
            return d['ver']
        return (d['ver'], frozenset(a for a in acc if self.accepted_until(did, a, day) is not None))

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
        _, _, crit, wins = self.setting_at(d, day)
        pk, lsd = self.scan_at(d, day)
        return {'deployment_id': did, 'team_id': d['team_id'], 'criticality': crit,
                'windows': list(wins),
                'packages': [{'ecosystem': p[0], 'package': p[1], 'version': pk[p][0]} for p in sorted(pk)],
                'last_scan_day': lsd}

    def adv_rec(self, aid):
        a = self.advs[aid]
        return {'advisory_id': aid, 'ecosystem': a['package'][0], 'package': a['package'][1], 'ranges': a['ranges_raw'], 'severity': a['severity'],
                'likelihood': a['likelihood'], 'published_day': a['published_day'], 'exploited_day': a['exploited_day'],
                'amended_day': a['amended_day'], 'withdrawn_day': a['withdrawn_day']}

    def exp_rec(self, key):
        did, aid = key
        e = self.exps[key]
        a = self.advs[aid]
        d = self.deps[did]
        until = self.accepted_until(did, aid, self.highest)
        return {'deployment_id': did, 'advisory_id': aid, 'ecosystem': a['package'][0], 'package': a['package'][1],
                'version': d['packages'][a['package']][0], 'opened_day': e['opened'],
                'fix_by': e['fix_by'], 'exploited': a['exploited_day'] is not None,
                'overdue': self.highest > e['fix_by'] and until is None,
                'via': self.via_map(d['packages'], d['viah'])[a['package']], 'accepted_until': until}

    # ---- exposures by moment
    def moment(self, rs, day, cov, newscan=None, aid=None):
        """Bring the exposures of `rs` (a deployment, or a rebuild of one) up to the moment
        `day`: a scan reporting `newscan` = (packages, via holder), or a change of advisory `aid`.
        `cov(aid)`: the ranges the advisory has at that moment."""
        held = rs['held']
        if newscan is not None:
            old = rs['packages']
            pk, viah = newscan
            check = set(held)
            abp = self.adv_by_pkg
            for k, v in pk.items():
                o = old.get(k)
                if o is None or o[1] != v[1]:
                    check.update(abp.get(k, ()))
            for k in old:
                if k not in pk:
                    check.update(abp.get(k, ()))
            rs['packages'], rs['viah'] = pk, viah
        else:
            check = (aid,)
        pk = rs['packages']
        via = None
        did = rs.get('did')
        for a in sorted(check):
            key = self.advs[a]['package']
            v = pk.get(key)
            rng = cov(a)
            rec = held.get(a)
            if v is None or not rng or not in_ranges(rng, v[1]):
                if rec is not None:
                    rec['c'] = day
                    del held[a]
                    if did is not None:
                        self.exps.pop((did, a), None)
                        self.exp_by_dep[did].discard(a)
                        self.sorted_keys = None
                continue
            if via is None:
                via = self.via_map(pk, rs['viah'])
            if rec is None:
                rec = {'a': a, 'o': day, 'c': None, 'ch': []}
                held[a] = rec
                rs['made'].append(rec)
                if did is not None:
                    self.exps[(did, a)] = {'opened': day, 'fix_by': day + fixdays(self.advs[a]['severity'])}
                    self.exp_by_dep.setdefault(did, set()).add(a)
                    self.sorted_keys = None
            ch = rec['ch']
            if ch and ch[-1][0] == day:
                ch.pop()
            vi = via[key]
            if not ch or ch[-1][1] != v[0] or ch[-1][2] != vi:
                ch.append([day, v[0], vi])

    def build(self, d, c=None, maxday=None):
        """A deployment's exposures worked out again from every scan and every revision of the
        advisories of the packages it ran, moment by moment; with `c`, from what was accepted
        by then."""
        rs = {'packages': {}, 'viah': [None], 'held': {}, 'made': []}
        scans = [s for s in list(d['scans']) if (c is None or s[1] <= c) and (maxday is None or s[0] <= maxday)]
        if not scans:
            return rs
        evs = [(s[0], s[1], None, s, None) for s in scans]
        keys = set()
        for s in scans:
            keys.update(s[2])
        for key in keys:
            for aid in self.adv_by_pkg.get(key, ()):
                a = self.advs[aid]
                for r in a['revs']:
                    if (c is None or r[1] <= c) and (maxday is None or r[0] <= maxday):
                        evs.append((r[0], r[1], aid, r[2], key))
                g = a['gone']
                if g is not None and (c is None or g[1] <= c) and (maxday is None or g[0] <= maxday):
                    evs.append((g[0], g[1], aid, [], key))
        evs.sort(key=lambda e: (e[0], e[1]))
        cur = {}
        cov = cur.get
        held = rs['held']
        pk = rs['packages']
        for day, _, aid, x, key in evs:
            if aid is None:
                self.moment(rs, day, cov, newscan=(x[2], x[3]))
                pk = rs['packages']
                continue
            cur[aid] = x
            v = pk.get(key)
            if v is None:
                if aid in held:
                    self.moment(rs, day, cov, aid=aid)
            elif (bool(x) and in_ranges(x, v[1])) != (aid in held):
                self.moment(rs, day, cov, aid=aid)
        return rs

    def rebuild_live(self, did):
        """A late scan: the deployment's exposures worked out again; the live view follows."""
        d = self.deps[did]
        rs = self.build(d)
        for a in set(d['held']) - set(rs['held']):
            self.exps.pop((did, a), None)
            self.exp_by_dep[did].discard(a)
        for a, rec in rs['held'].items():
            self.exps[(did, a)] = {'opened': rec['o'], 'fix_by': rec['o'] + fixdays(self.advs[a]['severity'])}
            self.exp_by_dep.setdefault(did, set()).add(a)
        d['held'], d['made'] = rs['held'], rs['made']
        self.sorted_keys = None

    def made_at(self, did, c, as_of):
        """A deployment's exposures as known at cutoff `c`, good for reads of days up to `as_of`
        (every request accepted after the cutoff is dated after `as_of`, except late scans)."""
        d = self.deps[did]
        if c is None:
            return d['made']
        for sc in list(d['scans']):
            if sc[1] > c and sc[0] <= as_of:
                break
        else:
            return d['made']
        k = (did, c, as_of)
        m = self.kmade.get(k)
        if m is None:
            m = self.build(d, c, as_of)['made']
            if len(self.kmade) > 4000:
                self.kmade.pop(next(iter(self.kmade)))
            self.kmade[k] = m
        return m

    def dep_part(self, did, as_of, c=None, made=None):
        """The exposures of one deployment open at the end of `as_of` (known at cutoff `c`),
        sorted by advisory, as tuples (did, aid, criticality, fix_by, exploited, opened, version,
        via, accepted_until, severity)."""
        if made is None:
            made = self.made_at(did, c, as_of)
        if not made:
            return []
        d = self.deps[did]
        advs = self.advs
        crit = None
        part = []
        for rec in made:
            if rec['o'] > as_of or (rec['c'] is not None and rec['c'] <= as_of):
                continue
            if crit is None:
                crit = self.setting_at(d, as_of, c)[2]
            a = advs[rec['a']]
            sev = self.sev_at(a, as_of, c)
            ch = rec['ch']
            i = len(ch) - 1
            while ch[i][0] > as_of:
                i -= 1
            part.append((did, rec['a'], crit, rec['o'] + fixdays(sev), self.exploited_at(a, as_of, c),
                         rec['o'], ch[i][1], ch[i][2], self.accepted_until(did, rec['a'], as_of, c), sev))
        part.sort()
        return part

    def snap_parts(self, as_of, final=False):
        """Per-deployment parts of the day `as_of` (shared between days when unchanged)."""
        p = self.psnap.get(as_of)
        if p is not None:
            return p
        prev = self.psnap.get(as_of - 1)
        p = [self.dep_part(did, as_of) for did in self.didlist]
        if prev is not None:
            p = [q if o == q else o for o, q in zip(p, prev)]
        if as_of < self.highest or final:
            if len(self.psnap) > 1000:
                self.psnap.pop(next(iter(self.psnap)))
            self.psnap[as_of] = p
        return p

    def patch_snaps(self, idx_dids, from_day):
        """What is known about days from `from_day` on changed for these deployments."""
        for day in [k for k in self.psnap if k >= from_day]:
            p = self.psnap[day]
            for did in idx_dids:
                p[self.didx[did]] = self.dep_part(did, day)

    def rows_end_of(self, as_of, c=None):
        """All exposures open at the end of `as_of`, as known at cutoff `c`, sorted by deployment then
        advisory (see dep_part)."""
        if c is None:
            parts = self.snap_parts(as_of)
        else:
            # what was accepted after the cutoff is dated after `as_of`, except late scans and
            # exploit flags that reach back
            parts = list(self.snap_parts(as_of))
            for seq, day, did in reversed(self.late):
                if seq <= c:
                    break
                if day <= as_of:
                    parts[self.didx[did]] = self.dep_part(did, as_of, c)
            lost = set()
            for seq, aid in reversed(self.flags):
                if seq <= c:
                    break
                if self.advs[aid]['exploited_day'] <= as_of:
                    lost.add(aid)
            if lost:
                for i, part in enumerate(parts):
                    if any(r[1] in lost for r in part):
                        parts[i] = [r[:4] + (False if r[1] in lost else r[4],) + r[5:] for r in part]
        out = []
        for part in parts:
            out.extend(part)
        return out

    def past_rows(self, as_of, c=None, team=None, did=None, eco=None):
        rows = self.rows_end_of(as_of, c)
        if team is not None or did is not None or eco is not None:
            deps = self.deps
            advs = self.advs
            rows = [r for r in rows if (did is None or r[0] == did)
                    and (team is None or deps[r[0]]['team_id'] == team)
                    and (eco is None or advs[r[1]]['package'][0] == eco)]
        return rows

    def past_row(self, r, as_of):
        a = self.advs[r[1]]
        return {'deployment_id': r[0], 'advisory_id': r[1], 'ecosystem': a['package'][0],
                'package': a['package'][1], 'version': r[6], 'opened_day': r[5],
                'fix_by': r[3], 'exploited': r[4], 'overdue': as_of > r[3] and r[8] is None,
                'via': r[7], 'accepted_until': r[8]}

    def weight(self, did, aid, d, fix_by):
        if self.acc.get((did, aid)) is not None and self.accepted_until(did, aid, d) is not None:
            return 0
        a = self.advs[aid]
        w = self.deps[did]['criticality'] * a['severity']
        if a['exploited_day'] is not None and a['exploited_day'] <= d:
            w *= 10
        if d > fix_by:
            w *= 5
        return w

    def rweight(self, did, aid, d, fix_by):
        if self.acc.get((did, aid)) is not None and self.accepted_until(did, aid, d) is not None:
            return 0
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

    def dep_candidates(self, did, day):
        """{key: (opens, vers)} for the deployment: running packages with an open exposure (not
        accepted on `day`) that some released, unyanked, newer version closes. Kept until the
        deployment is scanned or a release, yank, advisory or acceptance changes the world."""
        d = self.deps[did]
        dv = self.dver(did, day)
        ck = self.candcache.get(did)
        if ck is not None and ck[0] == self.wver and ck[1] == dv:
            return ck[2]
        res = {}
        open_ids = self.exp_by_dep.get(did)
        if open_ids:
            bypkg = {}
            for aid in open_ids:
                if self.acc.get((did, aid)) is not None and self.accepted_until(did, aid, day) is not None:
                    continue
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
        self.candcache[did] = (self.wver, dv, res)
        return res

    def candidates(self, day):
        """{(did, key): (opens, [(order, text)])} for every deployment the plan may touch today:
        in its windows and not frozen."""
        out = {}
        for did in sorted(self.deps):
            d = self.deps[did]
            if day % 7 not in d['windows'] or self.frozen(did, day):
                continue
            for key, v in self.dep_candidates(did, day).items():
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
    ('POST', re.compile(r'/advisories/([^/]+)/amendments'), {'feed'}, 'amendments'),
    ('POST', re.compile(r'/advisories/([^/]+)/withdrawal'), {'feed'}, 'withdrawal'),
    ('POST', re.compile(r'/acceptances'), {'ops', 'team'}, 'acceptances'),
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
        self.compat = 1 if e.get('v1') else 2 if e.get('v2') else 3 if e.get('v3') else 0
        try:
            res = self.pipeline(st, e['c'], e['m'], e['p'], {}, e['b'], e['k'])
        finally:
            self.replay_result = None
            self.compat = 0
        if e.get('v1') or e.get('v2'):
            st.floor = st.highest      # the history before an older export is not known
        if e.get('v1') or e.get('v2') or e.get('v3'):
            st.scanfloor = st.kfloor = st.highest
        return res[0][0]

    def reset(self, body):
        validate_reset(body)
        self.st = State(body)
        self.entries = []
        with self.iolock:
            self.discard_pending()
            self.store.rewrite(body, [])

    def export(self):
        return {'format': 'exposure-export', 'version': 4, 'reset': self.st.reset_body, 'journal': self.entries}

    def do_import(self, doc):
        if not isinstance(doc, dict) or doc.get('format') != 'exposure-export' or doc.get('version') not in (1, 2, 3, 4) \
                or set(doc) != {'format', 'version', 'reset', 'journal'} or not isinstance(doc['journal'], list):
            raise V('import')
        try:
            if doc['reset'] is not None:
                validate_reset(doc['reset'])
            self.importing = True
            st = State(doc['reset'])
            base = {'c', 'm', 'p', 'b', 'k', 's'}
            legacy = {1: 'v1', 2: 'v2', 3: 'v3'}.get(doc['version'])
            journal = []
            for e in doc['journal']:
                if not isinstance(e, dict) or not base <= set(e) or not set(e) <= base | {'r', 'v1', 'v2', 'v3'}:
                    raise V()
                if legacy:
                    e = dict({k: v for k, v in e.items() if k not in ('v1', 'v2', 'v3')}, **{legacy: True})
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
        if name in ('get_adv', 'exploited', 'amendments', 'withdrawal'):
            if ids[0] not in st.advs:
                raise Err(404, 'not_found')
        elif name in ('scans', 'changes', 'get_dep'):
            did = ids[0]
            if did not in st.deps or (caller.startswith('team:') and st.deps[did]['team_id'] != caller[5:]):
                raise Err(404, 'not_found')
        if method == 'GET':
            return getattr(self, 'h_' + name)(st, caller, ids, query), False
        # body validation
        if name == 'amendments':
            nb = self.v_amendments(body, st.advs[ids[0]]['package'][0])
        else:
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
            lag = LATE if name == 'scans' and not self.compat else 0
            if nb['day'] < max(st.highest - lag, st.scanfloor if name == 'scans' else 0):
                raise Err(409, 'stale_time')
            st.cur_seq = st.seq + 1
            out = getattr(self, 'h_' + name)(st, caller, ids, nb)
            status, resp = out
            if nb['day'] > st.highest and not self.replaying and not self.importing and st.didlist:
                st.snap_parts(st.highest, True)      # the day that is ending
            st.note_highest(nb['day'])
            st.seq += 1
            st.cache = {}
        except Err as e:
            status, resp = e.status, {'error': {'code': e.code, 'message': e.msg}}
        if self.compat:
            resp = strip_keys(resp, DROP[self.compat])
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
        self.vranges(eco, b['ranges'])
        if not isint(b['severity']) or not 0 <= b['severity'] <= 100:
            raise V('severity')
        if not isint(b['likelihood']) or not 0 <= b['likelihood'] <= 1000:
            raise V('likelihood')
        vday(b['day'])
        return b

    @staticmethod
    def vranges(eco, r):
        if not isinstance(r, list) or not 1 <= len(r) <= 10:
            raise V('ranges')
        for x in r:
            exact(x, ['introduced', 'fixed'])
            lo = None if x['introduced'] is None else parse_ver(eco, x['introduced'])
            hi = None if x['fixed'] is None else parse_ver(eco, x['fixed'])
            if lo is not None and hi is not None and not lo < hi:
                raise V('range order')

    def v_exploited(self, b):
        exact(b, ['day'], ['since'])
        vday(b['day'])
        if 'since' in b and (not isint(b['since']) or not 0 <= b['since'] <= b['day']):
            raise V('since')
        return b

    def v_amendments(self, b, eco):
        exact(b, ['day'], ['ranges', 'severity'])
        if 'ranges' not in b and 'severity' not in b:
            raise V('nothing to amend')
        if 'ranges' in b:
            self.vranges(eco, b['ranges'])
        if 'severity' in b and (not isint(b['severity']) or not 0 <= b['severity'] <= 100):
            raise V('severity')
        vday(b['day'])
        return b

    def v_withdrawal(self, b):
        exact(b, ['day'])
        vday(b['day'])
        return b

    def v_acceptances(self, b):
        exact(b, ['deployment_id', 'advisory_id', 'until', 'day'])
        if not isinstance(b['deployment_id'], str) or not isinstance(b['advisory_id'], str):
            raise V('id')
        vday(b['day'])
        vday(b['until'])
        if b['until'] < b['day']:
            raise V('until')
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

    def adv_moment(self, st, aid, day):
        """The advisory changed at this moment: the deployments running its package follow."""
        a = st.advs[aid]
        key = a['package']
        seq = st.cur_seq
        for did, d in st.deps.items():
            if key in d['ran']:
                d['lastev'] = seq
                if key in d['packages']:
                    st.moment(d, day, lambda x: st.advs[x]['ranges'], aid=aid)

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
                        'published_day': b['day'], 'exploited_day': None, 'exp_seq': 0,
                        'amended_day': None, 'withdrawn_day': None, 'gone': None,
                        'revs': [(b['day'], st.cur_seq, rng, b['severity'])]}
        st.adv_by_pkg.setdefault(key, []).append(aid)
        st.wver += 1
        st.contain.pop(key, None)
        st.sorted_keys = None
        self.adv_moment(st, aid, b['day'])
        return 201, {'advisory': st.adv_rec(aid)}

    def not_withdrawn(self, st, aid):
        if st.advs[aid]['gone'] is not None:
            raise Err(409, 'withdrawn')
        return st.advs[aid]

    def h_amendments(self, st, caller, ids, b):
        aid = ids[0]
        a = self.not_withdrawn(st, aid)
        eco = a['package'][0]
        if 'ranges' in b:
            a['ranges'] = [(None if r['introduced'] is None else _order(eco, r['introduced']),
                            None if r['fixed'] is None else _order(eco, r['fixed'])) for r in b['ranges']]
            a['ranges_raw'] = [dict(r) for r in b['ranges']]
        if 'severity' in b:
            a['severity'] = b['severity']
        a['amended_day'] = b['day']
        a['revs'].append((b['day'], st.cur_seq, a['ranges'], a['severity']))
        self.revised(st, aid, b['day'])
        return 200, {'advisory': st.adv_rec(aid)}

    def revised(self, st, aid, day):
        a = st.advs[aid]
        st.wver += 1
        st.contain.pop(a['package'], None)
        self.adv_moment(st, aid, day)
        for did, d in st.deps.items():
            e = st.exps.get((did, aid))
            if e is not None:
                e['fix_by'] = e['opened'] + fixdays(a['severity'])

    def h_withdrawal(self, st, caller, ids, b):
        aid = ids[0]
        a = self.not_withdrawn(st, aid)
        a['gone'] = (b['day'], st.cur_seq)
        a['withdrawn_day'] = b['day']
        a['ranges'] = []
        self.revised(st, aid, b['day'])
        return 200, {'advisory': st.adv_rec(aid)}

    def h_exploited(self, st, caller, ids, b):
        a = self.not_withdrawn(st, ids[0])
        if a['exploited_day'] is not None:
            raise Err(409, 'already_exploited')
        since = b.get('since', b['day'])
        if since < a['published_day']:
            raise Err(409, 'before_publication')
        a['exploited_day'] = since
        a['exp_seq'] = st.cur_seq
        st.flags.append((st.cur_seq, ids[0]))
        if since < st.highest:
            st.patch_snaps([did for did, d in st.deps.items() if any(r['a'] == ids[0] for r in d['made'])], since)
            st.pver += 1
            st.pcache = {}
        return 200, {'advisory': st.adv_rec(ids[0])}

    def h_acceptances(self, st, caller, ids, b):
        did = b['deployment_id']
        d = st.deps.get(did)
        if d is None or (caller.startswith('team:') and d['team_id'] != caller[5:]):
            raise Err(404, 'not_found')
        aid = b['advisory_id']
        if aid not in d['held']:
            raise Err(409, 'not_exposed')
        st.acc.setdefault((did, aid), []).append((b['day'], b['until'], st.cur_seq))
        st.acc_by_dep.setdefault(did, set()).add(aid)
        d['ver'] += 1
        return 201, {'acceptance': {'deployment_id': did, 'advisory_id': aid, 'from': b['day'], 'until': b['until']}}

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
        viah = [None]
        seq = st.cur_seq
        scan = (b['day'], seq, pk, viah)
        bisect.insort(d['scans'], scan)
        d['ran'].update(pk)
        d['lastev'] = seq
        d['ver'] += 1
        latest = d['scans'][-1] is scan
        if latest:
            d['last_scan_day'] = b['day']
        if b['day'] >= st.highest and latest:
            st.moment(d, b['day'], lambda x: st.advs[x]['ranges'], newscan=(pk, viah))
        else:
            if latest:
                d['packages'] = pk
                d['viah'] = viah
            st.rebuild_live(did)
            st.late.append((seq, b['day'], did))
            st.patch_snaps((did,), b['day'])
            st.pver += 1
            st.pcache = {}
        return 200, {'deployment': st.dep_rec(did)}

    def h_changes(self, st, caller, ids, b):
        d = st.deps[ids[0]]
        if 'criticality' in b:
            d['criticality'] = b['criticality']
        if 'windows' in b:
            d['windows'] = list(b['windows'])
        d['settings'].append((b['day'], st.cur_seq, d['criticality'], tuple(d['windows'])))
        d['lastev'] = st.cur_seq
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

    def known_arg(self, st, q, as_of):
        """The cutoff of a `known` day (None: everything accepted so far counts)."""
        if 'known' not in q:
            return None
        s = q['known']
        if as_of is None or not re.fullmatch(r'[0-9]{1,9}', s):
            raise V('known')
        k = int(s)
        if k < as_of or k > st.highest or k < st.kfloor:
            raise V('known')
        return st.cutoff(k)

    def store_for(self, st, a, cut):
        """The cache a response of a read of day `a` belongs to."""
        if cut is not None:
            return st.kcache
        if a is not None and a < st.highest:
            return st.pcache
        return st.cache

    def get_cached(self, st, ck):
        return st.cache.get(ck) or st.pcache.get(ck) or st.kcache.get(ck)

    def remember(self, st, ck, c, a, cut=None, pv=None):
        store = self.store_for(st, a, cut)
        if store is st.pcache:
            if pv != st.pver:
                return
            if len(store) > 600:
                store.pop(next(iter(store)))
        elif store is st.kcache and len(store) > 600:
            store.pop(next(iter(store)))
        store[ck] = c

    def h_get_dep(self, st, caller, ids, q):
        ck = ('dep', ids[0], q.get('as_of'))
        c = self.get_cached(st, ck)
        if c is None:
            pv = st.pver
            a = self.as_of_arg(st, q)
            rec = st.dep_rec(ids[0]) if a is None else st.dep_rec_at(ids[0], a)
            c = (200, RawJson({'deployment': rec}))
            self.remember(st, ck, c, a, None, pv)
        return c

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
        ck = ('summary', tuple(sorted(q.items())))
        c = self.get_cached(st, ck)
        if c is None:
            pv = st.pver
            a = self.as_of_arg(st, q)
            cut = self.known_arg(st, q, a)
            status, obj = self._summary(st) if a is None else self._summary_at(st, a, cut)
            c = (status, RawJson(obj))
            self.remember(st, ck, c, None if 'known' in q and cut is None else a, cut, pv)
        return c

    def _summary_at(self, st, a, cut):
        n = od = ex = risk = 0
        for did, aid, crit, fb, e, _, _, _, until, sev in st.past_rows(a, cut):
            n += 1
            if e:
                ex += 1
            if a > fb and until is None:
                od += 1
            if until is None:
                w = crit * sev
                if e:
                    w *= 10
                if a > fb:
                    w *= 5
                risk += w
        return 200, {'day': a, 'open_exposures': n, 'overdue': od, 'exploited_open': ex, 'risk': risk}

    def _summary(self, st):
        d = st.highest
        n = od = ex = risk = 0
        for (did, aid), e in st.exps.items():
            n += 1
            if d > e['fix_by'] and not st.accepted(did, aid, d):
                od += 1
            if st.advs[aid]['exploited_day'] is not None:
                ex += 1
            risk += st.weight(did, aid, d, e['fix_by'])
        return 200, {'day': d, 'open_exposures': n, 'overdue': od, 'exploited_open': ex, 'risk': risk}

    def h_exposures(self, st, caller, ids, q):
        ck = ('exp', caller if caller.startswith('team:') else 'ops', tuple(sorted(q.items())))
        c = self.get_cached(st, ck)
        if c is None:
            pv = st.pver
            status, obj, a, cut = self._exposures(st, caller, ids, q)
            c = (status, RawJson(obj))
            self.remember(st, ck, c, None if 'known' in q and cut is None else a, cut, pv)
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
        cut = self.known_arg(st, q, as_of)
        if as_of is not None:
            rows = st.past_rows(as_of, cut, team, did, eco)
            i = bisect.bisect_right(rows, (after[0], after[1], float('inf'))) if after is not None else 0
            sl = rows[i:i + limit + 1]
            return 200, {'exposures': [st.past_row(r, as_of) for r in sl[:limit]], 'has_more': len(sl) > limit}, as_of, cut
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
        return 200, {'exposures': [st.exp_rec(k) for k in out[:limit]], 'has_more': more}, None, None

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
            hit = self.get_cached(st, ('summary', tuple(sorted(q.items()))))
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
            return self.get_cached(st, k) or self.past_read(st, 'exposures', caller, (), q)
        if path.startswith('/deployments/') and path.count('/') == 2:
            did = path[13:]
            d = st.deps.get(did)
            if d is None or (team is not None and d['team_id'] != team) or (team is None and caller != 'ops'):
                return None
            q = self.qdict(u.query)
            if q is None:
                return None
            hit = self.get_cached(st, ('dep', did, q.get('as_of')))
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
                    if name in ('exploited', 'amendments', 'withdrawal') and ids[0] not in st.advs:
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
