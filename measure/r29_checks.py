"""Checks for the reservation and real-CPU counting (consult round 16, Sonnet 5.5 + Sol 6.2, 2026-12-17).

The owner saw 87 requests wait behind one 3 GB request while most of the CPU sat idle: `decide()` kept strict
order whenever the first request was short of CPU tokens, and tokens were counted as booked, not as used. Now the
first request that cannot start gets a reserved start time (within the running work's hard time limits) and a
later run may start only if it ends before then or fits beside it; tokens follow measured use (quarter tokens),
bounded by a booked-burst limit and a machine-busy stop. One check per failure mode the consult named.

    python measure/r29_checks.py [path/to/loadq.py]
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

import scratch  # noqa: F401  (throwaway LOADQ_HOME and Claude settings before loadq is loaded)

SRC = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "..", "src", "loadq.py"))
spec = importlib.util.spec_from_file_location("lq_r29", SRC)
lq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lq)
res: list[bool] = []


def check(name, ok, detail=""):
    res.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:300]}]" if detail else ""), flush=True)


NOW = 1_000_000.0  # wall clock; awake clock below is separate so standby can be modelled
ANOW = 500_000.0
cfg = dict(lq.DEFAULTS)


def W(i, cpu=1, mem=1024, waited=60.0, kind="task", ttl=3600.0, prio=1):
    return {"id": i, "cpu": cpu, "mem": mem, "prio": prio, "t_enq": NOW - waited, "a_enq": ANOW - waited, "grp": "g" + i,
            "label": "L" + i, "kind": kind, "ttl_s": ttl}


def R(i, cpu=1.0, mem=1024, ran=600.0, booked=None, ttl=3600.0, peak=None, kind="task"):
    r = {"id": i, "cpu": cpu, "mem": mem, "grp": "r" + i, "t_start": NOW - ran, "a_start": ANOW - ran, "kind": kind,
         "ttl_s": ttl, "booked": booked}
    if peak is not None:
        r["peak_mb"] = peak
    return r


def run(waiting, running, pres, c=None, now=NOW, anow=ANOW):
    why: dict = {}
    go = lq.decide(waiting, running, c or cfg, dict({"commit_ratio": 1.0, "headroom_mb": 50_000}, **pres), now, why,
                   anow=anow)
    return go, why


has_new = hasattr(lq, "CHARGE_STEP")

# ---- 1. the measured case: 18 runs booked 17 tokens, using ~0.25 each; a 3-token 3138 MB head; 87 small behind it
running = [R(f"r{i}", cpu=0.25, booked=1, ran=900 + 60 * i) for i in range(17)]
waiting = [W("head", cpu=3, mem=3138, waited=6000)] + [W(f"s{i:02d}", waited=3000 - i) for i in range(87)]
go, why = run(waiting, running, {"avail_mb": 6000})
check("live case: counting real use (17 booked, ~4 used), the large request starts at once",
      "head" in go, f"{len(go)} started; head: {why.get('head', '')[:160]}")
check("live case: the small ones then wait on the booked-burst limit (20 booked = 2x 10), not on idle tokens",
      "CPU booked" in why.get("s00", ""), why.get("s00", "")[:200])
go, why = run(waiting, running, {"avail_mb": 2697})  # the live memory: the head is short of memory too
check("live case: control - short of memory, it gets a start time and nothing starts that would take its memory",
      "head" not in go and "reserved" in why.get("head", "") and len(go) < 87, f"{len(go)} started; {why.get('head', '')[:160]}")

# ---- 2. strict order is gone: a CPU-held head no longer stops a run that fits beside it
go, why = run([W("a", cpu=4, waited=120), W("b", waited=60)], [R("r1", cpu=8, booked=8)], {"avail_mb": 20000})
check("reservation: a run that fits beside the CPU-held head starts", go == ["b"] and "reserved" in why.get("a", ""),
      json.dumps(why)[:240])
go, why = run([W("a", cpu=6, waited=120), W("b", waited=60)],
              [R("r1", cpu=4, booked=4), R("r2", cpu=2, booked=2, ran=3000)], {"avail_mb": 20000})
check("reservation: control - a run that would take the head's tokens when it starts waits",
      go == [] and why.get("b", "").startswith("behind a"), json.dumps(why)[:240])

# ---- 3. a run that ends before the reserved start time passes even when nothing is left over
go, why = run([W("a", cpu=6, waited=120), W("q", kind="quick", ttl=300, mem=256, waited=60)],
              [R("r1", cpu=4, booked=4, ran=100), R("r2", cpu=2, booked=2, ran=3000)], {"avail_mb": 20000})
check("reservation: a quick run that ends before the head's start passes it", go == ["q"], json.dumps(why)[:240])
go, why = run([W("a", cpu=6, waited=120), W("t", ttl=3600, waited=60)],
              [R("r1", cpu=4, booked=4, ran=100), R("r2", cpu=2, booked=2, ran=3000)], {"avail_mb": 20000})
check("reservation: control - a full-length run with nothing left over waits", go == [], json.dumps(why)[:240])

# ---- 4. waited long: only runs that end before the start time pass
go, why = run([W("a", cpu=4, waited=6000), W("b", waited=60)], [R("r1", cpu=8, booked=8)], {"avail_mb": 20000})
check("starvation guard: after reserve_strict_s only runs that end before the head's start pass",
      go == [] and "only runs that end before then" in why.get("a", ""), json.dumps(why)[:240])
go, why = run([W("a", cpu=4, waited=6000), W("q", kind="quick", ttl=300, mem=256)], [R("r1", cpu=8, booked=8)],
              {"avail_mb": 20000})
check("starvation guard: control - a quick run still passes", go == ["q"], json.dumps(why)[:240])

# ---- 5. two large requests: one reservation; the second cannot take the first's memory
go, why = run([W("A", cpu=2, mem=6000, waited=200), W("B", cpu=1, mem=5000, waited=100)],
              [R("r1", cpu=2, mem=6000, booked=2)], {"avail_mb": 7000})
check("two large: the second does not take the memory the first is waiting for",
      go == [] and "reserved" in why.get("A", "") and "behind A" in why.get("B", ""), json.dumps(why)[:240])

# ---- 6. memory held outside the queue: no start time can be promised -> small lane runs pass, medium wait
go, why = run([W("big", mem=7000, waited=300), W("mid", mem=2500), W("sm", mem=500)],
              [R("r1", mem=500, booked=1)], {"avail_mb": 6000})
check("outside memory: small lane runs pass a request no ending run can make room for; medium ones wait",
      "sm" in go and "mid" not in go and "held by memory" in why.get("big", ""), json.dumps(why)[:300])
go, why = run([W("big", mem=7000, waited=8000), W("mid", mem=2500)], [R("r1", mem=500, booked=1)], {"avail_mb": 6000})
check("outside memory: after hold_max_s it holds nobody back", "mid" in go, json.dumps(why)[:240])

# ---- 7. idle runs that wake together: the booked-burst bound
idle = [R(f"i{i}", cpu=0.25, booked=1) for i in range(20)]  # 20 booked, 5 used
go, why = run([W("n")], idle, {"avail_mb": 20000})
check("burst bound: with booked tokens at 2x the limit nothing new starts, however idle",
      go == [] and "CPU booked" in why.get("n", ""), json.dumps(why)[:240])
go, why = run([W("n")], idle[:12], {"avail_mb": 20000})
check("burst bound: control - below it, real use counts (12 booked, 3 used: it starts)", go == ["n"], json.dumps(why)[:240])

# ---- 8. machine busy: otherwise-admissible runs wait; a held run keeps its own reason; nothing-running still runs
go, why = run([W("n")], [R("r1", cpu=1, booked=1)], {"avail_mb": 20000, "busy": 0.9})
check("busy stop: at 90% machine CPU a run that would start waits, saying so", go == [] and "busy" in why.get("n", ""),
      json.dumps(why)[:240])
go, why = run([W("n")], [], {"avail_mb": 20000, "busy": 0.95})
check("busy stop: control - with nothing running the progress guarantee still starts one", go == ["n"], json.dumps(why))
go, why = run([W("n")], [R("r1", cpu=1, booked=1)], {"avail_mb": 20000, "busy": 0.5})
check("busy stop: control - at 50% it starts", go == ["n"])

# ---- 9. standby: the awake clock decides the reservation, not the wall clock
go1, why1 = run([W("a", cpu=4, waited=120), W("b", waited=60)], [R("r1", cpu=8, booked=8)], {"avail_mb": 20000})
go2, why2 = run([W("a", cpu=4, waited=120), W("b", waited=60)], [R("r1", cpu=8, booked=8)], {"avail_mb": 20000},
                now=NOW + 8 * 3600)
check("standby: 8 h of wall time with no awake time changes neither the start time nor the decision",
      go1 == go2 and why1.get("a") == why2.get("a"), (why1.get("a", "")[:90], why2.get("a", "")[:90]))

# ---- 10. a head that can never fit is not a reservation (an impossible request does not hold the line for 60 min)
go, why = run([W("huge", mem=900_000, waited=300), W("b")], [R("r1", booked=1)], {"avail_mb": 20000})
check("impossible request: it takes no reservation; the next run starts", go == ["b"], json.dumps(why)[:240])

# ---- 11. older-copy rows (no booking recorded) count at their charge
go, why = run([W("n")], [{k: v for k, v in R(f"o{i}", cpu=1).items() if k != "booked"} for i in range(9)],
              {"avail_mb": 20000})
check("older rows: a row with no booking counts its charge (9 of 10 used: one more starts)", go == ["n"], json.dumps(why)[:200])

# ---- 12. the live charge: quarter tokens, never under 0.25, held in its first minutes and on a saturated machine
nc = lq.next_charge
check("charge: a run using 0.05 cores is charged a quarter token, not a whole one",
      has_new and nc(1, 0.05, 1, 0.3, 900) == 0.25, nc(1, 0.05, 1, 0.3, 900) if has_new else "no CHARGE_STEP")
check("charge: control - it rises to its measured use (+25%) in quarter steps", has_new and nc(1, 1.5, 4, 0.3, 900) == 2,
      nc(1, 1.5, 4, 0.3, 900) if has_new else "")
check("charge: held at its booking in the first 5 minutes", has_new and nc(1, 0.05, 1, 0.3, 120) == 1,
      nc(1, 0.05, 1, 0.3, 120) if has_new else "")
check("charge: held while the machine is saturated", has_new and nc(1, 0.05, 1, 0.95, 900) == 1,
      nc(1, 0.05, 1, 0.95, 900) if has_new else "")


# ---- 13. the property over time: the reserved request starts by its start time while small requests keep arriving
def simulate(minutes=75):
    """One-minute ticks of awake time: runs end at their time limit, two small requests arrive every minute."""
    t = 0.0
    running_ = [R(f"r{i}", cpu=1, booked=1, ran=600 + 180 * i) for i in range(10)]
    waiting_ = [W("head", cpu=4, mem=3000, waited=4000)]
    n = 0
    reserved_t, started_at = None, None
    for _ in range(minutes):
        for _k in range(2):
            n += 1
            waiting_.append(dict(W(f"n{n}", waited=0), t_enq=NOW + t, a_enq=ANOW + t))
        go_, why_ = run(waiting_, running_, {"avail_mb": 6000}, now=NOW + t, anow=ANOW + t)
        if reserved_t is None and "reserved: starts within ~" in why_.get("head", ""):
            reserved_t = t + 60 * int(why_["head"].split("starts within ~")[1].split(" min")[0])
        for i_ in go_:
            w_ = next(x for x in waiting_ if x["id"] == i_)
            waiting_.remove(w_)
            running_.append(dict(R(i_, cpu=w_["cpu"], mem=w_["mem"], booked=w_["cpu"], ran=0, ttl=w_["ttl_s"]),
                                 t_start=NOW + t, a_start=ANOW + t))
            if i_ == "head":
                started_at = t
        t += 60
        running_ = [r for r in running_ if (ANOW + t) - r["a_start"] < r["ttl_s"]]
        if started_at is not None:
            break
    return reserved_t, started_at, n


rt, st, n_ = simulate()
check("over time: the reserved request starts no later than its promised start time, small ones arriving every minute",
      st is not None and rt is not None and st <= rt + 60, f"promised at {rt} s, started at {st} s, {n_} small arrived")

# ---- 14. the CPU-token limit can be set, up to the logical processors (owner 2026-12-17)
import contextlib
import io


def cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = lq.main(argv)
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


has_cmd = hasattr(lq, "cmd_set_tokens")
rc, out, err = cli(["set-tokens", str(lq.NCPU)]) if has_cmd else (None, "", "no set-tokens")
check("set-tokens: the logical-processor count is accepted and saved", rc == 0 and lq.config()["cpu_tokens"] == lq.NCPU,
      (rc, out[:120], err[:120]))
rc, out, err = cli(["set-tokens", str(lq.NCPU + 1)]) if has_cmd else (None, "", "")
check("set-tokens: control - more than the logical processors is refused, the setting unchanged",
      rc == 2 and lq.config()["cpu_tokens"] == lq.NCPU, (rc, err[:120]))
rc, out, err = cli(["set-tokens", "0"]) if has_cmd else (None, "", "")
check("set-tokens: control - zero is refused", rc == 2, (rc, err[:120]))
rc, out, err = cli(["status", "--json", "--fast"])
check("status --json: says how many logical processors there are (the window's maximum)",
      rc == 0 and json.loads(out).get("ncpu") == lq.NCPU, out[:80])

# ---- 15. a zero is a time: no `x or time.time()` defaulting (review 2026-12-17, the since() bug class)
import re as _re
src_text = open(SRC, encoding="utf-8").read()
bad = [ln.strip() for ln in src_text.splitlines()
       if _re.search(r"\bor time\.time\(\)\s*\)?\s*$|now = now or |\bor now\b", ln)]
check("time defaults: no time value falls back with `or` (a 0.0 time would be replaced)", not bad, bad[:3])

# ---- 16. review 2026-12-17: the burst bound counts a charge that rose above its booking
# two runs booked 1 now charged 4 each, three booked 4.5 now idle at 0.25: 8.75 used, so CPU alone lets one more in;
# bookings alone sum 15.5 (under the 2x 10 bound), but counting each at the larger of booking and charge it is 21.5
risen = [R(f"u{i}", cpu=4, booked=1) for i in range(2)] + [R(f"v{i}", cpu=0.25, booked=4.5) for i in range(3)]
go, why = run([W("n")], risen, {"avail_mb": 20000})
check("burst bound: a charge risen above its booking counts at the charge (21.5 > 2x 10; bookings alone 15.5)",
      go == [] and "CPU booked" in why.get("n", ""), json.dumps(why)[:240])

# ---- 17. review 2026-12-17: a big request held only by the busy stop takes no reservation
go, why = run([W("big", mem=6000, waited=4000), W("s", waited=60)], [R("r1", cpu=1, booked=1)],
              {"avail_mb": 30000, "busy": 0.9})
check("busy stop: a big request held only by machine CPU takes no reservation (it says busy, no start time)",
      "reserved" not in why.get("big", "") and "busy" in why.get("big", "") and "behind" not in why.get("s", ""),
      json.dumps(why)[:300])

# ---- 18. review 2026-12-17: analyze() treats a 0.0 enqueue time as a time
f = lq.analyze({"config": dict(cfg), "pressure": {"avail_mb": 20000},
                "leases": [{"id": "z", "state": "wait", "label": "z", "t_enq": 0.0, "cpu": 1, "mem": 512}]}, NOW)
check("analyze: a run enqueued at time 0.0 counts as a long wait", any(x["kind"] == "long_wait" for x in f),
      [x["kind"] for x in f])

# ---- 19. the grace before a charge may fall is a setting (charge_grace_s), read by the runner
import inspect as _inspect
has_grace = "grace" in _inspect.signature(lq.next_charge).parameters and "charge_grace_s" in lq.DEFAULTS
check("charge: the grace is the setting charge_grace_s (default 300 s); a shorter one lets an idle charge fall sooner",
      has_grace and lq.DEFAULTS["charge_grace_s"] == 300 and nc(8, 0.0, 8, 0.2, 30) == 8
      and nc(8, 0.0, 8, 0.2, 30, grace=20) == 0.25, has_grace)

print(f"\n{sum(res)}/{len(res)} pass")
sys.exit(0 if all(res) else 1)
