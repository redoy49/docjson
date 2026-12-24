"""Merge per-page extracted JSON files into data/question_bank.json and data/bank.db."""

import argparse
import hashlib
import json
import re
from pathlib import Path

from db import BANK_DB, MASTER_JSON, QUEUE_DB, ensure_dirs, get_conn, get_dataset_paths, init_bank_schema

LETTER_MAP = {
    "A": "A", "B": "B", "C": "C", "D": "D",
    "ক": "A", "খ": "B", "গ": "C", "ঘ": "D",
    "এ": "A", "বি": "B", "সি": "C", "ডি": "D",
}

_DEVA_TABLE = {
    0x0901: 0x0981, 0x0902: 0x0982, 0x0903: 0x0983,
    0x0905: 0x0985, 0x0906: 0x0986, 0x0907: 0x0987, 0x0908: 0x0988,
    0x0909: 0x0989, 0x090A: 0x098A, 0x090B: 0x098B, 0x090C: 0x098C,
    0x090F: 0x098F, 0x0910: 0x0990, 0x0913: 0x0993, 0x0914: 0x0994,
    **{c: c + 0x80 for c in range(0x0915, 0x0929)},
    **{c: c + 0x80 for c in range(0x092A, 0x0931)},
    0x0932: 0x09B2,
    0x0935: 0x09AC,
    **{c: c + 0x80 for c in range(0x0936, 0x093A)},
    0x093E: 0x09BE, 0x093F: 0x09BF, 0x0940: 0x09C0, 0x0941: 0x09C1,
    0x0942: 0x09C2, 0x0943: 0x09C3, 0x0944: 0x09C4, 0x0947: 0x09C7,
    0x0948: 0x09C8, 0x094B: 0x09CB, 0x094C: 0x09CC, 0x094D: 0x09CD,
    **{c: c + 0x80 for c in range(0x0966, 0x0970)},
}


def clean_bangla_text(text: str | None) -> str | None:
    """Convert stray Devanagari letters (excluding Bengali danda) to Bengali Unicode."""
    if text is None:
        return None
    return text.translate(_DEVA_TABLE)


def normalize_answer(ans: str | None) -> str | None:
    """Normalize ASCII/Bangla answer markers to A, B, C, or D."""
    if not ans:
        return None
    return LETTER_MAP.get(ans.strip().upper()) or LETTER_MAP.get(ans.strip())


def normalize_fingerprint(question_text: str, options: dict | None = None) -> str:
    """Create a normalized hash of question + options so generic prompts stay distinct."""
    cleaned_q = re.sub(r"\s+", " ", question_text.strip().lower())
    cleaned_q = re.sub(r"^[০-৯\d]+[.)]\s*", "", cleaned_q)
    opts_part = ""
    if options:
        opts_part = "|".join(
            re.sub(r"\s+", " ", str(options.get(k, "")).strip().lower())
            for k in ("A", "B", "C", "D")
        )
    return hashlib.sha1(f"{cleaned_q}||{opts_part}".encode("utf-8")).hexdigest()[:16]


def build_question_id(exam: str, page_num: int, q_num: int, question_text: str) -> str:
    """Build a deterministic stable ID per question occurrence."""
    slug = re.sub(r"[^a-z0-9]+", "-", exam.lower()).strip("-") or "exam"
    h = hashlib.sha1(f"{exam}|{page_num}|{q_num}|{question_text[:80]}".encode("utf-8")).hexdigest()[:6]
    return f"{slug}-p{page_num:03d}-q{q_num:03d}-{h}"


def _recover_answer_from_text(record: dict, text: str) -> str:
    """Extract 'সঠিক উত্তর: ক/খ/গ/ঘ)' from text if answer is missing, returning leftover explanation."""
    ans_re = re.compile(r"সঠিক\s*\n?\s*উত্তর\s*[:ঃ]\s*([কখগঘA-Da-d])\)?[^\n]*")
    m = ans_re.search(text)
    if m and not record.get("answer") and not record.get("is_cancelled"):
        record["answer"] = normalize_answer(m.group(1))
    cleaned = ans_re.sub("", text).strip(" \n|")
    return cleaned


def _stitch_continuation(prev_q: dict, cont: str) -> None:
    """Merge cross-page continuation onto prev_q, recovering split options and answer keys."""
    opts = prev_q["options"]
    has_missing_opt = any(not (opts.get(k) or "").strip() for k in ("A", "B", "C", "D"))

    if has_missing_opt:
        ans_split = re.split(r"সঠিক\s*\n?\s*উত্তর\s*[:ঃ]", cont, maxsplit=1)
        opt_section = ans_split[0]
        parts = re.split(r"(?:^|[\s|]+)([কখগঘ])\)\s*", opt_section)

        # Text before the first option marker finishes the last non-empty option on the prior page
        prefix = parts[0].strip(" \n|")
        if prefix:
            for k in ("D", "C", "B", "A"):
                if (opts.get(k) or "").strip():
                    opts[k] = f"{opts[k].rstrip()} {prefix}".strip()
                    break

        for i in range(1, len(parts) - 1, 2):
            key = LETTER_MAP.get(parts[i])
            if key and not (opts.get(key) or "").strip():
                opts[key] = parts[i + 1].strip(" \n|")

        leftover = _recover_answer_from_text(prev_q, cont)
        # Strip recovered option markers from explanation text
        leftover = re.sub(r"(?:^|[\s|]+)[কখগঘ]\)\s*[^\n|]*", "", leftover).strip(" \n|")
        if leftover:
            prev_q["explanation"] = f"{prev_q['explanation']}\n{leftover}".strip() if prev_q["explanation"] else leftover
        return

    leftover = _recover_answer_from_text(prev_q, cont)
    if leftover:
        prev_q["explanation"] = f"{prev_q['explanation']}\n{leftover}".strip() if prev_q["explanation"] else leftover


def ingest_extracted_pages(
    queue_db: Path = QUEUE_DB,
    bank_db: Path = BANK_DB,
    master_json: Path = MASTER_JSON,
) -> dict:
    """Stitch cross-page continuations, clean scripts, write master JSON, and sync SQLite."""
    ensure_dirs()
    if not queue_db.exists():
        return {"pages_ingested": 0, "questions_total": 0, "continuations_merged": 0}

    qconn = get_conn(queue_db)
    try:
        rows = qconn.execute(
            """
            SELECT j.job_id, j.pdf_name, j.exam, j.page_num, j.output_json,
                   j.left_img, j.right_img, j.full_img, m.year AS pdf_year
            FROM page_jobs j
            LEFT JOIN pdfs_meta m ON m.pdf_name = j.pdf_name
            WHERE j.status = 'done' AND j.output_json IS NOT NULL
            ORDER BY j.pdf_name, j.page_num
            """
        ).fetchall()
    finally:
        qconn.close()

    all_questions: list[dict] = []
    last_q_by_pdf: dict[str, dict] = {}
    last_page_by_pdf: dict[str, int] = {}
    continuations_merged = 0
    pages_ingested = 0

    for row in rows:
        out_path = Path(row["output_json"])
        if not out_path.exists():
            continue
        page_data = json.loads(out_path.read_text(encoding="utf-8"))
        pages_ingested += 1
        pdf_name = row["pdf_name"]
        page_num = row["page_num"]
        year = page_data.get("year") or row["pdf_year"]
        source_images = [
            Path(p).name
            for p in (row["left_img"], row["right_img"], row["full_img"])
            if p
        ]

        cont = clean_bangla_text((page_data.get("continuation_from_previous_page") or "").strip()) or ""
        if cont and pdf_name in last_q_by_pdf and last_page_by_pdf.get(pdf_name) == page_num - 1:
            _stitch_continuation(last_q_by_pdf[pdf_name], cont)
            continuations_merged += 1

        diagrams = page_data.get("diagrams") or []
        for q in page_data.get("questions", []):
            q_num = int(q["question_num"])
            q_exam = (clean_bangla_text(q.get("exam")) or "").strip() or row["exam"]
            raw_subj = (q.get("subject") or "GK").strip()
            q_subj = "GK" if raw_subj.lower() in ("bangland", "bangladesh") else raw_subj
            q_text = (clean_bangla_text(q["question"]) or "").strip()
            opts = {k: (clean_bangla_text(str(q["options"].get(k, ""))) or "").strip() for k in ("A", "B", "C", "D")}
            exp_text = clean_bangla_text(q.get("explanation"))
            has_diag = bool(q.get("has_diagram"))

            record = {
                "id": build_question_id(q_exam, page_num, q_num, q_text),
                "fingerprint": normalize_fingerprint(q_text, opts),
                "exam": q_exam,
                "year": year,
                "subject": q_subj,
                "sub_category": clean_bangla_text(q.get("sub_category")),
                "topic": clean_bangla_text(q.get("topic")),
                "question_num": q_num,
                "page_num": page_num,
                "pdf_name": pdf_name,
                "question": q_text,
                "options": opts,
                "answer": normalize_answer(q.get("answer")),
                "is_cancelled": bool(q.get("is_cancelled")),
                "explanation": exp_text,
                "source_ref": clean_bangla_text(q.get("source_ref")),
                "has_diagram": has_diag,
                "diagrams": diagrams if has_diag else [],
                "needs_review": False,
                "source_images": source_images,
            }
            if not record["answer"] and not record["is_cancelled"] and record["explanation"]:
                leftover = _recover_answer_from_text(record, record["explanation"])
                record["explanation"] = leftover or None

            all_questions.append(record)
            last_q_by_pdf[pdf_name] = record
        last_page_by_pdf[pdf_name] = page_num

    # Recompute fingerprints and review flags after all cross-page option stitching finishes
    for r in all_questions:
        r["fingerprint"] = normalize_fingerprint(r["question"], r["options"])
        missing_opts = any(not r["options"].get(k) for k in ("A", "B", "C", "D"))
        missing_ans = (not r["is_cancelled"]) and (r["answer"] not in ("A", "B", "C", "D"))
        r["needs_review"] = (not r["question"]) or missing_opts or missing_ans

    master_json.parent.mkdir(parents=True, exist_ok=True)
    master_json.write_text(json.dumps(all_questions, ensure_ascii=False, indent=2), encoding="utf-8")

    bconn = get_conn(bank_db)
    init_bank_schema(bconn)
    try:
        existing_ids = {row[0] for row in bconn.execute("SELECT id FROM questions").fetchall()}
        new_ids = {r["id"] for r in all_questions}
        for sid in existing_ids - new_ids:
            bconn.execute("DELETE FROM questions WHERE id = ?", (sid,))

        for r in all_questions:
            bconn.execute(
                """
                INSERT INTO questions (
                    id, fingerprint, exam, year, subject, sub_category, topic,
                    question_num, page_num, pdf_name, question, options_json,
                    answer, is_cancelled, explanation, source_ref, has_diagram,
                    diagrams_json, needs_review, source_images_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    fingerprint=excluded.fingerprint,
                    exam=excluded.exam,
                    year=excluded.year,
                    subject=excluded.subject,
                    sub_category=excluded.sub_category,
                    topic=excluded.topic,
                    question=excluded.question,
                    options_json=excluded.options_json,
                    answer=excluded.answer,
                    is_cancelled=excluded.is_cancelled,
                    explanation=excluded.explanation,
                    source_ref=excluded.source_ref,
                    has_diagram=excluded.has_diagram,
                    diagrams_json=excluded.diagrams_json,
                    needs_review=excluded.needs_review,
                    source_images_json=excluded.source_images_json
                """,
                (
                    r["id"],
                    r["fingerprint"],
                    r["exam"],
                    r["year"],
                    r["subject"],
                    r["sub_category"],
                    r["topic"],
                    r["question_num"],
                    r["page_num"],
                    r["pdf_name"],
                    r["question"],
                    json.dumps(r["options"], ensure_ascii=False),
                    r["answer"],
                    1 if r["is_cancelled"] else 0,
                    r["explanation"],
                    r["source_ref"],
                    1 if r["has_diagram"] else 0,
                    json.dumps(r["diagrams"], ensure_ascii=False),
                    1 if r["needs_review"] else 0,
                    json.dumps(r["source_images"], ensure_ascii=False),
                ),
            )
        bconn.commit()
    finally:
        bconn.close()

    return {
        "pages_ingested": pages_ingested,
        "questions_total": len(all_questions),
        "continuations_merged": continuations_merged,
        "master_json": str(master_json),
        "bank_db": str(bank_db),
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Ingest extracted page JSONs into master JSON and SQLite")
    ap.add_argument("--dataset", type=str, default="default", help="Dataset profile or folder under question-sources/")
    args = ap.parse_args()
    paths = get_dataset_paths(args.dataset)
    print(
        json.dumps(
            ingest_extracted_pages(
                queue_db=paths.queue_db,
                bank_db=paths.bank_db,
                master_json=paths.master_json,
            ),
            indent=2,
        )
    )
