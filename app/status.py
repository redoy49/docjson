"""Show extraction queue status: totals, failed pages, and error reasons.

Usage:
    python app/status.py
    python app/status.py --show 30     # list up to 30 failed pages
"""

import argparse

from db import get_conn, get_dataset_paths


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", type=str, default="default", help="Dataset profile or folder under question-sources/")
    ap.add_argument("--show", type=int, default=15, help="How many failed pages to list")
    args = ap.parse_args()

    conn = get_conn(get_dataset_paths(args.dataset).queue_db)

    print("=== Total by status ===")
    rows = conn.execute("SELECT status, COUNT(*) FROM page_jobs GROUP BY status ORDER BY 2 DESC").fetchall()
    for status, count in rows:
        print(f"{status:<12} {count}")

    print("\n=== Per PDF (done / failed / other) ===")
    rows = conn.execute(
        """
        SELECT pdf_name,
               SUM(status='done'),
               SUM(status='failed'),
               SUM(status NOT IN ('done','failed')),
               COUNT(*)
        FROM page_jobs GROUP BY pdf_name ORDER BY pdf_name
        """
    ).fetchall()
    for name, done, failed, other, total in rows:
        print(f"{name}: done={done} failed={failed} other={other} total={total}")

    print("\n=== Failed error reasons (grouped) ===")
    rows = conn.execute(
        "SELECT substr(error,1,90), COUNT(*) FROM page_jobs WHERE status='failed' GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall()
    if not rows:
        print("No failed pages.")
    for err, count in rows:
        print(f"{count:>4} x {err}")

    print(f"\n=== Failed pages (first {args.show}) ===")
    rows = conn.execute(
        "SELECT job_id FROM page_jobs WHERE status='failed' ORDER BY job_id LIMIT ?", (args.show,)
    ).fetchall()
    for (job_id,) in rows:
        print(job_id)

    conn.close()


if __name__ == "__main__":
    main()