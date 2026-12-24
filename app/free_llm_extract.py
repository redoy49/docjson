"""Standalone zero-Antigravity-credit PDF batch extractor using Google AI Studio's free Gemini API."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from queue import Empty, Queue
import re
import threading
import time
from pathlib import Path

import httpx

from db import ROOT_DIR, ensure_dirs, get_conn, get_dataset_paths, init_queue_schema
from ingest import ingest_extracted_pages
from queue_manager import prepare_batch


def load_dotenv(env_path: Path | None = None) -> None:
    """Load key=value pairs from .env into os.environ without overwriting existing vars."""
    path = env_path or (ROOT_DIR / ".env")
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and val:
            os.environ.setdefault(key, val)


def resolve_api_keys(api_key: str | None = None, api_keys: str | None = None) -> list[str]:
    """Resolve one or more Gemini API keys from CLI args, environment, or .env."""
    load_dotenv()
    raw_sources = [
        api_keys or "",
        api_key or "",
        os.environ.get("GEMINI_API_KEYS", ""),
        os.environ.get("GEMINI_API_KEY", ""),
    ]
    seen: set[str] = set()
    keys: list[str] = []
    for src in raw_sources:
        for part in re.split(r"[\s,;]+", src.strip()):
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                keys.append(clean)
    return keys

DEFAULT_MODEL = "gemini-3.8-flash"
FALLBACK_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

SYSTEM_INSTRUCTIONS = """Extract all MCQ questions from this SINGLE BCS/job exam page into JSON.
Rules:
1. Read LEFT column top-to-bottom first, then RIGHT column top-to-bottom.
2. Transcribe Bangla, English, and Math cleanly in Unicode (use LaTeX $...$ only for stacked fractions/roots/exponents).
3. `subject` MUST be one of: "Bangla", "English", "Math", "GK". (Science/ICT/Bangladesh/International/Geography/Ethics -> "GK"; Mental Ability -> "Math").
4. `answer` MUST be "A", "B", "C", or "D" (matching ক/খ/গ/ঘ). If only answer text is printed, match it to A/B/C/D. If cancelled (`বাতিল করা হয়েছে`), set `answer=null`, `is_cancelled=true`.
5. Omit Live MCQ app-install promo text and Analytics percentages; if no real explanation exists, set `explanation=null`.
6. Set `source_ref` ONLY if a reference book/website is explicitly cited; otherwise `null`.
7. Put any orphan explanation/answer text at the top of the left column before the first numbered question into `continuation_from_previous_page`.
8. Output ONLY valid JSON matching:
{
  "year": string|null,
  "continuation_from_previous_page": string|null,
  "questions": [
    {
      "question_num": int,
      "subject": "Bangla"|"English"|"Math"|"GK",
      "sub_category": string|null,
      "topic": string|null,
      "question": string,
      "options": {"A": string, "B": string, "C": string, "D": string},
      "answer": "A"|"B"|"C"|"D"|null,
      "is_cancelled": bool,
      "explanation": string|null,
      "source_ref": string|null,
      "has_diagram": bool
    }
  ]
}"""


SYSTEM_INSTRUCTIONS_SINGLE_COL = """Extract all MCQ questions from this SINGLE-COLUMN BCS question bank page into JSON.
Rules:
1. Read top-to-bottom (this is a single-column page). If this is a cover, table of contents (সূচিপত্র), or intro page with no MCQs, return {"year": null, "continuation_from_previous_page": null, "questions": []}.
2. Transcribe Bangla, English, and Math cleanly in Unicode (use LaTeX $...$ only for stacked fractions/roots/exponents).
3. Extract each question's own BCS exam tag from its top-right label (e.g. "৪৭তম বিসিএস" -> "47th BCS", "৪৯তম বিশেষ (শিক্ষা) বিসিএস" -> "49th Special (Education) BCS", "১০ম বিসিএস" -> "10th BCS"). If none is printed, use null.
4. `subject` MUST be one of: "Bangla", "English", "Math", "GK". (Science/ICT/Computer/Bangladesh/International/Geography/Ethics -> "GK"; Mental Ability -> "Math"). Set `sub_category` to the specific subject/chapter (e.g., "Bangladesh", "Computer", "Mental Ability", "Ethics") if visible or implied by the book name.
5. `answer` MUST be "A", "B", "C", or "D" (matching ক/খ/গ/ঘ). If cancelled (`বাতিল করা হয়েছে`), set `answer=null`, `is_cancelled=true`.
6. Include explanation from `ব্যাখ্যা` box (if none, `null`). Put `সূত্র:` citation text into `source_ref` (otherwise `null`).
7. Put any orphan explanation/answer text at the very top of the page before the first numbered question into `continuation_from_previous_page`.
8. Output ONLY valid JSON matching:
{
  "year": string|null,
  "continuation_from_previous_page": string|null,
  "questions": [
    {
      "question_num": int,
      "exam": string|null,
      "subject": "Bangla"|"English"|"Math"|"GK",
      "sub_category": string|null,
      "topic": string|null,
      "question": string,
      "options": {"A": string, "B": string, "C": string, "D": string},
      "answer": "A"|"B"|"C"|"D"|null,
      "is_cancelled": bool,
      "explanation": string|null,
      "source_ref": string|null,
      "has_diagram": bool
    }
  ]
}"""


def _strip_json_fence(raw: str) -> dict:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def _request_gemini(
    parts: list[dict],
    api_key: str,
    model: str,
    system_instructions: str = SYSTEM_INSTRUCTIONS,
    temperature: float = 0.0,
) -> dict:
    clean_model = (model or "").strip().removeprefix("models/")
    if not clean_model:
        raise ValueError("Model name is empty.")

    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValueError("API key is empty.")

    # FIX: plain URL (no Markdown link syntax). API key goes in a header so it never leaks into error messages.
    url = f"{GEMINI_BASE_URL}/{clean_model}:generateContent"
    headers = {"x-goog-api-key": clean_key, "Content-Type": "application/json"}
    body = {
        "system_instruction": {"parts": [{"text": system_instructions}]},
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"},
    }

    last_exc: Exception | None = None
    resp: httpx.Response | None = None
    for attempt in range(3):
        try:
            resp = httpx.post(url, json=body, headers=headers, timeout=90.0)
            if resp.status_code == 503 and attempt < 2:
                time.sleep(3.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            break
        except httpx.TimeoutException as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(3.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Request timed out for model '{clean_model}': {exc}") from exc
        except httpx.HTTPStatusError as exc:
            detail = (resp.text[:400].replace("\n", " ")) if resp is not None else str(exc)
            raise RuntimeError(f"HTTP {resp.status_code if resp is not None else '?'} for model '{clean_model}': {detail}") from exc

    assert resp is not None
    data = resp.json()
    cand = (data.get("candidates") or [{}])[0]
    content = cand.get("content") or {}
    resp_parts = content.get("parts")
    if not resp_parts:
        finish = cand.get("finishReason", "UNKNOWN")
        raise RuntimeError(f"Missing parts (finishReason={finish})")
    return _strip_json_fence(resp_parts[0]["text"])


class KeyRetiredError(RuntimeError):
    """Raised when an API key has no usable models left (403 permission denied or 429 exhausted)."""


def _is_permanent_model_error(err_msg: str) -> bool:
    return any(code in err_msg for code in ("HTTP 403", "HTTP 404", "free_tier_requests", "PerDay"))


def _call_with_fallback(
    parts: list[dict],
    api_key: str,
    model: str | None,
    sys_prompt: str,
    dead_models: set[str] | None = None,
) -> tuple[dict, str]:
    """Try candidate models in order, skipping dead ones and retiring the key if all fail with 403/429."""
    candidates = [model] if model else FALLBACK_MODELS
    active = [m for m in candidates if dead_models is None or m not in dead_models]
    if not active:
        raise KeyRetiredError("All candidate models exhausted or denied for this key.")

    last_exc: Exception | None = None
    for candidate_model in active:
        try:
            return _request_gemini(parts, api_key, candidate_model, sys_prompt), candidate_model
        except RuntimeError as exc:
            last_exc = exc
            msg = str(exc)
            if "Missing parts" in msg:
                try:
                    return _request_gemini(parts, api_key, candidate_model, sys_prompt, temperature=0.3), candidate_model
                except RuntimeError as retry_exc:
                    last_exc = retry_exc
                    msg = str(retry_exc)
            if dead_models is not None and _is_permanent_model_error(msg):
                dead_models.add(candidate_model)
            if any(code in msg for code in ("HTTP 403", "HTTP 404", "HTTP 429", "HTTP 503", "Missing parts")):
                continue
            raise

    assert last_exc is not None
    if any(code in str(last_exc) for code in ("HTTP 403", "HTTP 429")):
        raise KeyRetiredError(str(last_exc)) from last_exc
    raise last_exc


def _image_part(img_path: Path) -> dict:
    """Encode an image file as a Gemini inline_data part with the proper MIME type."""
    ext = img_path.suffix.lower()
    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/webp" if ext == ".webp" else "image/png")
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return {"inline_data": {"mime_type": mime, "data": b64}}


def call_gemini_vision(
    item: dict,
    api_key: str,
    model: str | None,
    layout: str = "two_column",
    dead_models: set[str] | None = None,
) -> tuple[dict, str]:
    """Send page PNGs directly to Google AI Studio Gemini API (free tier compatible)."""
    img_paths = [p for p in (item.get("full_img"), item.get("left_img"), item.get("right_img")) if p]
    if not img_paths:
        raise FileNotFoundError(f"No rendered images found for {item['job_id']}")

    parts: list[dict] = []
    for p in img_paths:
        img_path = Path(p)
        if not img_path.exists():
            raise FileNotFoundError(f"Image not found: {img_path}")
        parts.append(_image_part(img_path))

    year_hint = item.get("known_year") or "unknown"
    parts.append(
        {"text": f"Exam/Book: {item['exam']}, Page: {item['page_num']}, Known year hint: {year_hint}."}
    )

    sys_prompt = SYSTEM_INSTRUCTIONS_SINGLE_COL if layout == "single_column" else SYSTEM_INSTRUCTIONS
    return _call_with_fallback(parts, api_key, model, sys_prompt, dead_models=dead_models)


def _chunk_items(items: list[dict], pages_per_call: int) -> list[list[dict]]:
    """Group consecutive single-column items from the same PDF; keep two-column items 1-per-call."""
    if pages_per_call <= 1:
        return [[it] for it in items]
    chunks: list[list[dict]] = []
    cur: list[dict] = []
    for it in items:
        is_two_col = bool(it.get("left_img") and it.get("right_img"))
        if is_two_col:
            if cur:
                chunks.append(cur)
                cur = []
            chunks.append([it])
            continue
        if cur and (cur[0]["pdf_name"] != it["pdf_name"] or len(cur) >= pages_per_call):
            chunks.append(cur)
            cur = []
        cur.append(it)
    if cur:
        chunks.append(cur)
    return chunks


SYSTEM_INSTRUCTIONS_MULTI_PAGE = """Extract all MCQ questions from EACH of the provided SINGLE-COLUMN BCS question bank pages into JSON.
Each image is preceded by a label like "PAGE <page_num>".
Rules:
1. Process EVERY page independently and preserve its exact `page_num`. Do NOT merge or skip questions across pages.
2. Read top-to-bottom on each page. If a page is cover/TOC/intro with no MCQs, include it with `"questions": []`.
3. Transcribe Bangla, English, and Math cleanly in Unicode (use LaTeX $...$ only for stacked fractions/roots/exponents).
4. Extract each question's own BCS exam tag from its top-right label (e.g. "৪৭তম বিসিএস" -> "47th BCS", "৪৯তম বিশেষ (শিক্ষা) বিসিএস" -> "49th Special (Education) BCS").
5. `subject` MUST be one of: "Bangla", "English", "Math", "GK". Set `sub_category` to the specific subject/chapter if visible.
6. `answer` MUST be "A", "B", "C", or "D" (matching ক/খ/গ/ঘ). If cancelled (`বাতিল করা হয়েছে`), set `answer=null`, `is_cancelled=true`.
7. Include explanation from `ব্যাখ্যা` box (if none, `null`). Put `সূত্র:` citation text into `source_ref` (otherwise `null`).
8. Put any orphan explanation/answer text at the very top of a page before its first numbered question into that page's `continuation_from_previous_page`.
9. Output ONLY valid JSON matching:
{
  "pages": [
    {
      "page_num": int,
      "year": string|null,
      "continuation_from_previous_page": string|null,
      "questions": [
        {
          "question_num": int,
          "exam": string|null,
          "subject": "Bangla"|"English"|"Math"|"GK",
          "sub_category": string|null,
          "topic": string|null,
          "question": string,
          "options": {"A": string, "B": string, "C": string, "D": string},
          "answer": "A"|"B"|"C"|"D"|null,
          "is_cancelled": bool,
          "explanation": string|null,
          "source_ref": string|null,
          "has_diagram": bool
        }
      ]
    }
  ]
}"""


def call_gemini_vision_batch(
    items: list[dict],
    api_key: str,
    model: str | None,
    dead_models: set[str] | None = None,
) -> tuple[dict[int, dict], str]:
    """Send multiple single-column page PNGs in one Gemini call, keyed by page_num."""
    parts: list[dict] = [{"text": f"Book: {items[0]['exam']}. Extract every page below:"}]
    for item in items:
        img_path = Path(item.get("full_img") or "")
        if not img_path.exists():
            raise FileNotFoundError(f"Image not found: {img_path}")
        parts.append({"text": f"PAGE {item['page_num']}:"})
        parts.append(_image_part(img_path))

    raw, used_model = _call_with_fallback(
        parts, api_key, model, SYSTEM_INSTRUCTIONS_MULTI_PAGE, dead_models=dead_models
    )
    by_page = {int(p["page_num"]): p for p in raw.get("pages", []) if "page_num" in p}
    return by_page, used_model


def check_keys(
    api_key: str | None = None,
    api_keys: str | None = None,
    model: str | None = None,
) -> list[dict]:
    """Test each configured Gemini API key with a minimal request without leaking the full key."""
    keys = resolve_api_keys(api_key=api_key, api_keys=api_keys)
    if not keys:
        raise SystemExit("No API keys found in .env, environment, or arguments.")
    results: list[dict] = []
    for idx, k in enumerate(keys):
        masked = f"...{k[-4:]}" if len(k) >= 4 else "***"
        try:
            _, used = _call_with_fallback(
                [{"text": 'Return JSON {"ok": true}'}],
                k,
                model,
                'Output only JSON: {"ok": true}',
            )
            results.append({"key": f"K{idx + 1} ({masked})", "status": "OK", "model": used})
        except Exception as exc:
            results.append({"key": f"K{idx + 1} ({masked})", "status": "FAIL", "error": str(exc)[:180]})
    return results


def run_batch(
    limit: int,
    api_key: str | None,
    model: str | None,
    delay: float,
    retry_failed: bool,
    dry_run: bool,
    dataset: str = "default",
    api_keys: str | None = None,
    pages_per_call: int | None = None,
    skip_keys: set[str] | None = None,
    layout: str | None = None,
) -> dict:
    """Prepare up to `limit` pending pages and extract via free Google AI Studio Gemini Vision."""
    paths = get_dataset_paths(dataset)
    ensure_dirs(paths)
    target_layout = layout or paths.layout
    effective_ppc = pages_per_call if pages_per_call is not None else (5 if target_layout in ("single_column", "auto") else 1)
    if target_layout == "two_column":
        effective_ppc = 1

    keys = resolve_api_keys(api_key=api_key, api_keys=api_keys)
    if skip_keys:
        keys = [k for k in keys if k not in skip_keys]
    if not dry_run and not keys:
        return {
            "dataset": dataset,
            "keys_used": 0,
            "pages_ok": 0,
            "pages_failed": 0,
            "all_keys_exhausted": True,
            "retired_keys": list(skip_keys or []),
            "message": "All configured API keys are exhausted or denied.",
        }

    payload = prepare_batch(limit=limit, retry_failed=retry_failed, dataset=dataset, layout=layout)
    batch = payload.get("batch", [])
    if not batch:
        return {"processed": 0, "message": "No pending pages left."}

    active_model_label = model or f"auto ({' -> '.join(FALLBACK_MODELS)})"
    chunks = _chunk_items(batch, effective_ppc)

    if dry_run:
        return {
            "dry_run": True,
            "dataset": dataset,
            "layout": target_layout,
            "pages_per_call": effective_ppc,
            "api_calls_planned": len(chunks),
            "model": active_model_label,
            "pages_ready": len(batch),
            "sample_job_ids": [b["job_id"] for b in batch[:5]],
        }

    conn = get_conn(paths.queue_db)
    init_queue_schema(conn)
    db_lock = threading.Lock()
    stats = {"ok": 0, "failed": 0, "done_count": 0, "active_workers": len(keys)}
    retired_keys: list[str] = []
    dead_models_by_key: dict[int, set[str]] = {idx: set() for idx in range(len(keys))}
    work_q: Queue[list[dict]] = Queue()
    for ch in chunks:
        work_q.put(ch)
    def _log(msg: str) -> None:
        print("\r" + " " * 60 + "\r" + msg, flush=True)

    print(
        f"Batch: {len(batch)} pages -> {len(chunks)} requests ({effective_ppc} pages/req, {len(keys)} keys)",
        flush=True,
    )

    def _save_page_ok(
        item: dict, parsed: dict, used_model: str, key_idx: int, quiet: bool = False
    ) -> int:
        job_id = item["job_id"]
        effective_year = parsed.get("year") or item.get("known_year")
        out_path = Path(item["output_json"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_payload = {
            "job_id": job_id,
            "pdf_name": item["pdf_name"],
            "exam": item["exam"],
            "page_num": item["page_num"],
            "diagrams": item["diagrams"],
            **parsed,
            "year": effective_year,
        }
        out_path.write_text(json.dumps(out_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        q_count = len(parsed.get("questions", []))
        with db_lock:
            conn.execute(
                "UPDATE page_jobs SET status='done', output_json=?, error=NULL, updated_at=datetime('now') WHERE job_id=?",
                (str(out_path), job_id),
            )
            if effective_year:
                conn.execute(
                    "UPDATE pdfs_meta SET year=? WHERE pdf_name=? AND (year IS NULL OR year='')",
                    (effective_year, item["pdf_name"]),
                )
            conn.commit()
            stats["ok"] += 1
            stats["done_count"] += 1
            n_done = stats["done_count"]
        if not quiet:
            _log(f"[{n_done}/{len(batch)}][Key {key_idx + 1}] page {item['page_num']} -> OK ({q_count} questions, {used_model})")
        return q_count

    def _short_err(err: str) -> str:
        msg_m = re.search(r'"message"\s*:\s*"([^"]+)"', err)
        if msg_m:
            first_sentence = msg_m.group(1).split(". ")[0].strip()
            return first_sentence if first_sentence.endswith(".") else f"{first_sentence}."
        return err.splitlines()[0][:100]

    def _save_page_fail(item: dict, err: str, key_idx: int) -> None:
        job_id = item["job_id"]
        with db_lock:
            conn.execute(
                "UPDATE page_jobs SET status='failed', error=?, updated_at=datetime('now') WHERE job_id=?",
                (err[:500], job_id),
            )
            conn.commit()
            stats["failed"] += 1
            stats["done_count"] += 1
            n_done = stats["done_count"]
        _log(f"[{n_done}/{len(batch)}][Key {key_idx + 1}] page {item['page_num']} -> FAIL: {_short_err(err)}")

    def _worker(key_idx: int, worker_key: str) -> None:
        dead_models = dead_models_by_key[key_idx]
        masked = f"...{worker_key[-4:]}" if len(worker_key) >= 4 else "***"
        while True:
            try:
                chunk = work_q.get_nowait()
            except Empty:
                return
            p_range = f"page {chunk[0]['page_num']}" if len(chunk) == 1 else f"page {chunk[0]['page_num']}-{chunk[-1]['page_num']}"
            try:
                if len(chunk) == 1:
                    item_layout = "two_column" if (chunk[0].get("left_img") and chunk[0].get("right_img")) else "single_column"
                    parsed, used_model = call_gemini_vision(
                        chunk[0], worker_key, model, layout=item_layout, dead_models=dead_models
                    )
                    _save_page_ok(chunk[0], parsed, used_model, key_idx)
                else:
                    by_page, used_model = call_gemini_vision_batch(
                        chunk, worker_key, model, dead_models=dead_models
                    )
                    total_q = 0
                    ok_pages = 0
                    for item in chunk:
                        p_data = by_page.get(int(item["page_num"]))
                        if p_data is None:
                            _save_page_fail(item, f"Missing page {item['page_num']} in multi-page response", key_idx)
                        else:
                            total_q += _save_page_ok(item, p_data, used_model, key_idx, quiet=True)
                            ok_pages += 1
                    if ok_pages:
                        with db_lock:
                            n_done = stats["done_count"]
                        _log(
                            f"[{n_done}/{len(batch)}][Key {key_idx + 1}] {p_range} -> OK {ok_pages}/{len(chunk)} pages ({total_q} questions, {used_model})"
                        )
            except KeyRetiredError as exc:
                with db_lock:
                    stats["active_workers"] -= 1
                    remaining_workers = stats["active_workers"]
                    retired_keys.append(worker_key)
                _log(f"[Key {key_idx + 1}] Retired ({masked}) — {p_range} reassigned")
                if remaining_workers > 0:
                    work_q.put(chunk)
                else:
                    while not work_q.empty():
                        try:
                            work_q.get_nowait()
                            work_q.task_done()
                        except Empty:
                            break
                work_q.task_done()
                return
            except Exception as exc:
                for item in chunk:
                    _save_page_fail(item, str(exc), key_idx)
            finally:
                if worker_key not in retired_keys:
                    work_q.task_done()

            if delay > 0 and not work_q.empty():
                time.sleep(delay)

    stop_heartbeat = threading.Event()

    def _heartbeat() -> None:
        secs = 0
        while not stop_heartbeat.wait(1.0):
            secs += 1
            with db_lock:
                n_done = stats["done_count"]
                active = stats["active_workers"]
            print(f"\rWorking... {secs}s ({n_done}/{len(batch)} pages, {active} active keys)", end="", flush=True)

    hb_thread = threading.Thread(target=_heartbeat, daemon=True)
    hb_thread.start()

    try:
        if len(keys) == 1:
            _worker(0, keys[0])
        else:
            with ThreadPoolExecutor(max_workers=len(keys)) as pool:
                futures = [pool.submit(_worker, idx, k) for idx, k in enumerate(keys)]
                for f in futures:
                    f.result()
    finally:
        stop_heartbeat.set()
        hb_thread.join(timeout=1.0)
        print("\r" + " " * 60 + "\r", end="", flush=True)
        conn.close()

    ingest_res = ingest_extracted_pages(
        queue_db=paths.queue_db,
        bank_db=paths.bank_db,
        master_json=paths.master_json,
    )
    return {
        "dataset": dataset,
        "keys_used": len(keys),
        "retired_keys": retired_keys,
        "all_keys_exhausted": stats["active_workers"] <= 0,
        "pages_per_call": effective_ppc,
        "model": active_model_label,
        "pages_ok": stats["ok"],
        "pages_failed": stats["failed"],
        "ingest": ingest_res,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Free Gemini Vision batch PDF extractor (zero Antigravity credits)")
    ap.add_argument("--dataset", type=str, default="default", help="Dataset profile or folder under question-sources/")
    ap.add_argument("--layout", type=str, default=None, choices=["auto", "two_column", "single_column"], help="Page layout override (auto detects per page)")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--api-key", type=str, default=None)
    ap.add_argument("--api-keys", type=str, default=None, help="Comma-separated Gemini API keys for parallel workers")
    ap.add_argument("--pages-per-call", type=int, default=None, help="Pages per API call (default: 5 for bcs_10_50, 1 for default)")
    ap.add_argument("--model", type=str, default=None, help=f"Optional override (default auto: {DEFAULT_MODEL})")
    ap.add_argument("--delay", type=float, default=1.5, help="Seconds between requests per key")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check-keys", action="store_true", help="Test all configured API keys and print their health")
    args = ap.parse_args()

    if args.check_keys:
        print(json.dumps(check_keys(api_key=args.api_key, api_keys=args.api_keys, model=args.model), indent=2))
        raise SystemExit(0)

    result = run_batch(
        limit=args.limit,
        api_key=args.api_key,
        model=args.model,
        delay=args.delay,
        retry_failed=args.retry_failed,
        dry_run=args.dry_run,
        dataset=args.dataset,
        api_keys=args.api_keys,
        pages_per_call=args.pages_per_call,
        layout=args.layout,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))