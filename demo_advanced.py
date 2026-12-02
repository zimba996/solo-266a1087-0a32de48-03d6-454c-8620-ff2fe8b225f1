"""Focused demo: slow disk, same-page rewrite during flush, replacement failure.

Usage (after starting the API):
    python demo_advanced.py --base-url http://localhost:8000

This uses real background threads on the client side so the timing
guarantees are visible directly: a flush stuck on a slow disk neither blocks
a same-page rewrite nor blocks access to other cached pages.
"""

from __future__ import annotations

import argparse
import json
import threading
import time

import httpx


def pretty(title: str, payload) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def main(base_url: str) -> None:
    suffix = str(int(time.time()))
    with httpx.Client(base_url=base_url, timeout=30) as cli:
        pretty("health", cli.get("/health").json())
        cap = cli.get("/stats").json()["max_cached_pages"]

        # ---- slow disk --------------------------------------------------
        cli.post("/admin/faults", json={"delay_seconds": 3})
        page = f"adv-{suffix}"
        cli.put(f"/pages/{page}", json={"text": "v1"})
        box: dict = {}

        def flush_in_background() -> None:
            box["flush"] = cli.post(f"/pages/{page}/flush").json()

        t = threading.Thread(target=flush_in_background)
        t.start()
        time.sleep(1)  # let the flush enter the slow disk write

        start = time.monotonic()
        write_resp = cli.put(f"/pages/{page}", json={"text": "v2"}).json()
        elapsed = time.monotonic() - start
        print(f"\n[slow disk] same-page rewrite returned in {elapsed:.3f}s "
              f"(flush itself takes ~3s)")
        pretty("rewrite while flushing (revision advances, flush still pending)", write_resp)
        t.join()
        pretty("flush result: only rev 1 acknowledged durable", box["flush"])
        pretty("page state after flush", cli.get(f"/pages/{page}").json())
        cli.post("/admin/faults", json={"delay_seconds": 0})

        # ---- failing disk ----------------------------------------------
        cli.post("/admin/faults", json={"fail": True})
        r = cli.post(f"/pages/{page}/flush")
        pretty("flush on failing disk -> 507, page stays dirty",
               {"status": r.status_code, "body": r.json()})

        # Make every cached page dirty so eviction always needs a real write.
        for pid in cli.get("/stats").json()["cached_page_ids"]:
            cli.put(f"/pages/{pid}", json={"text": f"dirty-{pid}"})

        for i in range(cap):
            cli.put(f"/pages/adv-fill-{suffix}-{i}", json={"text": f"f{i}"})
        r = cli.put(f"/pages/adv-overflow-{suffix}", json={"text": "boom"})
        pretty(f"cache full ({cap}); replacement flush fails -> 503, victim preserved",
               {"status": r.status_code, "body": r.json(),
                "stats": cli.get("/stats").json()})

        cli.post("/admin/faults", json={"fail": False})
        ok = cli.put(f"/pages/adv-overflow-{suffix}", json={"text": "boom"})
        pretty("after disk recovery the replacement succeeds",
               {"status": ok.status_code, "body": ok.json(),
                "stats": cli.get("/stats").json()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    main(parser.parse_args().base_url)
