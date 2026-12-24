"""Manage the PDF page extraction queue and prepare column-cropped image batches."""

from pathlib import Path
import argparse
import json
import re
import pymupdf

from db import (
    RENDER_DIR,
    ensure_dirs,
    get_conn,
    get_dataset_paths,
    init_queue_schema,
)


def infer_exam_label(filename: str) -> str:
    """Derive a human-readable exam or subject-book label from a PDF filename."""
    if "10 to 50" in filename.lower():
        subject_part = Path(filename).stem.split("_")[-1].strip()
        return f"BCS 10-50 ({subject_part})"
    m = re.search(r"(\d+)(?:th|st|nd|rd)?", filename, re.IGNORECASE)
    if "bcs" in filename.lower() and m:
        num = int(m.group(1))
        suffix = " (Suspended)" if "suspended" in filename.lower() else ""
        return f"{num}th BCS{suffix}"
    if "ntrca" in filename.lower() and m:
        return f"{int(m.group(1))}th NTRCA"
    return Path(filename).stem


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def scan_pdfs(include_scanned: bool = False, dataset: str = "default") -> dict:
    """Register all PDF pages and standalone images from the dataset dir into queue.db without overwriting completed jobs."""
    paths = get_dataset_paths(dataset)
    ensure_dirs(paths)
    paths.pdf_dir.mkdir(parents=True, exist_ok=True)
    pdfs = sorted(paths.pdf_dir.glob("*.pdf"))
    if not include_scanned and dataset == "default":
        pdfs = [p for p in pdfs if "10 to 46" not in p.name]
    images = sorted(p for p in paths.pdf_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)

    conn = get_conn(paths.queue_db)
    init_queue_schema(conn)
    new_jobs = 0
    total_pages = 0

    try:
        for pdf in pdfs:
            exam = infer_exam_label(pdf.name)
            doc = pymupdf.open(pdf)
            page_count = len(doc)
            total_pages += page_count
            conn.execute(
                """
                INSERT INTO pdfs_meta (pdf_name, exam, total_pages)
                VALUES (?, ?, ?)
                ON CONFLICT(pdf_name) DO UPDATE SET exam=excluded.exam, total_pages=excluded.total_pages
                """,
                (pdf.name, exam, page_count),
            )
            for pno in range(page_count):
                job_id = f"{pdf.stem}__p{pno + 1:03d}"
                cur = conn.execute(
                    "INSERT OR IGNORE INTO page_jobs (job_id, pdf_name, exam, page_num) VALUES (?, ?, ?, ?)",
                    (job_id, pdf.name, exam, pno + 1),
                )
                new_jobs += cur.rowcount
            doc.close()

        for img in images:
            exam = infer_exam_label(img.name)
            total_pages += 1
            conn.execute(
                """
                INSERT INTO pdfs_meta (pdf_name, exam, total_pages)
                VALUES (?, ?, 1)
                ON CONFLICT(pdf_name) DO UPDATE SET exam=excluded.exam, total_pages=1
                """,
                (img.name, exam),
            )
            job_id = f"{img.stem}__img"
            cur = conn.execute(
                "INSERT OR IGNORE INTO page_jobs (job_id, pdf_name, exam, page_num) VALUES (?, ?, ?, 1)",
                (job_id, img.name, exam),
            )
            new_jobs += cur.rowcount

        conn.commit()
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM page_jobs GROUP BY status").fetchall())
    finally:
        conn.close()

    return {
        "pdfs_scanned": len(pdfs),
        "images_scanned": len(images),
        "total_pages": total_pages,
        "newly_queued": new_jobs,
        "status_counts": counts,
    }


def _extract_diagrams(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    safe_id: str,
    render_dir: Path = RENDER_DIR,
) -> list[str]:
    """Save non-banner embedded images (e.g. geometry figures) from a PDF page."""
    rect = page.rect
    diagrams: list[str] = []
    for idx, img_info in enumerate(page.get_images(full=True)):
        xref = img_info[0]
        rects = page.get_image_rects(xref)
        if not rects:
            continue
        r = rects[0]
        if r.y0 < 85 or r.y1 > rect.height - 50 or (r.width < 40 and r.height < 40):
            continue
        pix = pymupdf.Pixmap(doc, xref)
        if pix.n - pix.alpha > 3:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        out_path = render_dir / f"{safe_id}_fig{idx}.png"
        pix.save(out_path)
        diagrams.append(str(out_path))
    return diagrams


def detect_page_layout(page: pymupdf.Page) -> str:
    """Classify a PDF page as 'single_column' or 'two_column' using width, text blocks, and gutter ink."""
    rect = page.rect
    if rect.width < 400:
        return "single_column"

    mid_x = rect.width / 2
    spanning = 0
    left_only = 0
    right_only = 0
    for block in page.get_text("blocks"):
        x0, y0, x1, y1, text, *_ = block
        if y0 < 48 or y1 > rect.height - 48 or len((text or "").strip()) < 10:
            continue
        if x0 < mid_x - 15 and x1 > mid_x + 15 and (x1 - x0) > rect.width * 0.45:
            spanning += 1
        elif x1 <= mid_x + 12:
            left_only += 1
        elif x0 >= mid_x - 12:
            right_only += 1

    if left_only >= 2 and right_only >= 2 and spanning <= 1:
        return "two_column"
    if spanning >= 2:
        return "single_column"

    # Scanned / garbled fallback: measure dark pixel ratio in the center vertical gutter
    gutter = pymupdf.Rect(mid_x - 6, 60, mid_x + 6, rect.height - 60)
    pix = page.get_pixmap(dpi=72, colorspace=pymupdf.csGRAY, clip=gutter)
    samples = pix.samples
    if samples:
        dark_ratio = sum(1 for px in samples if px < 200) / len(samples)
        if dark_ratio >= 0.025:
            return "single_column"
    return "two_column"


def prepare_batch(
    limit: int = 10,
    retry_failed: bool = False,
    specific_jobs: list[str] | None = None,
    dataset: str = "default",
    layout: str | None = None,
) -> dict:
    """Render page PNGs for the next N pending pages and write next_batch.json."""
    paths = get_dataset_paths(dataset)
    ensure_dirs(paths)
    if not specific_jobs:
        scan_pdfs(dataset=dataset)

    conn = get_conn(paths.queue_db)
    init_queue_schema(conn)

    if retry_failed:
        conn.execute("UPDATE page_jobs SET status = 'pending', error = NULL WHERE status = 'failed'")
        conn.commit()

    if specific_jobs:
        placeholders = ",".join("?" for _ in specific_jobs)
        rows = conn.execute(
            f"""
            SELECT j.*, m.year AS known_year
            FROM page_jobs j
            LEFT JOIN pdfs_meta m ON m.pdf_name = j.pdf_name
            WHERE j.job_id IN ({placeholders})
            ORDER BY j.pdf_name, j.page_num
            """,
            specific_jobs,
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT j.*, m.year AS known_year
            FROM page_jobs j
            LEFT JOIN pdfs_meta m ON m.pdf_name = j.pdf_name
            WHERE j.status = 'pending'
            ORDER BY j.pdf_name, j.page_num
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    batch: list[dict] = []
    open_docs: dict[str, pymupdf.Document] = {}
    try:
        for r in rows:
            pdf_name = r["pdf_name"]
            src_path = paths.pdf_dir / pdf_name
            safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "_", r["job_id"])

            if src_path.suffix.lower() in IMAGE_EXTS:
                left_path = None
                right_path = None
                full_path = src_path
                page_layout = "single_column"
                diagrams = []
            else:
                if pdf_name not in open_docs:
                    open_docs[pdf_name] = pymupdf.open(src_path)
                doc = open_docs[pdf_name]
                page = doc[r["page_num"] - 1]
                rect = page.rect
                target_layout = layout or paths.layout
                page_layout = detect_page_layout(page) if target_layout == "auto" else target_layout

                if page_layout == "single_column":
                    left_path = None
                    right_path = None
                    full_path = paths.render_dir / f"{safe_id}_page.png"
                    page.get_pixmap(dpi=180).save(full_path)
                else:
                    mid_x = rect.width / 2
                    top_y = 42
                    bot_y = rect.height - 42

                    left_path = paths.render_dir / f"{safe_id}_left.png"
                    right_path = paths.render_dir / f"{safe_id}_right.png"
                    page.get_pixmap(dpi=180, clip=pymupdf.Rect(0, top_y, mid_x + 4, bot_y)).save(left_path)
                    page.get_pixmap(dpi=180, clip=pymupdf.Rect(mid_x - 4, top_y, rect.width, bot_y)).save(right_path)

                    full_path = None
                    if r["page_num"] == 1:
                        full_path = paths.render_dir / f"{safe_id}_full.png"
                        page.get_pixmap(dpi=180).save(full_path)

                diagrams = _extract_diagrams(doc, page, safe_id, render_dir=paths.render_dir)
            out_json = paths.extracted_dir / f"{safe_id}.json"

            conn.execute(
                """
                UPDATE page_jobs
                SET left_img = ?, right_img = ?, full_img = ?, diagrams_json = ?, updated_at = datetime('now')
                WHERE job_id = ?
                """,
                (
                    str(left_path) if left_path else None,
                    str(right_path) if right_path else None,
                    str(full_path) if full_path else None,
                    json.dumps(diagrams),
                    r["job_id"],
                ),
            )
            batch.append(
                {
                    "job_id": r["job_id"],
                    "pdf_name": pdf_name,
                    "exam": r["exam"],
                    "known_year": r["known_year"],
                    "page_num": r["page_num"],
                    "layout": page_layout,
                    "left_img": str(left_path) if left_path else None,
                    "right_img": str(right_path) if right_path else None,
                    "full_img": str(full_path) if full_path else None,
                    "diagrams": diagrams,
                    "output_json": str(out_json),
                }
            )
        conn.commit()
        pending_after = conn.execute("SELECT COUNT(*) FROM page_jobs WHERE status = 'pending'").fetchone()[0]
    finally:
        for d in open_docs.values():
            d.close()
        conn.close()

    payload = {
        "batch_count": len(batch),
        "pending_total_including_batch": pending_after,
        "batch": batch,
    }
    paths.next_batch_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def get_status(dataset: str = "default") -> dict:
    """Return queue and question bank progress metrics."""
    paths = get_dataset_paths(dataset)
    if not paths.queue_db.exists():
        return {"queue_initialized": False, "dataset": dataset}
    conn = get_conn(paths.queue_db)
    try:
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM page_jobs GROUP BY status").fetchall())
    finally:
        conn.close()

    q_count = 0
    if paths.bank_db.exists():
        bconn = get_conn(paths.bank_db)
        try:
            q_count = bconn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
        except Exception:
            q_count = 0
        finally:
            bconn.close()

    return {"dataset": dataset, "queue_initialized": True, "status_counts": counts, "questions_in_bank": q_count}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="BCS Question Bank PDF page queue manager")
    ap.add_argument("--dataset", type=str, default="default", help="Dataset profile or folder under question-sources/")
    ap.add_argument("--layout", type=str, default=None, choices=["auto", "two_column", "single_column"], help="Page layout override (auto detects per page)")
    ap.add_argument("--init", action="store_true", help="Scan PDFs and initialize queue.db")
    ap.add_argument("--include-scanned", action="store_true", help="Include 10-to-46 scanned mega PDF")
    ap.add_argument("--prepare", type=int, default=0, help="Prepare next N pending pages into next_batch.json")
    ap.add_argument("--jobs", nargs="*", default=None, help="Prepare specific job_ids into next_batch.json")
    ap.add_argument("--retry-failed", action="store_true", help="Reset failed pages to pending before preparing")
    ap.add_argument("--status", action="store_true", help="Show queue and question bank counts")
    args = ap.parse_args()

    if args.init:
        print(json.dumps(scan_pdfs(include_scanned=args.include_scanned, dataset=args.dataset), indent=2))
    if args.prepare > 0 or args.jobs:
        res = prepare_batch(limit=args.prepare, retry_failed=args.retry_failed, specific_jobs=args.jobs, dataset=args.dataset, layout=args.layout)
        next_file = get_dataset_paths(args.dataset).next_batch_file
        print(json.dumps({"batch_count": res["batch_count"], "next_batch_file": str(next_file)}, indent=2))
    if args.status:
        print(json.dumps(get_status(dataset=args.dataset), indent=2))
