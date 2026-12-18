# Oak Quiz Exporter

A standalone, zero-login static web app for GitHub Pages that lets teachers browse **Computing** and **Geography** quiz questions (KS1–KS4) from the https://open-api.thenational.academy/ and export selected questions directly as CSV files for **Blooket** and **Gimkit**.

- **No backend or user logins** — everything runs client-side in `index.html`.
- **No exposed API keys** — `OAK_API_KEY` is only used by `build_data.py` locally or inside GitHub Actions.
- **Standard library only** — `build_data.py` requires no third-party Python packages.

---

## Project Structure

```text
├── build_data.py                  # Fetches KS1–KS4 Computing & Geography questions
├── index.html                     # Standalone static web app (HTML/CSS/JS)
├── data/
│   ├── computing_quizzes.json     # Generated Computing dataset
│   ├── geography_quizzes.json     # Generated Geography dataset
│   └── manifest.json              # Subjects, counts and last-updated timestamp
├── .github/
│   └── workflows/
│       └── update.yml             # Scheduled & manual GitHub Actions data updater
└── README.md
```

## 1. Run `build_data.py` locally

1. Request a free Oak API key: <https://open-api.thenational.academy/>.
2. Export it and run the script from the repository root:

   ```bash
   export OAK_API_KEY=your-key-here
   python build_data.py
   ```

   The script fetches **Computing** and **Geography** questions for `ks1`, `ks2`,
   `ks3` and `ks4`, skips lessons flagged as third-party restricted, keeps only
   clean single-answer text multiple-choice questions (2–4 options), and writes
   one file per subject:

   - `data/computing_quizzes.json`
   - `data/geography_quizzes.json`

   It also writes a lightweight `data/manifest.json` listing the available
   subjects, their question counts and a last-updated timestamp.

   It uses only the Python standard library, so there is nothing to install. If
   `OAK_API_KEY` is missing, or every subject fetch fails, the script exits
   non-zero. If a single subject fails, its error is logged and any existing
   `data/{subject}_quizzes.json` is left untouched.

3. Preview the app locally, e.g.:

   ```bash
   python -m http.server 8000
   # then open http://localhost:8000
   ```

   If a subject's data file is missing (or you open `index.html` directly over
   `file://`), the page automatically falls back to a few sample questions for
   that subject and shows a preview-mode banner.

## 2. Add the `OAK_API_KEY` secret in GitHub

1. In your repository, go to **Settings → Secrets and variables → Actions**.
2. Select **New repository secret**.
3. Name it `OAK_API_KEY` and paste your Oak API key as the value.
4. Save.

The workflow at `.github/workflows/update.yml` reads the key as
`${{ secrets.OAK_API_KEY }}`. It runs on manual dispatch and once per school
term (the start of the autumn, spring and summer terms), and commits any
refreshed `data/*.json` files back to the repository only when they have
changed.

## 3. Enable GitHub Pages

1. In your repository, go to **Settings → Pages**.
2. Under **Build and deployment**, set **Source** to *Deploy from a branch*.
3. Choose the branch that holds `index.html` (often `main`) and the folder
   `/ (root)`.
4. Save, then open the published URL.

The app page (`index.html`) and the generated data files are served as static
assets — no server-side code is required.

## Using the app

1. Choose a **Subject** (Computing / Geography), then a **Key Stage**, then a
   **Unit / Topic**, then a **Quiz Type** (All / Starter / Exit / Other).
   Only the selected subject's data file is loaded, and it is cached in memory
   so switching back is instant.
2. Set the **Blooket Time Limit (sec)** (5–300, default 20).
3. All matching questions are selected by default; use **Select all** / **Clear**
   or tick individual questions. The live counter shows selected vs. shown.
4. Click **Export Blooket CSV** or **Export Gimkit CSV**. The Blooket export
   matches Blooket's spreadsheet template (title row, then the header row and a
   `Correct Answer(s)` column holding the 1-based option number); the Gimkit
   export uses Template 1 (`Question`, `Correct Answer`, `Incorrect Answer 1–3`).

## Attribution

Quiz questions © Oak National Academy Limited, licensed under the
[Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).
Source: Oak National Academy Curriculum API (<https://open-api.thenational.academy/>).
