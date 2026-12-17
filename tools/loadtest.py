#!/usr/bin/env python3
"""Load test for the transmission side: every polling station reports, at once, over real HTTP.

  python tools/loadtest.py --db rehearsal.db --tokens tokens.csv --election tx2027 [--procs 2] [--threads 32] [--limit N] [--staged]

--staged sends each station's seats one at a time, President first (six submissions per station), as agents will on the night.

Use a COPY of a rehearsal database (manage.py rehearse) - this writes ~one submission per station.
It starts the server as a separate process, has simulated agents fetch their form and send clean results
(~55-80% turnout, ~1-2% spoilt, every seat counting the same ballots, so nothing is held), and then checks:
  * every submission was accepted exactly once,
  * /api/live says all stations are reporting,
  * national totals in /api/summary equal the sum of the numbers that were sent, seat by seat,
  * the hash chain over all submissions is intact.
Numbers reported are measured on whatever machine this runs on, and include the load generator's own cost.
"""
import argparse, csv, http.client, json, multiprocessing as mp, os, random, subprocess, sys, tempfile, threading, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def worker(args):
    port, rows, nthreads, seed, staged = args
    rnd = random.Random(seed)
    lat, sent, errs, statuses = [], {}, [], {}
    lock = threading.Lock()
    it = iter(rows)

    def run():
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        while True:
            with lock:
                row = next(it, None)
            if row is None:
                return
            code, token = row
            h = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
            try:
                t0 = time.perf_counter()
                conn.request("GET", "/api/agent/form", headers=h)
                r = conn.getresponse(); form = json.loads(r.read())
                t1 = time.perf_counter()
                if r.status != 200:
                    raise RuntimeError(f"form {r.status} {form}")
                reg = max(form["station"]["registered"] or 300, 50)
                cast = int(reg * rnd.uniform(0.55, 0.8))
                rej = int(cast * rnd.uniform(0.005, 0.02))
                valid = cast - rej
                results, mine = {}, {}
                for race in form["races"]:
                    ids = [c["id"] for c in race["candidates"]]
                    w = [rnd.random() ** 2 + 0.02 for _ in ids]          # uneven but never ~all for one candidate
                    s = sum(w)
                    votes = [int(valid * x / s) for x in w]
                    votes[0] += valid - sum(votes)
                    results[race["code"]] = {"votes": {str(i): v for i, v in zip(ids, votes)}, "rejected": rej}
                    mine[race["code"]] = mine.get(race["code"], 0) + valid
                batches = [[k] for k in results] if staged else [list(results)]      # staged: one seat per submission, in ballot order
                for n, seats in enumerate(batches):
                    body = json.dumps({"idem": f"lt-{code.replace('/', '-')}-{n}", "results": {k: results[k] for k in seats}})
                    t2 = time.perf_counter()
                    conn.request("POST", "/api/agent/submit", body=body, headers=h)
                    r = conn.getresponse(); out = json.loads(r.read())
                    t3 = time.perf_counter()
                    if r.status != 200:
                        raise RuntimeError(f"submit {r.status} {out}")
                    with lock:
                        lat.append((t1 - t0, t3 - t2))
                        statuses[out.get("status")] = statuses.get(out.get("status"), 0) + 1
                        if out.get("status") == "accepted":
                            for k in seats:
                                sent[k] = sent.get(k, 0) + mine[k]
            except Exception as e:                                     # noqa: BLE001 - a load test records everything
                with lock:
                    errs.append(f"{code}: {e}")
                conn.close(); conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)

    ts = [threading.Thread(target=run) for _ in range(nthreads)]
    [t.start() for t in ts]; [t.join() for t in ts]
    return lat, sent, errs, statuses


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0


def get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    c.request("GET", path); r = c.getresponse(); return json.loads(r.read())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True); ap.add_argument("--tokens", required=True); ap.add_argument("--election", default="tx2027")
    ap.add_argument("--procs", type=int, default=2); ap.add_argument("--threads", type=int, default=32)
    ap.add_argument("--limit", type=int, default=0); ap.add_argument("--port", type=int, default=8097)
    ap.add_argument("--staged", action="store_true")
    a = ap.parse_args()
    with open(a.tokens, newline="") as f:
        rows = [(r["station_code"], r["token"]) for r in csv.DictReader(f)]
    if a.limit:
        rows = rows[:a.limit]
    random.Random(1).shuffle(rows)                                     # stations do not report in order
    photos = tempfile.mkdtemp()
    env = dict(os.environ, KT_ADMIN_TOKEN="x" * 24)
    srv = subprocess.Popen([sys.executable, os.path.join(ROOT, "manage.py"), "--db", a.db, "serve", "--port", str(a.port)],
                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                get(a.port, "/api/health"); break
            except OSError:
                time.sleep(0.1)
        before = get(a.port, "/api/live?election=" + a.election)
        print(f"stations in database: {before['stations_total']:,}; sending {len(rows):,} submissions "
              f"({a.procs} processes x {a.threads} threads)")
        chunks = [rows[i::a.procs] for i in range(a.procs)]
        # a poller hits the public pages while the flood runs, as the public would
        stop, poll_lat = threading.Event(), []

        def poll():
            while not stop.is_set():
                t = time.perf_counter(); get(a.port, "/api/live?election=" + a.election); get(a.port, "/api/summary?election=" + a.election)
                poll_lat.append(time.perf_counter() - t); time.sleep(0.5)
        pt = threading.Thread(target=poll); pt.start()
        t0 = time.perf_counter()
        with mp.Pool(a.procs) as pool:
            outs = pool.map(worker, [(a.port, c, a.threads, i, a.staged) for i, c in enumerate(chunks)])
        wall = time.perf_counter() - t0
        stop.set(); pt.join()
        lat = [x for o in outs for x in o[0]]; errs = [e for o in outs for e in o[2]]
        sent, statuses = {}, {}
        for o in outs:
            for k, v in o[1].items():
                sent[k] = sent.get(k, 0) + v
            for k, v in o[3].items():
                statuses[k] = statuses.get(k, 0) + v
        n = len(lat)
        print(f"\nfinished {n:,} submissions from {len(rows):,} stations in {wall:.1f}s  ->  {n / wall:,.0f} submissions/s "
              f"(each with a form fetch)")
        print(f"submit latency  p50 {pct([x[1] for x in lat], .5)*1000:.0f} ms   p95 {pct([x[1] for x in lat], .95)*1000:.0f} ms   "
              f"p99 {pct([x[1] for x in lat], .99)*1000:.0f} ms")
        print(f"form latency    p50 {pct([x[0] for x in lat], .5)*1000:.0f} ms   p95 {pct([x[0] for x in lat], .95)*1000:.0f} ms")
        if poll_lat:
            print(f"public page refresh while flooded (live+summary): p50 {pct(poll_lat, .5)*1000:.0f} ms  p95 {pct(poll_lat, .95)*1000:.0f} ms "
                  f"over {len(poll_lat)} polls")
        print(f"statuses: {statuses}   errors: {len(errs)}")
        for e in errs[:5]:
            print("  ", e)
        # ---- verification
        ok = True
        time.sleep(2.5)                                                # public reads are cached for ~2 s
        live = get(a.port, "/api/live?election=" + a.election)
        per = 6 if a.staged else 1
        good = live["reporting"] == len(rows) and statuses.get("accepted", 0) == len(rows) * per
        print(f"\n[{'ok' if good else 'FAIL'}] /api/live reports {live['reporting']:,} of {live['stations_total']:,} stations "
              f"(accepted submissions sent: {statuses.get('accepted', 0):,}), held {live['held']}")
        ok &= good
        for sd in live.get("seats", []):
            g2 = sd["reporting"] == len(rows)
            ok &= g2
            print(f"[{'ok' if g2 else 'FAIL'}] {sd['name']:<34} stations counted {sd['reporting']:>7,}")
        got = {r["code"]: r["votes"] for r in get(a.port, "/api/summary?election=" + a.election)}
        for code in sorted(sent):
            g = got.get(code, 0)
            good = g == sent[code]
            ok &= good
            print(f"[{'ok' if good else 'FAIL'}] {code:<10} national total {g:>12,}   sum of what agents sent {sent[code]:>12,}")
    finally:
        srv.terminate(); srv.wait(10)
    import core, transmit
    con = core.connect(a.db)
    good, msg = transmit.verify_submissions(con)
    print(f"[{'ok' if good else 'FAIL'}] hash chain: {msg}")
    ok &= good
    per = 6 if a.staged else 1
    dup = con.execute("SELECT COUNT(*) FROM (SELECT agent_id FROM submissions GROUP BY agent_id HAVING COUNT(*)>?)", (per,)).fetchone()[0]
    print(f"[{'ok' if dup == 0 else 'FAIL'}] stations with more than {per} submission(s): {dup}")
    ok &= dup == 0 and not errs
    con.close()
    print("\nPASS" if ok else "\nFAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
