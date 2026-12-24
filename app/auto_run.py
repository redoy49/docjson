"""Auto-loop runner: repeatedly runs free_llm_extract batches until pages finish or quota/rate limit hits.

Usage:
    python app/auto_run.py                      # batch=10, delay=4.5s, no page cap
    python app/auto_run.py --batch 10 --max-pages 200
    python app/auto_run.py --retry-failed       # re-run previously failed pages
"""

import argparse
import json
import time

from free_llm_extract import run_batch
from queue_manager import get_status


def main() -> None:
    ap = argparse.ArgumentParser(description="Auto-loop Gemini extractor")
    ap.add_argument("--dataset", type=str, default="default", help="Dataset profile or folder under question-sources/")
    ap.add_argument("--layout", type=str, default=None, choices=["auto", "two_column", "single_column"], help="Page layout override (auto detects per page)")
    ap.add_argument("--batch", type=int, default=0, help="Pages per batch (0 = auto: 25 for bcs_10_50, 10 for default)")
    ap.add_argument("--pages-per-call", type=int, default=None, help="Pages per API call (default: 5 for bcs_10_50, 1 for default)")
    ap.add_argument("--max-pages", type=int, default=0, help="Stop after this many OK pages (0 = no cap)")
    ap.add_argument("--delay", type=float, default=1.5, help="Seconds between requests per key")
    ap.add_argument("--pause", type=float, default=3.0, help="Seconds to rest between batches")
    ap.add_argument("--api-key", type=str, default=None)
    ap.add_argument("--api-keys", type=str, default=None, help="Comma-separated Gemini API keys for parallel workers")
    ap.add_argument("--model", type=str, default=None)
    ap.add_argument("--retry-failed", action="store_true")
    args = ap.parse_args()

    batch_size = args.batch if args.batch > 0 else (10 if args.dataset == "default" else 25)

    total_ok = 0
    total_failed = 0
    batch_no = 0
    retired_keys: set[str] = set()
    all_exhausted = False

    while True:
        batch_no += 1
        print(f"\n=== Batch {batch_no} (ok so far: {total_ok}, failed: {total_failed}) ===", flush=True)

        result = run_batch(
            limit=batch_size,
            api_key=args.api_key,
            model=args.model,
            delay=args.delay,
            retry_failed=args.retry_failed and batch_no == 1,
            dry_run=False,
            dataset=args.dataset,
            api_keys=args.api_keys,
            pages_per_call=args.pages_per_call,
            skip_keys=retired_keys,
            layout=args.layout,
        )

        retired_keys.update(result.get("retired_keys", []))

        if "pages_ok" not in result:
            print(result.get("message", "Nothing left to process."), flush=True)
            break

        ok = result["pages_ok"]
        failed = result["pages_failed"]
        total_ok += ok
        total_failed += failed

        if result.get("all_keys_exhausted"):
            all_exhausted = True
            print("\nসবগুলো API key-এর quota/permission শেষ হয়েছে। থামছি — পরে নতুন key দিয়ে আবার চালান।", flush=True)
            break

        # Whole batch failed -> most likely daily quota / rate limit / bad key. Stop to avoid marking more pages failed.
        if ok == 0 and failed > 0:
            print("\nপুরো batch fail হয়েছে (সম্ভবত quota/rate limit)। থামছি। পরে --retry-failed দিয়ে আবার চালান।", flush=True)
            break

        if args.max_pages and total_ok >= args.max_pages:
            print(f"\nসীমা ({args.max_pages} page) পূর্ণ। থামছি।")
            break

        time.sleep(args.pause)

    print(json.dumps({"batches_run": batch_no, "pages_ok": total_ok, "pages_failed": total_failed}, indent=2))

    # Auto-recovery pass: retry any remaining failed pages individually (1 page/req) without user intervention.
    if not all_exhausted:
        for recovery_round in range(1, 3):
            st = get_status(dataset=args.dataset).get("status_counts", {})
            remaining_failed = st.get("failed", 0)
            if remaining_failed == 0:
                break
            print(
                f"\n=== Auto-Recovery Pass {recovery_round} ({remaining_failed} failed pages -> 1 page/req) ===",
                flush=True,
            )
            rec = run_batch(
                limit=remaining_failed,
                api_key=args.api_key,
                model=args.model,
                delay=args.delay,
                retry_failed=True,
                dry_run=False,
                dataset=args.dataset,
                api_keys=args.api_keys,
                pages_per_call=1,
                skip_keys=retired_keys,
                layout=args.layout,
            )
            retired_keys.update(rec.get("retired_keys", []))
            if rec.get("all_keys_exhausted") or rec.get("pages_ok", 0) == 0:
                break
            time.sleep(args.pause)


if __name__ == "__main__":
    main()