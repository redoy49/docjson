# docjson

A small CLI tool that turns exam PDFs and images (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`) into clean Unicode JSON and a SQLite database (`bank.db`) using Gemini Vision.

I built this because standard Python PDF readers choke on Bangladeshi exam PDFs. Half of them are scanned images with no text layer, and the rest use legacy Bangla fonts with broken `/ToUnicode` tables that turn `বিসিএস` into gibberish when you copy text. Rendering each page to an image and letting Gemini Vision read it directly avoids the whole mess.

## How it works

1. `app/queue_manager.py` scans `question-sources/` for PDFs and images, logs every page into `queue.db`, and renders PDF pages at 180 DPI. It checks whether a page is single-column or two-column and crops left/right halves when needed.
2. `app/free_llm_extract.py` sends pages to the Gemini API (rotating across multiple keys in parallel if you give it more than one) and saves per-page JSON files under `extracted_pages/`.
3. `app/ingest.py` stitches answers or options that spilled across a page break, converts any stray Devanagari characters back to Bengali Unicode, normalizes `ক/খ/গ/ঘ` answers to `A/B/C/D`, and writes the final JSON and `bank.db`.
4. `app/auto_run.py` wraps all of this in a loop: it runs batches until everything is done, drops keys that hit their quota, and retries failed pages one by one at the end.

Progress lives in `queue.db`, so if your quota runs out or you stop the script halfway through, running it again picks up from the remaining `pending` pages.

## Setup

Install the dependencies:

```powershell
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and add one or more Google AI Studio API keys (comma-separated for parallel workers):

```env
GEMINI_API_KEYS=your_key_1,your_key_2
```

## Usage

Drop your PDFs or images into a folder under `question-sources/`. For example, for `question-sources/bank_job/`:

```powershell
python app/auto_run.py --dataset bank_job
```

That writes:
- `data/bank_job/bank_job_question_bank.json`
- `data/bank_job/bank.db`

If you put files directly in `question-sources/` without a subfolder, just run `python app/auto_run.py` and the output goes to `data/question_bank.json` and `data/bank.db`.

### Useful commands

- Check progress (`done`, `pending`, `failed`):
  ```powershell
  python app/status.py --dataset bank_job
  ```
- Test which `.env` keys still have quota:
  ```powershell
  python app/free_llm_extract.py --check-keys
  ```
- Retry failed pages later:
  ```powershell
  python app/auto_run.py --dataset bank_job --retry-failed
  ```
- Rebuild the final JSON and `bank.db` from `extracted_pages/` without calling the API:
  ```powershell
  python app/ingest.py --dataset bank_job
  ```
