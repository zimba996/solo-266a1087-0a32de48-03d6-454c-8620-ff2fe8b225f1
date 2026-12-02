#!/usr/bin/env python3
"""End-to-end race demo for the buffer-pool eviction fix (over HTTP).

It drives the real FastAPI service with client-side threads and a small
injected disk delay so an eviction flush stays in flight long enough for the
concurrent PUT to the victim page to interleave. For every round it checks the
invariant from the reported bug::

    GET /pages/<victim>  must return the exact revision + text that the
    concurrent PUT /pages/<victim> returned, and the capacity-trigger PUT to
    the new page must succeed while the disk is healthy.

It then exercises the flush-failure interleaving: the capacity request gets
HTTP 503, the concurrent victim PUT still succeeds and its update is preserved;
after disk recovery the replacement succeeds.

Usage:
    python demo_race.py --base-url http://localhost:8000 [--rounds 12]

Requires httpx (``pip install httpx``; it is in requirements-dev.txt).
Start the service first with ``docker compose up --build`` (or run uvicorn
locally as described in README.md).
"""

from __future__ import annotations

import argparse
import random
import threading
import time

import httpx


def _put(cli: httpx.Client, path: str, text: str):
    return cli.put(path, json={"text": text})


def main(base_url: str, rounds: int) -> int:
    rng = random.Random(20261202)
    suffix = f"{int(time.time())}-{rng.randint(1000, 9999)}"
    failures: list[str] = []

    with httpx.Client(base_url=base_url, timeout=60.0) as cli:
        health = cli.get("/health")
        if health.status_code != 200:
            print(f"service at {base_url} is not healthy: {health.status_code} {health.text}")
            return 2
        cap = cli.get("/stats").json()["max_cached_pages"]
        print(f"service healthy; BP_MAX_CACHED_PAGES={cap}; suffix={suffix}")

        # Slow disk widens the eviction-flush window for the race rounds.
        cli.post("/admin/faults", json={"delay_seconds": 0.15, "fail": False})

        print(f"\n=== {rounds} eviction-vs-PUT interleaving rounds (healthy disk) ===")
        for r in range(rounds):
            victim = f"race-v-{suffix}-{r}"
            trigger = f"race-t-{suffix}-{r}"
            payload = f"WIN-{suffix}-{r}-{rng.randint(0, 10**6)}"

            # Victim with a durable base revision and a dirty current revision
            # so that selecting it for eviction performs a (slow) disk write.
            _put(cli, f"/pages/{victim}", f"base-{r}")
            cli.post(f"/pages/{victim}/flush")
            _put(cli, f"/pages/{victim}", f"dirty-base-{r}")

            barrier = threading.Barrier(2)
            box: dict = {}

            def trigger_req() -> None:
                barrier.wait()
                try:
                    resp = _put(cli, f"/pages/{trigger}", f"trigger-{r}")
                    box["trigger"] = (resp.status_code, resp.json())
                except Exception as exc:  # noqa: BLE001
                    box["trigger"] = ("EXC", repr(exc))

            def victim_req() -> None:
                barrier.wait()
                try:
                    resp = _put(cli, f"/pages/{victim}", payload)
                    box["victim"] = (resp.status_code, resp.json())
                except Exception as exc:  # noqa: BLE001
                    box["victim"] = ("EXC", repr(exc))

            t1 = threading.Thread(target=trigger_req)
            t2 = threading.Thread(target=victim_req)
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)

            g = cli.get(f"/pages/{victim}")
            gj = g.json() if g.status_code == 200 else {}
            t_status, t_body = box.get("trigger", ("MISSING", None))
            v_status, v_body = box.get("victim", ("MISSING", None))

            ok = (
                t_status == 200
                and v_status == 200
                and g.status_code == 200
                and isinstance(v_body, dict)
                and gj.get("revision") == v_body.get("revision")
                and gj.get("text_utf8") == payload
            )
            mark = "OK " if ok else "BAD"
            print(
                f"[{mark}] round {r:02d}: trigger PUT={t_status} "
                f"victim PUT={v_status} rev={v_body.get('revision') if isinstance(v_body, dict) else v_body} "
                f"-> GET rev={gj.get('revision')} text={gj.get('text_utf8')!r}"
            )
            if not ok:
                failures.append(
                    f"round {r}: trigger={t_status}:{t_body} victim={v_status}:{v_body} "
                    f"get={g.status_code}:{gj}"
                )

        cli.post("/admin/faults", json={"delay_seconds": 0})

        print("\n=== flush failure during an interleaving ===")
        fv = f"fail-v-{suffix}"
        overflow = f"fail-over-{suffix}"
        win_payload = f"FAIL-VICTIM-WIN-{suffix}"
        # Healthy setup: durable base + dirty revision.
        _put(cli, f"/pages/{fv}", "fail-base")
        cli.post(f"/pages/{fv}/flush")
        _put(cli, f"/pages/{fv}", "fail-dirty")

        cli.post("/admin/faults", json={"fail": True})
        # Make every cached page dirty so any replacement flush really writes.
        for pid in cli.get("/stats").json()["cached_page_ids"]:
            _put(cli, f"/pages/{pid}", "forced-dirty")

        barrier = threading.Barrier(2)
        fbox: dict = {}

        def overflow_req() -> None:
            barrier.wait()
            resp = _put(cli, f"/pages/{overflow}", "overflow")
            fbox["overflow"] = (resp.status_code, resp.json())

        def victim_req() -> None:
            barrier.wait()
            resp = _put(cli, f"/pages/{fv}", win_payload)
            fbox["victim"] = (resp.status_code, resp.json())

        ta = threading.Thread(target=overflow_req)
        tb = threading.Thread(target=victim_req)
        ta.start()
        tb.start()
        ta.join(timeout=30)
        tb.join(timeout=30)

        o_status, o_body = fbox["overflow"]
        v_status, v_body = fbox["victim"]
        gv = cli.get(f"/pages/{fv}").json()
        stats = cli.get("/stats").json()
        fail_ok = (
            o_status == 503
            and "replacement failed" in str(o_body.get("detail", ""))
            and v_status == 200
            and gv["text_utf8"] == win_payload
            and gv["revision"] == v_body["revision"]
            and stats["cached_pages"] == cap
            and fv in stats["cached_page_ids"]
        )
        print(
            f"[{'OK ' if fail_ok else 'BAD'}] overflow PUT -> {o_status} "
            f"detail={o_body.get('detail') if isinstance(o_body, dict) else o_body}"
        )
        print(
            f"[{'OK ' if fail_ok else 'BAD'}] concurrent victim PUT -> {v_status} "
            f"rev={v_body.get('revision') if isinstance(v_body, dict) else v_body}; "
            f"GET text={gv['text_utf8']!r} rev={gv['revision']}; "
            f"stats cached={stats['cached_pages']}/{cap}"
        )
        if not fail_ok:
            failures.append(f"failure phase mismatch: overflow={o_status} {o_body}; "
                            f"victim={v_status} {v_body}; get={gv}; stats={stats}")

        print("\n=== disk recovery: retry the blocked replacement ===")
        cli.post("/admin/faults", json={"fail": False})
        retry = _put(cli, f"/pages/{overflow}", "overflow-retry")
        print(f"[{'OK ' if retry.status_code == 200 else 'BAD'}] retry overflow PUT -> {retry.status_code}")
        if retry.status_code != 200:
            failures.append(f"recovery retry failed: {retry.status_code} {retry.text}")
        # Flush the failure-phase victim so a restart over the same volume reads it.
        cli.post(f"/pages/{fv}/flush")
        final_v = cli.get(f"/pages/{fv}").json()
        if final_v["text_utf8"] != win_payload:
            failures.append(f"final victim content {final_v['text_utf8']!r} != {win_payload!r}")

        print("\n=== restart durability check (manual) ===")
        rp = f"restart-race-{suffix}"
        _put(cli, f"/pages/{rp}", "restart-v1")
        cli.post(f"/pages/{rp}/flush")
        _put(cli, f"/pages/{rp}", "restart-RACE-VERSION")
        cli.post(f"/pages/{rp}/flush")
        print(f"prepared {rp} with text='restart-RACE-VERSION' rev=2 (flushed)")
        print("restart the service keeping the data volume, then run:")
        print(f"  docker compose restart bufferpool")
        print(f"  curl -s {base_url}/pages/{rp} | jq '{{revision, flushed_revision, text_utf8}}'")
        print("expected: revision=2, flushed_revision=2, text_utf8='restart-RACE-VERSION'")

    print()
    if failures:
        print(f"DEMO FAILED with {len(failures)} problem(s):")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL RACE CHECKS PASSED: healthy-disk interleavings never lost a PUT revision;")
    print("the failed-eviction interleaving returned 503 to the capacity request while")
    print("preserving the concurrent victim update; recovery succeeded.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--rounds", type=int, default=12)
    args = parser.parse_args()
    raise SystemExit(main(args.base_url, args.rounds))
