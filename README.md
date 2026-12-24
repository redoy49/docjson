# docjson

A small CLI tool that turns messy exam PDFs and images (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`) into clean Unicode JSON and a SQLite database (`bank.db`) using Gemini Vision.

I built this because standard Python PDF readers fall apart on Bangladeshi exam PDFs. Half of them are scanned images with no text layer, and the rest use legacy Bangla fonts with broken `/ToUnicode` tables that turn `বিসিএস` into gibberish when you copy text. Rendering each page to an image and letting Gemini Vision read it directly sidesteps the whole problem—and gives you structured question JSON in the same pass.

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

---

## How `docjson` compares to 16 open-source OCR & PDF tools

Before settling on this pipeline, I looked through 16 relevant open-source OCR and PDF parsing repos (checked against their GitHub READMEs and published benchmarks). Two tools often grouped with them—`Stirling-PDF` and `paperless-ngx`—are left out here because they are a PDF editor and a document archive server, not text/JSON extraction engines.

### Quick picks: what each tool is best for

- **Highest general accuracy (open-source):** `PaddleOCR` (`PaddleOCR-VL-1.8`, 0.9B) hits 97.44% on OmniDocBench v1.6 and supports 111 languages including Bengali (VL-1.5+). `Marker vllm` (85.9 on OmniParseBench) and `MinerU 4.4` are right behind for tough layouts, formulas, and tables.
- **Most modern / agent-ready pipelines:** `MinerU 4.4` (tiers + stable page/block locators), `Docling` (MIT, Office + audio/video + MCP server), `Marker` (smart CPU/GPU routing + viewer), and `OpenDataLoader PDF` (fast Java parser + Tagged PDF accessibility).
- **Fastest on CPU (digital PDFs, no OCR):** `OpenDataLoader PDF` (0.015 s/page) and `Marker no_ocr` (57.0 pg/s).
- **Fastest on CPU (with OCR, no GPU):** `Indra` (~114 MB ONNX, claims ~15× faster than Tesseract, 77.5% Bengali on OmniParseBench), `RapidOCR` (ONNX port of PaddleOCR models, cross-platform Python/C++/Java/C#), and `PP-OCRv6` (5.2× CPU speedup via OpenVINO).
- **Fastest on GPU:** `PaddleOCR HPD-Parsing` (up to 4,752 tokens/s) and `Marker balanced` (16.9 pg/s).
- **Narrow / utility picks:** `LaTeX-OCR (pix2tex)` for cropped math equations, `OCRmyPDF` for deskewing scans into searchable PDF/A, `Umi-OCR` for an offline desktop GUI, `Tesseract.js` for browser-only image OCR, and `MarkItDown` for turning Office/web files into quick Markdown.

### Side-by-side comparison

Stars, licenses, and benchmark numbers are from each repository's GitHub page and linked benchmark docs.

| Tool | Stars | License | What it does | Hardware / runtime | Output | Published benchmark & notes | Bengali (Bangla) status |
| --- | ---: | --- | --- | --- | --- | --- | --- |
| [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) | 94.9k | Apache-2.0 | OCR + document VLM (`PaddleOCR-VL-1.8`, `PP-OCRv6`, `HPD-Parsing`) | GPU (CUDA/TensorRT) or CPU (OpenVINO/ONNX) | JSON, MD, DOCX | VL-1.8: **97.44%** OmniDocBench v1.6; PP-OCRv6: 5.2× CPU speedup; HPD-Parsing: 4,752 tok/s | Listed in 111 languages from VL-1.5+ |
| [Marker](https://github.com/datalab-to/marker) | 41.3k | Apache-2.0 *(weights: OpenRAIL-M)* | PDF/Office/image parser with `no_ocr`, `fast`, `balanced`, `vllm` modes | GPU (`vllm`) or CPU/MPS (`Indra ONNX`) | MD, JSON, HTML, Chunks | `balanced`: **80.5** OmniParseBench @ **16.9 pg/s**; `vllm`: **85.9** @ 4.5 pg/s; `fast`: **78.6** @ 23.6 pg/s | Depends on OCR backend (`no_ocr` breaks on bad Bangla fonts) |
| [MinerU](https://github.com/opendatalab/MinerU) | 85.1k | MinerU License *(Apache-2.0 + commercial cap)* | Multi-tier document parser (`flash`/`basic`/`standard`/`advanced`) | CPU / GPU (vLLM, LMDeploy, ONNX) | MD, JSON (locators) | Strong on multi-column layouts, tables, formulas, long screenshots (v4.4) | Needs OCR/VLM tier for Bangla scans |
| [Surya](https://github.com/datalab-to/surya) | 21.7k | Apache-2.0 *(weights: OpenRAIL-M)* | 689M VLM for OCR, layout, reading order, HTML tables, inline math | GPU (`vllm` Docker) or CPU (`llama.cpp`) | JSON (blocks + HTML) | **85.9** OmniParseBench, 83.7 olmOCR-bench, 4.5 pg/s on H100 | Official docs: **55.3% Bengali** (Surya 2: 61.6%) vs 90.3% English |
| [Indra](https://github.com/datalab-to/indra) | 2.1k | Apache-2.0 | Compact CPU-first ONNX OCR (~114 MB default, `<1 MB` tiny Latin) | **CPU only** (no PyTorch, no GPU) | MD, Text, JSON | **78.9** OmniParseBench (with math); degraded scans drop to **29.5%** | **77.5% Bengali** (40 OmniParseBench tests) |
| [RapidOCR](https://github.com/RapidAI/RapidOCR) | 8.8k | Apache-2.0 | Cross-platform ONNX/OpenVINO/TensorRT port of PaddleOCR models | CPU or GPU (Python, C++, Java, C#) | Text boxes + conf | Built for speed & easy offline embedding; OpenOCR hard-doc bench: 7.9% (20 pages) | Chinese/English by default; Bangla needs custom PaddleOCR model conversion |
| [Docling](https://github.com/docling-project/docling) | 72.3k | MIT | Multi-format AI parser (PDF, Office, audio, video, MCP, `GraniteDocling`) | CPU / GPU (Python) | MD, HTML, JSON, DocTags | Great GenAI integrations (LangChain, LlamaIndex, MCP); 67.5 @ 2.1 pg/s on OmniParseBench | Relies on external OCR/VLM for Bangla scans |
| [OpenDataLoader PDF](https://github.com/opendataloader-project/opendataloader-pdf) | 30.1k | Apache-2.0 | Deterministic Java PDF parser + hybrid `docling-fast` + Tagged PDF | **Java 11+** + Python / Node.js | MD, JSON (bbox), HTML, Tagged PDF | Own bench: **0.907** overall (0.463 s/page hybrid); local: 0.015 s/page | Delegates OCR to EasyOCR/Tesseract/RapidOCR |
| [MarkItDown](https://github.com/microsoft/markitdown) | 204.1k | MIT | Lightweight converter for Office/HTML/PDF/audio to Markdown | CPU (Python) | Markdown | Very fast & tiny for text PDFs/Office; no built-in OCR (uses `markitdown-ocr` LLM plugin) | Fails on scanned or broken-font Bangla PDFs without LLM plugin |
| [OCRmyPDF](https://github.com/ocrmypdf/OCRmyPDF) | 35.6k | MPL-2.0 | Adds Tesseract OCR layer, deskew, rotation & cleanup to PDFs | CPU (Tesseract + Ghostscript) | Searchable PDF/A | Battle-tested preprocessor for crooked or noisy scans; does not emit structured JSON | Uses Tesseract `ben` traineddata |
| [Tesseract](https://github.com/tesseract-ocr/tesseract) | 78.1k | Apache-2.0 | Classic C++ LSTM OCR engine (100+ languages) | CPU only | TXT, hOCR, PDF, TSV | Fast on clean print, weak on multi-column layouts, math, and degraded scans (~5.9 OmniParseBench) | Has `ben.traineddata`; decent on clean print (~86% WLA in studies), brittle on noisy exams |
| [Tesseract.js](https://github.com/naptha/tesseract.js) | 38.9k | Apache-2.0 | WebAssembly port of Tesseract for browsers and Node.js | Browser / Node.js CPU | Text, hOCR, blocks | No PDF support out of the box; handy for quick client-side image OCR | Same model limits as Tesseract |
| [EasyOCR](https://github.com/JaidedAI/EasyOCR) | 30.2k | Apache-2.0 | PyTorch CRAFT + CRNN OCR (80+ languages) | GPU (slow on CPU) | List `(bbox, text, conf)` | Older codebase (v1.7.2, Sept 2024); returns raw lines without layout parsing | Supported (`bn`), but trails Tesseract on printed Bangla docs (~70.5% WLA in studies) |
| [LaTeX-OCR (pix2tex)](https://github.com/lukas-blecher/LaTeX-OCR) | 16.6k | MIT | ViT model converting cropped math formula images to LaTeX | CPU / GPU (PyTorch) | LaTeX string | BLEU 0.88 on single-equation crops; not a full-page document parser | Math only (no Bangla prose) |
| [Umi-OCR](https://github.com/hiroi-sora/Umi-OCR) | 49.1k | MIT | Offline desktop GUI for screenshots, batch images & PDFs | Windows / Linux CPU | TXT, JSONL, MD, CSV, PDF | Convenient ignore-region watermark removal; built on PaddleOCR / RapidOCR | Inherits RapidOCR/PaddleOCR language limits |
| [pdf2json](https://github.com/modesty/pdf2json) | 2.2k | Apache-2.0 | Zero-dependency Node.js binary PDF parser (`pdf.js` based) | Node.js CPU | Raw coordinate JSON | Fast for AcroForm PDFs (260 forms in ~7–8s on M2); **zero OCR** | Fails completely on scans and broken Bangla `/ToUnicode` fonts |

### Bottom line: Bangla + English + Math to JSON

If your target is mixed Bangla, English, and Math from PDF/JPG/JPEG into clean structured JSON, here is the short answer:

- **Best overall (no GPU, ready-to-use JSON + SQLite):** `docjson` (Gemini Vision). It handles broken Bangla fonts, scans, English, and inline LaTeX math in one pass, and outputs MCQs, options, answers, and explanations directly into `bank.db`.
- **Best offline with a GPU:** `PaddleOCR` (`PaddleOCR-VL-1.8`, 0.9B). 97.44% on OmniDocBench v1.6, 111 languages including Bengali, with tables and math exported to JSON/Markdown. You still need a parser afterward to split questions and options.
- **Best offline on CPU only:** `Indra` (~114 MB ONNX). No PyTorch, 77.5% Bengali on OmniParseBench, and inline math support—just watch out for faded or noisy scans (29.5%).
- **Skip these for Bangla + Math exam PDFs:** `Surya 2.5` (55.3% Bengali despite 90.3% English), `Tesseract` / `EasyOCR` / `RapidOCR` (too fragile on two-column layouts, math, and complex conjuncts), and `pdf2json` / `MarkItDown` (no OCR, so broken Bangla font tables come out unreadable).

### Why `docjson` still wins for Bangladeshi exam PDFs

None of those 16 tools turn a raw exam page directly into a quiz-ready schema (`question_num`, `exam`, `subject`, `options: {A, B, C, D}`, `answer`, `is_cancelled`, `explanation`, `source_ref`, `has_diagram`). Even the best open-source parsers give you Markdown, HTML, or layout blocks—you still have to run an LLM or write fragile regex afterwards to split MCQs and options.

Where `docjson` fits better:
- **Zero-shot structured JSON + SQLite:** One pass gives you clean fields ready for an app or database (`bank.db`), not just raw text.
- **Handles broken Bangla fonts + scans + math together:** Standard text extractors (`pdf2json`, `MarkItDown`, `Marker no_ocr`) turn legacy Bangla encodings into garbage, and even Surya 2.5 drops from 90.3% on English to 55.3% on Bengali. Rendering 180 DPI PNGs for Gemini Vision avoids font-table bugs entirely while reading Bangla, English, and LaTeX math side by side.
- **Tiny footprint, no GPU required:** Just two dependencies (`pymupdf`, `httpx`). No PyTorch, CUDA, Docker, vLLM, or Java 11 setup.
- **Exam-specific cleanup already wired in:** Cross-page option/explanation stitching (`_stitch_continuation`), Devanagari-to-Bengali Unicode fixes (`clean_bangla_text`), `ক/খ/গ/ঘ` to `A/B/C/D` normalization, duplicate fingerprints, `needs_review` flags, multi-key parallel workers, and 1-page recovery retries.

Where those open-source repos clearly beat `docjson`:
- **100% offline & private:** No external API calls, no rate limits, and zero quota worries.
- **Broader file formats:** DOCX, PPTX, XLSX, EPUB, HTML, audio/video, PDF/UA tagging, and cell-level table coordinates.
- **Cheaper at massive scale if you already own a GPU:** With an RTX/H100 box, `PaddleOCR-VL-1.8` or `Marker balanced` can chew through huge archives locally for free.

## Future improvements

Nothing below is built yet, and Gemini Vision stays the main engine for now. These are the ideas worth borrowing from the repos above when I come back to polish `docjson`.

### Quick wins

- **Skip blank, cover, and TOC pages before calling the API** *(borrowed from `Marker` / `Indra`)* — right now `app/auto_run.py` sends every page straight to Gemini. A cheap ink-density check on CPU first would save both time and API quota.
- **Split tall screenshots & bump DPI on small pages** *(borrowed from `MinerU 4.4`)* — `app/queue_manager.py` uses a fixed 180 DPI and sends whole images as one shot. Slicing very tall Facebook/web screenshots into overlapping chunks and rendering tiny book pages at 220–260 DPI keeps Bangla conjuncts readable.
- **Make header/footer/watermark cropping configurable** *(borrowed from `Umi-OCR`)* — `top_y = 42` and `bot_y = rect.height - 42` are hardcoded for two-column pages only. Exposing a `--crop-margin` flag makes it easy to shave off coaching-center logos and page numbers.

### Accuracy & debugging

- **Optional image cleanup before OCR** *(borrowed from `OCRmyPDF`)* — a `--preprocess` flag (auto-rotate, deskew, mild contrast cleanup) would help on crooked or dim phone photos before they hit Gemini.
- **Record why a question needs review** *(borrowed from `Marker` / `Docling`)* — `app/ingest.py` currently only writes a boolean `needs_review`. Adding `needs_review_reason` (like `missing_answer` or `missing_option_D`) and `model_used` makes auditing large banks much faster.
- **Add `--page-range` and `--max-files` flags** *(borrowed from `Marker`)* — handy for spot-checking a new PDF layout without kicking off a full book.

### Bigger upgrades

- **OpenAI-compatible LLM backend** *(borrowed from `Marker --use_llm`)* — letting `app/free_llm_extract.py` talk to OpenRouter, Groq, Ollama, or any OpenAI-compatible vision endpoint means Gemini quota exhaustion stops being a dead end.
- **Optional offline fallback** — a pluggable `--engine indra` mode (~114 MB CPU ONNX, 77.5% Bengali) for quota-free CPU runs, or `PaddleOCR-VL-1.8` if a GPU is around.
- **Configurable prompt and schema file** — pulling the exam-specific prompt and subject list (`Bangla`, `English`, `Math`, `GK`) out of `app/free_llm_extract.py` and `app/db.py` into a config file so `docjson` works cleanly on non-BCS documents too.
- **More offline tests** — adding edge-case fixtures to `tests/test_docjson.py` for tricky layouts, multi-page continuations, and odd answer formats.
