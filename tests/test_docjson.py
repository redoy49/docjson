"""Offline unit tests for docjson path helpers and ingestion cleanup."""

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db import get_dataset_paths
from ingest import _stitch_continuation, clean_bangla_text, normalize_answer, normalize_fingerprint


def test_default_dataset_uses_auto_layout() -> None:
    paths = get_dataset_paths("default")
    assert paths.layout == "auto"
    assert paths.master_json.name == "question_bank.json"


def test_custom_dataset_paths() -> None:
    paths = get_dataset_paths("bank_job")
    assert paths.layout == "auto"
    assert paths.pdf_dir.name == "bank_job"
    assert paths.master_json.name == "bank_job_question_bank.json"


def test_clean_bangla_text_fixes_devanagari() -> None:
    assert clean_bangla_text("कमल") == "কমল"
    assert clean_bangla_text(None) is None


def test_normalize_answer_markers() -> None:
    assert normalize_answer("ক") == "A"
    assert normalize_answer("খ") == "B"
    assert normalize_answer("গ") == "C"
    assert normalize_answer("ঘ") == "D"
    assert normalize_answer("b") == "B"
    assert normalize_answer(None) is None


def test_normalize_fingerprint_strips_leading_number() -> None:
    a = normalize_fingerprint("১. বাংলাদেশের রাজধানী কোথায়?", {"A": "ঢাকা", "B": "খুলনা", "C": "রাজশাহী", "D": "সিলেট"})
    b = normalize_fingerprint("বাংলাদেশের রাজধানী কোথায়?", {"A": "ঢাকা", "B": "খুলনা", "C": "রাজশাহী", "D": "সিলেট"})
    assert a == b


def test_stitch_continuation_recovers_missing_options() -> None:
    prev = {
        "options": {"A": "ঢাকা", "B": "খুলনা", "C": "", "D": ""},
        "answer": None,
        "is_cancelled": False,
        "explanation": None,
    }
    _stitch_continuation(prev, "গ) রাজশাহী ঘ) সিলেট সঠিক উত্তর: ক)")
    assert prev["options"]["C"] == "রাজশাহী"
    assert prev["options"]["D"] == "সিলেট"
    assert prev["answer"] == "A"
