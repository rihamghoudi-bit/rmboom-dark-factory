"""The day's patch plan (stage 3): upgrades of one deployment must leave every requirement of an
upgraded package, and every requirement on an upgraded package, holding; rule 4 is exact over
sets of upgrades of one deployment."""
import heapq
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)
import os
import time

POLICY = os.environ.get('POLICY', '')
VARIANT = os.environ.get('VARIANT', 'look')
NEWLY_W = float(os.environ.get('NEWLY_W', '1'))
GAP = float(os.environ.get('GAP', '0.5'))
BUDGET = float(os.environ.get('PLAN_BUDGET', '0.5'))      # seconds a plan may take
SOFT = float(os.environ.get('PLAN_SOFT', '0.12'))   # seconds after which no more bundle options are searched
VCAP = int(os.environ.get('PLAN_VCAP', '30'))   # versions of one package considered per deployment
FORK_AT = int(os.environ.get('PLAN_FORK_AT', '1000000000'))   # candidate pairs from which a plan is searched in a child process
KEEPX = int(os.environ.get('PLAN_KEEPX', '40'))
INF = float('inf')


def holds(vt, lo, hi):
    return vt is not None and (lo is None or vt >= lo) and (hi is None or vt < hi)


def item(did, k, vt):
    """The slot an upgrade takes: non-plain upgrades of one package to one version share one."""
    return ('g', k, vt) if k[0] != 'plain' else ('p', k, did, vt)


class Ctx:
    def __init__(self, st, day, slots):
        self.st, self.day, self.slots = st, day, slots
        self.chosen = {}          # did -> {key: (text, order)}
        self.selected = set()     # slot items taken by the plan
        self.rq = {}
        self.nc = {}
        self.mrq = {}
        self.fail = {}
        self.pruned = False
        self.aborted = False
        self.fired = False
        self.t0 = time.time()

    def late(self):
        if time.time() - self.t0 > BUDGET:
            self.fired = True
            return True
        return False

    def left(self):
        return self.slots - len(self.selected)

    def requirers(self, did, k):
        m = self.rq.get(did)
        if m is None:
            m = self.rq[did] = {}
            reqs = self.st.reqs
            for h, (hvs, hvt) in self.st.deps[did]['packages'].items():
                for (r, lo, hi) in reqs.get((h, hvt), ()):
                    m.setdefault(r, []).append((h, lo, hi))
        return m.get(k, ())

    def broken(self, did, moves):
        """First requirement left broken by `moves` ({key: (text, order)}) on this deployment, as
        (holder, required key, lo, hi), or None."""
        run = self.st.deps[did]['packages']
        reqs = self.st.reqs
        rq = self.rq.get(did)
        if rq is None:
            self.requirers(did, None)
            rq = self.rq[did]
        for k, (vs, vt) in moves.items():
            for (r, lo, hi) in reqs.get((k, vt), ()):
                m = moves.get(r)
                if m is not None:
                    pv = m[1]
                else:
                    x = run.get(r)
                    pv = x[1] if x else None
                if pv is None or (lo is not None and pv < lo) or (hi is not None and pv >= hi):
                    return (k, r, lo, hi)
            for (h, lo, hi) in rq.get(k, ()):
                if h not in moves and ((lo is not None and vt < lo) or (hi is not None and vt >= hi)):
                    return (h, k, lo, hi)
        return None

    def broken_inc(self, did, chosen):
        """Like `broken` for the plan's moves of this deployment plus `chosen`, given that the
        plan's own moves already agree with each other."""
        plan = self.chosen.get(did, {})
        run = self.st.deps[did]['packages']
        reqs = self.st.reqs
        rq = self.rq.get(did)
        if rq is None:
            self.requirers(did, None)
            rq = self.rq[did]
        mrq = self.mrq.get(did, {})
        for k, (vs, vt) in chosen.items():
            for (r, lo, hi) in reqs.get((k, vt), ()):
                m = chosen.get(r) or plan.get(r)
                if m is not None:
                    pv = m[1]
                else:
                    x = run.get(r)
                    pv = x[1] if x else None
                if pv is None or (lo is not None and pv < lo) or (hi is not None and pv >= hi):
                    return (k, r, lo, hi)
            for (h, lo, hi) in rq.get(k, ()):
                if h not in chosen and h not in plan and ((lo is not None and vt < lo) or (hi is not None and vt >= hi)):
                    return (h, k, lo, hi)
            for (h, lo, hi) in mrq.get(k, ()):
                if h not in chosen and ((lo is not None and vt < lo) or (hi is not None and vt >= hi)):
                    return (h, k, lo, hi)
        return None

    def newer(self, did, key, taken):
        if key in taken:
            return []
        r = self.nc.get((did, key))
        if r is None:
            run = self.st.deps[did]['packages']
            if key not in run:
                r = ()
            else:
                cur = run[key][1]
                gone = self.st.yanked.get(key, ())
                r = [(vs, vt) for vt, vs in self.st.rel_sorted.get(key, ()) if vt > cur and vt not in gone]
            self.nc[(did, key)] = r
        return r

    def extra_cost(self, chosen):
        groups, plain = set(), 0
        for k, (vs, vt) in chosen.items():
            if k[0] == 'plain':
                plain += 1
            else:
                it = ('g', k, vt)
                if it not in self.selected:
                    groups.add(it)
        return len(groups) + plain

    # ---- exact search (rule 4), and a bounded enumeration for choosing among solutions
    def solutions(self, did, root, exact, limit=1, max_size=99):
        """Yield sets of upgrades ({key: (text, order)}) of `did` that start with `root`
        ({key: (text, order)}), repair every requirement they break and fit the slots left."""
        plan_moves = self.chosen.get(did, {})
        if max_size >= len(root) and self.extra_cost(root) <= self.left() and self.broken_inc(did, root) is None:
            return [dict(root)]
        if len(root) >= max_size and max_size != 99:
            return []
        seen = self.fail.setdefault(did, set()) if exact and max_size == 99 else set()
        out = []
        local = set()
        nodes = [0]
        room = self.left()
        self.pruned = self.aborted = False

        def search(chosen):
            if len(out) >= limit:
                return
            if nodes[0] > (4000 if exact else 150) or self.late():
                self.aborted = True
                return
            nodes[0] += 1
            if self.extra_cost(chosen) > room:
                self.pruned = True
                return
            p = self.broken_inc(did, chosen)
            if p is None:
                out.append(dict(chosen))
                return
            if len(chosen) >= max_size or (not exact and len(chosen) >= 4):
                return
            sig = frozenset((k, v[1]) for k, v in chosen.items())
            if sig in seen:
                if sig not in local:
                    self.pruned = True      # an earlier search's verdict: it may have been decided by the slots
                return
            seen.add(sig)
            local.add(sig)
            h, r, lo, hi = p
            taken = set(plan_moves) | set(chosen)
            opts = []
            rn = [(vs, vt) for vs, vt in self.newer(did, r, taken) if holds(vt, lo, hi)]
            hn = self.newer(did, h, taken)
            if not exact:
                rn = rn[-2:] + rn[:1]
                post_r = (chosen.get(r) or plan_moves.get(r) or (None, None))[1]
                if post_r is None:
                    post_r = self.st.deps[did]['packages'].get(r, (None, None))[1]
                ok = []
                for vs, vt in hn:
                    bad = False
                    for (r2, lo2, hi2) in self.st.reqs.get((h, vt), ()):
                        if r2 == r and not holds(post_r, lo2, hi2):
                            bad = True
                    if not bad:
                        ok.append((vs, vt))
                hn = ok[-2:] + ok[:1]
            for vs, vt in reversed(rn):
                opts.append((r, vs, vt))
            for vs, vt in reversed(hn):
                opts.append((h, vs, vt))
            for k, vs, vt in opts:
                if k in chosen:
                    continue
                search({**chosen, k: (vs, vt)})
                if len(out) >= limit:
                    return
        search(dict(root))
        return out


def make_plan(st, day, slots):
    """The day's upgrades. A big search runs in a forked child, so that the other threads of the
    service (reads, other requests) cannot slow it through the interpreter lock."""
    if slots == 0:
        return []
    cands = st.candidates(day)
    if not cands:
        return []
    if len(cands) >= FORK_AT and hasattr(os, 'fork'):
        try:
            return forked(st, day, slots, cands)
        except Exception:
            pass
    return plan_with(st, day, slots, cands)


def forked(st, day, slots, cands):
    import json
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:                 # child: compute, write, leave without cleanup
        code = 1
        try:
            os.close(r)
            data = json.dumps(plan_with(st, day, slots, cands)).encode()
            view = memoryview(data)
            while view:
                n = os.write(w, view)
                view = view[n:]
            code = 0
        except BaseException:
            pass
        finally:
            os._exit(code)
    os.close(w)
    chunks = []
    try:
        while True:
            b = os.read(r, 1 << 16)
            if not b:
                break
            chunks.append(b)
    finally:
        os.close(r)
        _, status = os.waitpid(pid, 0)
    if status != 0:
        raise RuntimeError('plan child failed')
    return json.loads(b''.join(chunks))


def plan_with(st, day, slots, cands):
    ctx = Ctx(st, day, slots)
    if POLICY == 'start':
        start_plan(st, ctx, cands)
    else:
        smart_plan(st, ctx, cands)
    if ctx.fired:
        import sys
        print('PLAN BUDGET FIRED day', day, 'slots', slots, 'pairs', len(cands), file=sys.stderr, flush=True)
    ups = []
    for did in sorted(ctx.chosen):
        for k in sorted(ctx.chosen[did]):
            ups.append({'deployment_id': did, 'ecosystem': k[0], 'package': k[1],
                        'version': ctx.chosen[did][k][0]})
    return ups


def commit(ctx, did, sol):
    cur = ctx.chosen.setdefault(did, {})
    ctx.fail.clear()
    cur.update(sol)
    mq = ctx.mrq.setdefault(did, {})
    new = []
    for k, (vs, vt) in sol.items():
        it = item(did, k, vt)
        if it not in ctx.selected:
            ctx.selected.add(it)
            new.append(it)
        for (r, lo, hi) in ctx.st.reqs.get((k, vt), ()):
            mq.setdefault(r, []).append((k, lo, hi))
    return new


def smart_plan(st, ctx, cands):
    day = ctx.day
    base = st.day_base(day)
    wf = st.rweight if VARIANT == 'look' else st.weight
    pinfo = {}

    def info(did, k):
        r = pinfo.get((did, k))
        if r is None:
            opens = [a for a in st.exp_by_dep.get(did, ()) if st.advs[a]['package'] == k]
            wr = {a: wf(did, a, day, st.exps[(did, a)]['fix_by']) for a in opens}
            r = pinfo[(did, k)] = (set(opens), wr, sum(wr.values()))
        return r

    def net_move(did, k, vt):
        openset, wr, wtot = info(did, k)
        cm = st.contain_map(k).get(vt, ())
        iw = newly = 0
        for a in cm:
            if a in openset:
                iw += wr[a]
            else:
                newly += base[a]
        return (wtot - iw) - NEWLY_W * st.deps[did]['criticality'] * newly

    items = list(cands.items())
    if len(items) > KEEPX * ctx.slots + 100:
        items.sort(key=lambda kv: -info(kv[0][0], kv[0][1])[2])
    need = sum(len(st.deps[d]['packages']) for d in {p[0] for p in cands})
    if ctx.slots >= need:
        # slots cannot bind: every deployment is planned on its own, and a deployment whose state
        # and whose world (releases, yanks, advisories) did not change keeps yesterday's answer
        wv = getattr(st, 'wver', 0)
        bydep = {}
        for (did, key), v in items:
            bydep.setdefault(did, []).append(((did, key), v))
        pc = st.__dict__.setdefault('plancache', {})
        for did in sorted(bydep):
            dv = st.deps[did].get('ver', 0)
            hit = pc.get(did)
            if hit is not None and hit[0] == wv and hit[1] == dv:
                commit(ctx, did, hit[2])
                continue
            for (pair, (opens, vers)) in bydep[did]:
                key = pair[1]
                scale = st.next_gap(did, day) ** GAP if GAP else 1.0
                vs3 = vers if len(vers) <= 3 else [vers[0], vers[-2], vers[-1]]
                best = sorted(((net_move(did, key, vt) * scale, vt, vs) for vt, vs in vs3), key=lambda x: (-x[0], x[1]))
                done = False
                for net, vt, vs in best:
                    root = {key: (vs, vt)}
                    if ctx.broken_inc(did, root) is None:
                        commit(ctx, did, root)
                        done = True
                        break
                if not done and time.time() - ctx.t0 < SOFT:
                    for net, vt, vs in best[:2]:
                        sols = ctx.solutions(did, {key: (vs, vt)}, False, limit=1)
                        if sols:
                            commit(ctx, did, sols[0])
                            break
            exact_fill(st, ctx, cands, net_move, only=did)
            if not ctx.late():
                pc[did] = (wv, dv, dict(ctx.chosen.get(did, {})))
        if os.environ.get('PLAN_DEBUG'):
            import sys
            print('PLAN', day, 'slots', ctx.slots, 'pairs', len(cands), 'indep total %.3f' % (time.time() - ctx.t0), file=sys.stderr, flush=True)
        return
    if ctx.slots >= len(cands):
        # room for every pair: no ranking is needed, only a good version for each
        for (did, key), (opens, vers) in items:
            if ctx.left() <= 0 or ctx.late():
                break
            scale = st.next_gap(did, day) ** GAP if GAP else 1.0
            vs3 = vers if len(vers) <= 3 else [vers[0], vers[-2], vers[-1]]
            best = []
            for vt, vs in vs3:
                best.append((net_move(did, key, vt) * scale, vt, vs))
            best.sort(key=lambda x: (-x[0], x[1]))
            done = False
            for net, vt, vs in best:
                root = {key: (vs, vt)}
                if ctx.extra_cost(root) <= ctx.left() and ctx.broken_inc(did, root) is None:
                    commit(ctx, did, root)
                    done = True
                    break
            if not done and not ctx.late() and time.time() - ctx.t0 < SOFT:
                for net, vt, vs in best[:2]:
                    sols = ctx.solutions(did, {key: (vs, vt)}, False, limit=1)
                    if sols:
                        commit(ctx, did, sols[0])
                        break
        ctx.t_opts = ctx.t_greedy = time.time() - ctx.t0
        exact_fill(st, ctx, cands, net_move)
        if os.environ.get('PLAN_DEBUG'):
            import sys
            print('PLAN', day, 'slots', ctx.slots, 'pairs', len(cands), 'rich total %.3f' % (time.time() - ctx.t0), file=sys.stderr, flush=True)
        return
    keep = KEEPX * ctx.slots + 100
    if len(items) > keep:
        items = items[:keep]
    sig_pairs = {}       # signature (frozenset of items) -> {pair: (net, solution)}
    pair_sigs = {}
    by_item = {}
    oc = st.__dict__.setdefault('optcache', {})
    wv = getattr(st, 'wver', 0)
    npairs = len(cands)
    for (did, key), (opens, vers) in items:
        scale = st.next_gap(did, day) ** GAP if GAP else 1.0
        dv = st.deps[did].get('ver', 0)
        hit = oc.get((did, key))
        nets = None
        if hit is not None and hit[0] == wv and hit[1] == dv:
            opts = hit[2]
            if hit[3] == day // 3:
                nets = hit[4]
        else:
            opts = []
            degraded = False
            mends = 0
            vcap = VCAP if npairs < 1200 else 4 if npairs < 2400 else 3
            if ctx.slots >= npairs:
                vcap = 3
            if len(vers) > vcap:
                vers = vers[:vcap // 3] + vers[-(vcap - vcap // 3):]
            if time.time() - ctx.t0 > SOFT:
                vers = vers[:1] + vers[-1:]
                degraded = True
            for vt, vs in reversed(vers):
                root = {key: (vs, vt)}
                if ctx.broken(did, root) is None:
                    sols = [root]
                elif mends >= 3 or time.time() - ctx.t0 > SOFT:
                    degraded = True
                    continue
                else:
                    mends += 1
                    sols = ctx.solutions(did, root, False, limit=2)
                for sol in sols:
                    opts.append((frozenset(item(did, k, v[1]) for k, v in sol.items()), sol))
            if not degraded and not ctx.late():
                oc[(did, key)] = [wv, dv, opts, -1, None]
        if nets is None:
            nets = [sum(net_move(did, k, v[1]) for k, v in sol.items()) for S, sol in opts]
            e = oc.get((did, key))
            if e is not None and e[2] is opts:
                e[3], e[4] = day // 3, nets
        for (S, sol), n0 in zip(opts, nets):
            net = n0 * scale
            sig_pairs.setdefault(S, {})[(did, key)] = (net, sol)
            pair_sigs.setdefault((did, key), []).append(S)
    for S in sig_pairs:
        for it in S:
            by_item.setdefault(it, set()).add(S)
    ctx.t_opts = time.time() - ctx.t0
    pending = set(pair_sigs)
    heap = []
    stamp = {}

    def refresh(S):
        mem = sig_pairs[S]
        val = 0.0
        n = 0
        for p, (net, _) in mem.items():
            if p in pending:
                val += net
                n += 1
        stamp[S] = stamp.get(S, 0) + 1
        if not n:
            return
        mc = len(S - ctx.selected)
        if mc == 0:
            pr = INF if val >= 0 else -1e18 + val
        else:
            pr = val / mc
        heapq.heappush(heap, (-pr, -val, sorted(map(str, S)), stamp[S], S))

    for S in sig_pairs:
        refresh(S)

    def finish(pair):
        pending.discard(pair)
        for S2 in pair_sigs.get(pair, ()):
            refresh(S2)

    while heap and not ctx.late():
        negpr, negval, _, stp, S = heapq.heappop(heap)
        if stp != stamp[S]:
            continue
        mc = len(S - ctx.selected)
        left = ctx.left()
        val = -negval
        if mc > left or (mc == 0 and val < 0 and left <= 0):
            continue
        members = sorted(((net, p, sol) for p, (net, sol) in sig_pairs[S].items() if p in pending),
                         key=lambda x: (-x[0], x[1]))
        applied = 0
        touched = set()
        for nonneg in (True, False):
            if not nonneg and applied:
                break
            for net, p, sol in members:
                if p not in pending or (nonneg and net < 0):
                    continue
                did = p[0]
                if len(S - ctx.selected) > ctx.left():
                    break
                cur = ctx.chosen.get(did, {})
                if any(k in cur and cur[k][1] != v[1] for k, v in sol.items()) or \
                        ctx.broken(did, {**cur, **sol}) is not None:
                    sig_pairs[S].pop(p, None)
                    continue
                new = commit(ctx, did, sol)
                applied += 1
                for k in sol:
                    pending.discard((did, k))
                    touched.update(pair_sigs.get((did, k), ()))
                for it in new:
                    touched.update(by_item.get(it, ()))
        for S2 in touched:
            if S2 is not S:
                refresh(S2)
        if applied:
            refresh(S)
    ctx.t_greedy = time.time() - ctx.t0
    # rule 4: whatever still fits, over sets of upgrades of one deployment
    exact_fill(st, ctx, cands, net_move)
    if os.environ.get('PLAN_DEBUG'):
        import sys
        print('PLAN', day, 'slots', ctx.slots, 'pairs', len(cands), 'opts %.3f greedy %.3f total %.3f' % (ctx.t_opts, ctx.t_greedy, time.time() - ctx.t0), file=sys.stderr, flush=True)


def exact_fill(st, ctx, cands, net_move, only=None):
    day = ctx.day
    dead = st.__dict__.setdefault('deadcache', {})
    changed = True
    while changed and ctx.left() > 0 and not ctx.late():
        changed = False
        order = sorted(cands if only is None else (p for p in cands if p[0] == only), key=lambda p: p)
        for (did, key) in order:
            if ctx.left() <= 0 or ctx.late():
                break
            if key in ctx.chosen.get(did, {}):
                continue
            sig = (getattr(st, 'wver', 0), st.deps[did].get('ver', 0),
                   frozenset((k, v[1]) for k, v in ctx.chosen.get(did, {}).items()))
            if dead.get((did, key)) == sig:
                continue
            vers = cands[(did, key)][1][::-1]
            clean = True
            found = False
            for vt, vs in vers:
                sols = ctx.solutions(did, {key: (vs, vt)}, True, limit=1)
                if sols:
                    commit(ctx, did, sols[0])
                    changed = found = True
                    break
                if ctx.pruned or ctx.aborted:
                    clean = False
            if not found and clean:
                dead[(did, key)] = sig


def start_plan(st, ctx, cands):
    """The stage-3 starting policy (spec "A starting policy"), for measurement."""
    day = ctx.day
    rows = []
    for (did, key), (opens, vers) in cands.items():
        for a in opens:
            rows.append((-st.weight(did, a, day, st.exps[(did, a)]['fix_by']), did, a, key))
    rows.sort()
    while not ctx.late():
        added = False
        for _, did, a, key in rows:
            if key in ctx.chosen.get(did, {}):
                continue
            ranges = st.advs[a]['ranges']
            for vt, vs in cands[(did, key)][1]:
                if any((lo is None or vt >= lo) and (hi is None or vt < hi) for lo, hi in ranges):
                    continue
                sol = {key: (vs, vt)}
                if ctx.extra_cost(sol) > ctx.left():
                    continue
                if ctx.broken(did, {**ctx.chosen.get(did, {}), **sol}) is not None:
                    continue
                commit(ctx, did, sol)
                added = True
                break
        if added:
            continue
        done = False
        for _, did, a, key in rows:
            if key in ctx.chosen.get(did, {}):
                continue
            ranges = st.advs[a]['ranges']
            for size in range(1, 6):
                for vt, vs in cands[(did, key)][1]:
                    if any((lo is None or vt >= lo) and (hi is None or vt < hi) for lo, hi in ranges):
                        continue
                    sols = ctx.solutions(did, {key: (vs, vt)}, True, limit=1, max_size=size)
                    if sols:
                        commit(ctx, did, sols[0])
                        done = True
                        break
                if done:
                    break
            if done:
                break
        if not done:
            break
