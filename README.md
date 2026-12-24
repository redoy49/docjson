# docjson — PDF & Image to Question Bank JSON/SQLite Converter

Convert scanned or legacy-encoded exam PDFs and images (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`) into structured Unicode JSON and SQLite databases using Google AI Studio's Gemini Vision API.

## Features

- **PDF & Image Support:** Renders PDF pages (`180 DPI`) or loads standalone images directly.
- **Auto Column Detection:** Automatically detects `single_column` vs `two_column` layouts per page (crops left/right columns for 2-column pages).
- **Parallel Multi-Key Extraction:** Rotates across multiple `GEMINI_API_KEYS` in parallel, handles transient retries, and runs a 1-page recovery pass for failed pages.
- **Cross-Page Stitching & Cleanup:** Merges split options/explanations across page breaks, fixes stray Devanagari characters to Bengali Unicode, and syncs to master JSON + SQLite (`bank.db`).

## Setup

1. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```

2. Create `.env` from `.env.example` and add one or more Google AI Studio API keys:
   ```env
   GEMINI_API_KEYS=your_key_1,your_key_2
   ```

## Usage

1. Put your PDFs or images inside a category folder under `question-sources/`, e.g.:
   ```text
   question-sources/
   └── bank_job/
       ├── exam1.pdf
       └── question_page.jpg
   ```

2. Run extraction for that folder:
   ```powershell
   python app/auto_run.py --dataset bank_job
   ```
   - Output JSON: `data/bank_job/bank_job_question_bank.json`
   - Output SQLite DB: `data/bank_job/bank.db`

   *(If you put files directly in `question-sources/`, run `python app/auto_run.py --layout auto` to output to `data/question_bank.json` and `data/bank.db`.)*

## Useful Commands

| Command | Description |
| --- | --- |
| `python app/auto_run.py --dataset <folder>` | Scan `question-sources/<folder>/`, extract all pages/images, and build JSON + SQLite |
| `python app/auto_run.py --dataset <folder> --retry-failed` | Reset failed pages to pending and retry |
| `python app/status.py --dataset <folder>` | Check `done`, `pending`, and `failed` counts |
| `python app/free_llm_extract.py --check-keys` | Test which `.env` API keys are active |
| `python app/ingest.py --dataset <folder>` | Rebuild `<folder>_question_bank.json` and `bank.db` from `extracted_pages/` |
