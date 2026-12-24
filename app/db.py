"""Shared paths, constants, and SQLite schema helpers for the BCS Question Bank."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3

ROOT_DIR = Path(__file__).resolve().parents[1]
PDF_DIR = ROOT_DIR / "question-sources"
DATA_DIR = ROOT_DIR / "data"
RENDER_DIR = DATA_DIR / "rendered_pages"
EXTRACTED_DIR = DATA_DIR / "extracted_pages"
QUEUE_DB = DATA_DIR / "queue.db"
BANK_DB = DATA_DIR / "bank.db"
MASTER_JSON = DATA_DIR / "question_bank.json"
NEXT_BATCH_FILE = DATA_DIR / "next_batch.json"

SUBJECTS = ("Bangla", "English", "Math", "GK")


@dataclass(frozen=True)
class DatasetPaths:
    """Isolated path and layout configuration for a PDF extraction dataset."""

    name: str
    pdf_dir: Path
    data_dir: Path
    render_dir: Path
    extracted_dir: Path
    queue_db: Path
    bank_db: Path
    master_json: Path
    next_batch_file: Path
    layout: str = "two_column"


def get_dataset_paths(dataset: str = "default") -> DatasetPaths:
    """Return isolated paths and layout mode for the requested dataset profile."""
    if dataset == "default":
        return DatasetPaths(
            name="default",
            pdf_dir=PDF_DIR,
            data_dir=DATA_DIR,
            render_dir=RENDER_DIR,
            extracted_dir=EXTRACTED_DIR,
            queue_db=QUEUE_DB,
            bank_db=BANK_DB,
            master_json=MASTER_JSON,
            next_batch_file=NEXT_BATCH_FILE,
            layout="two_column",
        )
    if dataset == "bcs_10_50":
        base = DATA_DIR / "bcs_10_50"
        return DatasetPaths(
            name="bcs_10_50",
            pdf_dir=PDF_DIR / "bcs 10-50",
            data_dir=base,
            render_dir=base / "rendered_pages",
            extracted_dir=base / "extracted_pages",
            queue_db=base / "queue.db",
            bank_db=base / "bank.db",
            master_json=base / "bcs_10_50_question_bank.json",
            next_batch_file=base / "next_batch.json",
            layout="single_column",
        )

    safe_name = dataset.strip().replace("\\", "/").strip("/")
    if not safe_name or ".." in safe_name:
        raise ValueError(f"Invalid dataset name: {dataset!r}")
    base = DATA_DIR / safe_name
    return DatasetPaths(
        name=safe_name,
        pdf_dir=PDF_DIR / safe_name,
        data_dir=base,
        render_dir=base / "rendered_pages",
        extracted_dir=base / "extracted_pages",
        queue_db=base / "queue.db",
        bank_db=base / "bank.db",
        master_json=base / f"{safe_name}_question_bank.json",
        next_batch_file=base / "next_batch.json",
        layout="auto",
    )


def ensure_dirs(paths: DatasetPaths | None = None) -> None:
    """Create persistent data directories if missing."""
    dirs = (
        (paths.data_dir, paths.render_dir, paths.extracted_dir)
        if paths is not None
        else (DATA_DIR, RENDER_DIR, EXTRACTED_DIR)
    )
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)


def list_available_datasets() -> list[dict]:
    """Discover the default dataset and any isolated category datasets under data/."""
    found: list[dict] = []
    if MASTER_JSON.exists() or BANK_DB.exists():
        found.append({"id": "default", "paths": get_dataset_paths("default")})
    if DATA_DIR.exists():
        for sub in sorted(DATA_DIR.iterdir()):
            if not sub.is_dir() or sub.name in ("rendered_pages", "extracted_pages"):
                continue
            p = get_dataset_paths(sub.name)
            if p.master_json.exists() or p.bank_db.exists():
                found.append({"id": sub.name, "paths": p})
    return found


def get_conn(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection with row dictionary access."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_queue_schema(conn: sqlite3.Connection) -> None:
    """Create queue tracking tables if they do not exist."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS pdfs_meta (
            pdf_name TEXT PRIMARY KEY,
            exam TEXT NOT NULL,
            year TEXT,
            total_pages INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS page_jobs (
            job_id TEXT PRIMARY KEY,
            pdf_name TEXT NOT NULL,
            exam TEXT NOT NULL,
            page_num INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            left_img TEXT,
            right_img TEXT,
            full_img TEXT,
            diagrams_json TEXT,
            output_json TEXT,
            error TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )


def init_bank_schema(conn: sqlite3.Connection) -> None:
    """Create question bank and daily delivery tracking tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS questions (
            id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL,
            exam TEXT NOT NULL,
            year TEXT,
            subject TEXT NOT NULL,
            sub_category TEXT,
            topic TEXT,
            question_num INTEGER,
            page_num INTEGER,
            pdf_name TEXT,
            question TEXT NOT NULL,
            options_json TEXT NOT NULL,
            answer TEXT,
            is_cancelled INTEGER NOT NULL DEFAULT 0,
            explanation TEXT,
            source_ref TEXT,
            has_diagram INTEGER NOT NULL DEFAULT 0,
            diagrams_json TEXT,
            needs_review INTEGER NOT NULL DEFAULT 0,
            source_images_json TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_questions_subject ON questions(subject, is_cancelled);
        CREATE INDEX IF NOT EXISTS idx_questions_fingerprint ON questions(fingerprint);

        CREATE TABLE IF NOT EXISTS daily_batches (
            batch_date TEXT NOT NULL,
            question_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            served_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (batch_date, question_id),
            FOREIGN KEY (question_id) REFERENCES questions(id)
        );

        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id TEXT NOT NULL,
            selected_option TEXT NOT NULL,
            is_correct INTEGER NOT NULL,
            answered_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (question_id) REFERENCES questions(id)
        );
        """
    )
