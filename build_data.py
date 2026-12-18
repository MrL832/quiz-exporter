#!/usr/bin/env python3
"""Build per-subject quiz data files from the Oak National Academy Curriculum API.

The Oak Curriculum API (https://open-api.thenational.academy/) exposes the same
quiz content that powers Oak's lessons. This script pulls the questions for the
supported subjects (Computing and Geography) across key stages 1-4, keeps only
the questions that can be exported cleanly to Blooket / Gimkit (single-answer,
text-only, multiple choice) and writes one JSON file per subject plus a small
manifest that the static front end (``index.html``) reads.

Outputs (all under ``data/``):
  * ``computing_quizzes.json``
  * ``geography_quizzes.json``
  * ``manifest.json``        - available subjects, counts and a timestamp.

Requirements:
  * ``OAK_API_KEY`` must be present in the environment. It is sent as
    ``Authorization: Bearer <OAK_API_KEY>``.
  * Standard library only, so it runs locally and in GitHub Actions with no
    extra setup.

The script is deliberately defensive about the API response shape: Oak's
key-stage questions endpoint returns lessons with nested ``starterQuiz`` /
``exitQuiz`` arrays, but older/alternative payloads have been seen returning a
flat list of questions. Both shapes (and a ``{"data": [...]}`` wrapper) are
handled.

If one subject fails, its error is logged and its existing JSON file is left
untouched; the script only exits non-zero when ``OAK_API_KEY`` is missing or
every subject fails.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

API_BASE = "https://open-api.thenational.academy/api/v1"

# Subject id (as used in the API path) -> human-readable title.
SUBJECTS = {
    "computing": "Computing",
    "geography": "Geography",
}
SUBJECT_ORDER = ("computing", "geography")

KEY_STAGES = ("ks1", "ks2", "ks3", "ks4")

# Oak caps `limit` at 100 and paginates with offset/limit, signalling more pages
# with a ``Link: <...>; rel="next"`` response header.
PAGE_LIMIT = 100

REQUEST_TIMEOUT = 60
REQUEST_DELAY = 0.3  # polite gap between successive API calls (seconds)
MAX_RETRIES = 5      # retries on HTTP 429 (rate limited)
MAX_BACKOFF = 30     # cap for any computed backoff/retry delay (seconds)
DEFAULT_BACKOFF = 2  # base for exponential backoff when no header is present

OGL_ATTRIBUTION = (
    "Quiz questions \u00a9 Oak National Academy Limited, licensed under the "
    "Open Government Licence v3.0 (OGL v3.0). "
    "Source: Oak National Academy Curriculum API "
    "(https://open-api.thenational.academy/)."
)

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")

_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel\s*=\s*"?next"?', re.IGNORECASE)


class BuildError(RuntimeError):
    """Raised for any recoverable failure (network, API error, bad response)."""


def subject_output_path(subject: str) -> str:
    return os.path.join(DATA_DIR, "{subject}_quizzes.json".format(subject=subject))


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def _headers_to_dict(headers) -> dict:
    return {k.lower(): v for k, v in headers.items()} if headers else {}


def _retry_delay(headers: dict, attempt: int) -> float:
    """Work out how long to wait before retrying a rate-limited (429) request.

    Prefers ``Retry-After`` (seconds or HTTP-date), then falls back to the
    ``X-RateLimit-Reset`` unix timestamp, then to exponential backoff.
    """
    retry_after = headers.get("retry-after")
    if retry_after:
        retry_after = retry_after.strip()
        if retry_after.isdigit():
            return float(min(int(retry_after), MAX_BACKOFF))
        try:
            when = parsedate_to_datetime(retry_after)
            if when is not None:
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                delta = (when - datetime.now(timezone.utc)).total_seconds()
                if delta > 0:
                    return float(min(delta, MAX_BACKOFF))
        except (TypeError, ValueError):
            pass

    reset = headers.get("x-ratelimit-reset")
    if reset and reset.strip().isdigit():
        delta = int(reset) - int(time.time())
        if delta > 0:
            return float(min(delta, MAX_BACKOFF))

    return float(min(DEFAULT_BACKOFF * (2 ** attempt), MAX_BACKOFF))


def _api_get(path_or_url: str, api_key: str, params: dict | None = None):
    """GET an Oak API resource. Returns ``(parsed_body, headers_dict)``.

    ``path_or_url`` may be an absolute URL (used to follow ``rel="next"`` links)
    or a path relative to :data:`API_BASE`. Retries HTTP 429 responses using the
    server's rate-limit headers, and sleeps :data:`REQUEST_DELAY` after every
    successful request to stay within the API's rate limits.
    """
    if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
        url = path_or_url
    else:
        url = API_BASE + path_or_url
        if params:
            url = url + "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "User-Agent": "oak-quiz-exporter/1.0",
        },
    )

    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                raw = response.read().decode("utf-8", errors="replace")
                body = json.loads(raw) if raw.strip() else None
                headers = _headers_to_dict(response.headers)
                time.sleep(REQUEST_DELAY)
                return body, headers
        except urllib.error.HTTPError as exc:
            headers = _headers_to_dict(exc.headers)
            if exc.code == 429 and attempt < MAX_RETRIES:
                wait = _retry_delay(headers, attempt)
                remaining = headers.get("x-ratelimit-remaining")
                print(
                    "  rate limited (HTTP 429); retrying in {wait:.1f}s "
                    "(attempt {n}/{max}{remaining})".format(
                        wait=wait,
                        n=attempt + 1,
                        max=MAX_RETRIES,
                        remaining=""
                        if remaining is None
                        else ", x-ratelimit-remaining=" + remaining,
                    ),
                    file=sys.stderr,
                )
                time.sleep(wait)
                attempt += 1
                continue

            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # pragma: no cover - best effort only
                pass
            raise BuildError(
                "Oak API request failed with HTTP {code} {reason} for {url}. "
                "Response: {detail}".format(
                    code=exc.code,
                    reason=exc.reason,
                    url=url,
                    detail=detail[:500] or "(empty)",
                )
            ) from exc
        except urllib.error.URLError as exc:
            raise BuildError(
                "Could not reach the Oak API at {url}: {reason}".format(
                    url=url, reason=exc.reason
                )
            ) from exc
        except json.JSONDecodeError as exc:
            raise BuildError(
                "Oak API returned invalid JSON for {url}: {err}".format(url=url, err=exc)
            ) from exc


def _next_link(headers: dict) -> str | None:
    value = headers.get("link") or headers.get("Link")
    if not value:
        return None
    match = _LINK_NEXT_RE.search(value)
    return match.group(1) if match else None


def _as_list(payload) -> list:
    """Return the list of records from a payload, tolerating a wrapper object."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "lessons", "questions", "results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _describe_payload(payload) -> str:
    """Short, log-friendly description of a payload's shape.

    Used only to diagnose a subject/key stage that produced no questions, so we
    can see whether the endpoint returned an empty list, an unrecognised
    wrapper object, or lessons with an unexpected structure.
    """
    if isinstance(payload, list):
        if not payload:
            return "list (empty)"
        first = payload[0]
        first_keys = sorted(first.keys()) if isinstance(first, dict) else type(first).__name__
        return "list[{n}], first item keys: {keys}".format(n=len(payload), keys=first_keys)
    if isinstance(payload, dict):
        parts = []
        for key in sorted(payload.keys()):
            value = payload[key]
            if isinstance(value, list):
                parts.append("{k}: list[{n}]".format(k=key, n=len(value)))
            elif isinstance(value, dict):
                parts.append("{k}: dict(keys={ks})".format(k=key, ks=sorted(value.keys())[:12]))
            else:
                parts.append("{k}: {t}".format(k=key, t=type(value).__name__))
        return "dict {" + ", ".join(parts) + "}"
    return type(payload).__name__



def _fetch_list(path: str, api_key: str) -> list:
    """Fetch every page of a paginated list endpoint.

    Prefers the server's ``Link: rel="next"`` header; falls back to stepping
    ``offset`` by :data:`PAGE_LIMIT` for servers that do not send it.
    """
    items: list = []
    offset = 0
    next_url: str | None = None
    seen: set[str] = set()

    while True:
        if next_url is not None:
            payload, headers = _api_get(next_url, api_key)
        else:
            payload, headers = _api_get(
                path, api_key, {"offset": offset, "limit": PAGE_LIMIT}
            )

        page = _as_list(payload)
        if not page:
            break
        items.extend(page)

        link = _next_link(headers)
        if link is not None:
            if link in seen:
                break
            seen.add(link)
            next_url = link
            continue

        # No Link header: only use offset paging if we have not already
        # switched to following explicit links.
        if next_url is not None or len(page) < PAGE_LIMIT:
            break
        offset += PAGE_LIMIT

    return items


def fetch_restricted_lessons(key_stage: str, subject: str, api_key: str) -> set[str]:
    """Return the set of lesson slugs Oak flags as third-party restricted.

    Calls ``/key-stages/{ks}/subject/{subject}/check-restricted`` first. The
    response is a record of ``lessonSlug -> "ogl-compatible" | "restricted"``.
    """
    path = "/key-stages/{ks}/subject/{subject}/check-restricted".format(
        ks=key_stage, subject=subject
    )
    restricted: set[str] = set()
    url: str | None = None
    offset = 0
    seen: set[str] = set()

    while True:
        if url:
            if url in seen:
                break
            seen.add(url)
            payload, headers = _api_get(url, api_key)
        else:
            payload, headers = _api_get(
                path, api_key, {"offset": offset, "limit": PAGE_LIMIT}
            )

        record = payload.get("data") if isinstance(payload, dict) and isinstance(
            payload.get("data"), dict
        ) else payload

        if isinstance(record, dict):
            for slug, status in record.items():
                if _is_restricted(status):
                    restricted.add(slug)

        nxt = _next_link(headers)
        if nxt:
            url = nxt
            continue
        break

    return restricted


def _is_restricted(status) -> bool:
    if isinstance(status, str):
        return status.strip().lower() == "restricted"
    if isinstance(status, dict):
        # Detailed mode: restricted if any asset type is restricted.
        return any(
            isinstance(v, str) and v.strip().lower() == "restricted"
            for v in status.values()
        )
    return False


def fetch_questions(key_stage: str, subject: str, api_key: str) -> list:
    """Fetch every lesson (with its quizzes) for a key stage + subject."""
    path = "/key-stages/{ks}/subject/{subject}/questions".format(
        ks=key_stage, subject=subject
    )
    return _fetch_list(path, api_key)


# --------------------------------------------------------------------------- #
# Normalisation / filtering
# --------------------------------------------------------------------------- #
def _clean_text(value) -> str:
    """Collapse embedded newlines/whitespace so CSV cells stay single-line."""
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _extract_text(node, keys) -> str:
    """Pull question text from a string, a ``{"text": ...}`` object or an
    array of such objects."""
    if isinstance(node, str):
        return _clean_text(node)
    if isinstance(node, list):
        parts = []
        for item in node:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(_clean_text(item.get("text") or item.get("content")))
        return _clean_text(" ".join(p for p in parts if p))
    if isinstance(node, dict):
        for key in keys:
            if key in node:
                return _extract_text(node[key], keys)
        return _clean_text(node.get("text") or node.get("content"))
    return ""


def _first_str(container: dict, keys) -> str:
    for key in keys:
        value = container.get(key)
        if isinstance(value, str) and value.strip():
            return _clean_text(value)
    return ""


def _looks_like_question(node: dict) -> bool:
    question_keys = (
        "question",
        "questionText",
        "questionStem",
        "question_stem",
        "stem",
    )
    return any(k in node for k in question_keys) or "answers" in node


def _parse_answer(answer):
    """Return ``{"text": str, "correct": bool|None}`` or ``None`` if the answer
    is image-based / unusable (which disqualifies the whole question)."""
    if isinstance(answer, str):
        return {"text": _clean_text(answer), "correct": None}
    if not isinstance(answer, dict):
        return None

    if str(answer.get("type", "text")).strip().lower() != "text":
        return None

    content = answer.get("content")
    if isinstance(content, dict):
        return None  # image content object -> image-based answer

    if isinstance(content, str):
        text = content
    else:
        text = (
            answer.get("answer")
            or answer.get("text")
            or answer.get("label")
            or answer.get("value")
        )
    if isinstance(text, dict) or text is None:
        return None

    correct = None
    if answer.get("distractor") is not None:
        correct = not bool(answer["distractor"])
    elif answer.get("correct") is not None:
        correct = bool(answer["correct"])
    elif answer.get("answerIsCorrect") is not None:
        correct = bool(answer["answerIsCorrect"])

    return {"text": _clean_text(text), "correct": correct}


def _parse_question(question):
    """Map a raw question to a clean record, or ``None`` if it is filtered out."""
    if not isinstance(question, dict):
        return None

    question_type = str(
        question.get("questionType") or question.get("question_type") or "multiple-choice"
    ).strip().lower()
    if question_type not in ("multiple-choice", "multiple_choice", "multiplechoice", "mc"):
        return None

    # Image-based question prompt -> not a clean text question.
    if question.get("questionImage") or question.get("question_image"):
        return None

    text = _extract_text(
        next(
            (
                question[key]
                for key in (
                    "question",
                    "questionText",
                    "questionStem",
                    "question_stem",
                    "stem",
                )
                if key in question
            ),
            None,
        ),
        ("question", "text", "content"),
    )
    if not text:
        return None

    raw_answers = question.get("answers")
    if raw_answers is None:
        raw_answers = question.get("options")
    if not isinstance(raw_answers, list):
        return None

    options: list[str] = []
    flags: list[bool] = []
    for raw in raw_answers:
        parsed = _parse_answer(raw)
        if parsed is None:
            return None  # an image-based/invalid answer disqualifies the question
        if parsed["correct"] is None:
            return None  # cannot determine the correct answer -> skip
        if not parsed["text"]:
            return None
        options.append(parsed["text"])
        flags.append(parsed["correct"])

    if not (2 <= len(options) <= 4):
        return None
    if sum(1 for f in flags if f) != 1:
        return None  # multi-answer or no answer -> skip

    return {
        "question": text,
        "options": options,
        "correctIndex": flags.index(True),
    }


def _quiz_type(node: dict) -> str:
    raw = node.get("quizType") or node.get("quiz_type") or node.get("quiz") or node.get("type")
    if isinstance(raw, str):
        lowered = raw.lower()
        if "starter" in lowered:
            return "starter"
        if "exit" in lowered:
            return "exit"
    return "other"


def iter_question_records(payload, subject: str, key_stage: str, restricted: set[str]):
    """Yield clean question records from a questions payload."""
    for lesson in _as_list(payload):
        if not isinstance(lesson, dict):
            continue

        lesson_slug = _first_str(lesson, ("lessonSlug", "lesson_slug"))
        lesson_title = _first_str(lesson, ("lessonTitle", "lesson_title"))
        unit_slug = _first_str(lesson, ("unitSlug", "unit_slug"))
        unit_title = _first_str(lesson, ("unitTitle", "unit_title"))

        if lesson_slug and lesson_slug in restricted:
            continue

        nested = "starterQuiz" in lesson or "exitQuiz" in lesson

        if nested:
            for key, quiz_type in (("starterQuiz", "starter"), ("exitQuiz", "exit")):
                for raw_question in _as_list(lesson.get(key)):
                    record = _build_record(
                        raw_question,
                        subject,
                        quiz_type,
                        key_stage,
                        lesson_slug,
                        lesson_title,
                        unit_slug,
                        unit_title,
                        restricted,
                    )
                    if record:
                        yield record
        elif _looks_like_question(lesson):
            # Flat shape: the item is itself a question and may carry metadata.
            record = _build_record(
                lesson,
                subject,
                _quiz_type(lesson),
                key_stage,
                lesson_slug,
                lesson_title,
                unit_slug,
                unit_title,
                restricted,
            )
            if record:
                yield record


def _build_record(
    raw_question,
    subject,
    quiz_type,
    key_stage,
    lesson_slug,
    lesson_title,
    unit_slug,
    unit_title,
    restricted,
):
    parsed = _parse_question(raw_question)
    if not parsed:
        return None

    if lesson_slug and lesson_slug in restricted:
        return None

    # The key-stage questions endpoint does not expose unit metadata, so fall
    # back to the lesson as the topic grouping when it is missing.
    final_unit_slug = unit_slug or lesson_slug
    final_unit_title = unit_title or lesson_title

    return {
        "subject": subject,
        "keyStage": key_stage,
        "unitSlug": final_unit_slug,
        "unitTitle": final_unit_title,
        "lessonSlug": lesson_slug,
        "lessonTitle": lesson_title,
        "quizType": quiz_type if quiz_type in ("starter", "exit") else "other",
        "question": parsed["question"],
        "options": parsed["options"],
        "correctIndex": parsed["correctIndex"],
    }


def fetch_subject(subject: str, api_key: str) -> list[dict]:
    """Fetch and filter every clean question for one subject across all KSs."""
    questions: list[dict] = []
    probed = False
    for key_stage in KEY_STAGES:
        print("Checking restricted content for {s} {ks}...".format(s=subject, ks=key_stage))
        restricted = fetch_restricted_lessons(key_stage, subject, api_key)
        print("  {n} lesson(s) flagged as third-party restricted".format(n=len(restricted)))

        print("Fetching {s} questions for {ks}...".format(s=subject, ks=key_stage))
        payload = fetch_questions(key_stage, subject, api_key)
        before = len(questions)
        for record in iter_question_records(payload, subject, key_stage, restricted):
            questions.append(record)
        kept = len(questions) - before
        print("  kept {n} clean question(s)".format(n=kept))

        if kept == 0:
            print(
                "  DEBUG: no clean questions for {s} {ks}; API response shape: {shape}".format(
                    s=subject, ks=key_stage, shape=_describe_payload(payload)
                ),
                file=sys.stderr,
            )
            lessons = _as_list(payload)
            if lessons and isinstance(lessons[0], dict):
                first = lessons[0]
                print(
                    "  DEBUG: first record keys: {keys}".format(keys=sorted(first.keys())),
                    file=sys.stderr,
                )
                for quiz_key in ("starterQuiz", "exitQuiz"):
                    if quiz_key in first:
                        sample = first[quiz_key]
                        print(
                            "  DEBUG: {qk} -> {shape}".format(
                                qk=quiz_key, shape=_describe_payload(sample)
                            ),
                            file=sys.stderr,
                        )
            # Probe sibling endpoints once per subject to tell a data gap
            # (subject has no lessons/quizzes at all) apart from the questions
            # endpoint specifically returning nothing.
            if not probed:
                _probe_empty_subject(key_stage, subject, api_key)
                probed = True
    return questions


def _probe_empty_subject(key_stage: str, subject: str, api_key: str) -> None:
    """Best-effort sibling-endpoint probes to explain an empty questions list.

    Prints the *actual* programme slugs (not just their shape) plus the shape of
    ``/programmes/{programme}/questions`` so a follow-up fix can be designed from
    a single workflow run.
    """
    probes = (
        (
            "key-stages/{ks}/subject/{s}/lessons",
            "/key-stages/{ks}/subject/{subject}/lessons".format(ks=key_stage, subject=subject),
        ),
        (
            "key-stages/{ks}/subject/{s}/units",
            "/key-stages/{ks}/subject/{subject}/units".format(ks=key_stage, subject=subject),
        ),
        ("subjects/{s}/key-stages", "/subjects/{subject}/key-stages".format(subject=subject)),
        ("subjects/{s}/years", "/subjects/{subject}/years".format(subject=subject)),
        ("subjects/{s}/programmes", "/subjects/{subject}/programmes".format(subject=subject)),
    )
    programme_slugs: list[str] = []
    for label, path in probes:
        try:
            payload, _ = _api_get(path, api_key)
            print(
                "  DEBUG probe: {label} -> {shape}".format(
                    label=label, shape=_describe_payload(payload)
                ),
                file=sys.stderr,
            )
            if label == "subjects/{s}/programmes":
                programme_slugs = [s for s in _as_list(payload) if isinstance(s, str)]
                print(
                    "  DEBUG probe: programme slugs ({n}): {slugs}".format(
                        n=len(programme_slugs), slugs=programme_slugs
                    ),
                    file=sys.stderr,
                )
        except Exception as exc:  # noqa: BLE001 - diagnostics only
            print(
                "  DEBUG probe: {label} -> ERROR {msg}".format(label=label, msg=exc),
                file=sys.stderr,
            )

    for slug in programme_slugs[:2]:
        try:
            payload, _ = _api_get("/programmes/{p}".format(p=slug), api_key)
            print(
                "  DEBUG probe: programmes/{p} -> {shape}".format(
                    p=slug, shape=_describe_payload(payload)
                ),
                file=sys.stderr,
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics only
            print(
                "  DEBUG probe: programmes/{p} -> ERROR {msg}".format(p=slug, msg=exc),
                file=sys.stderr,
            )
        try:
            payload, _ = _api_get(
                "/programmes/{p}/questions".format(p=slug), api_key, {"limit": PAGE_LIMIT}
            )
            print(
                "  DEBUG probe: programmes/{p}/questions -> {shape}".format(
                    p=slug, shape=_describe_payload(payload)
                ),
                file=sys.stderr,
            )
            records = _as_list(payload)
            if records and isinstance(records[0], dict):
                print(
                    "  DEBUG probe:   first record keys: {keys}".format(
                        keys=sorted(records[0].keys())
                    ),
                    file=sys.stderr,
                )
        except Exception as exc:  # noqa: BLE001 - diagnostics only
            print(
                "  DEBUG probe: programmes/{p}/questions -> ERROR {msg}".format(
                    p=slug, msg=exc
                ),
                file=sys.stderr,
            )


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_subject_payload(subject: str, questions: list[dict]) -> dict:
    return {
        "generatedAt": _utcnow(),
        "subject": subject,
        "subjectTitle": SUBJECTS.get(subject, subject.title()),
        "attribution": OGL_ATTRIBUTION,
        "count": len(questions),
        "keyStages": list(KEY_STAGES),
        "questions": questions,
    }


def _write_json(path: str, obj) -> None:
    """Atomically write ``obj`` as pretty JSON (tmp file + rename)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp_path, path)


def _read_existing(subject: str):
    try:
        with open(subject_output_path(subject), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _manifest_entry(subject: str, generated_at: str, count: int) -> dict:
    return {
        "subject": subject,
        "title": SUBJECTS.get(subject, subject.title()),
        "file": "data/{subject}_quizzes.json".format(subject=subject),
        "count": count,
        "keyStages": list(KEY_STAGES),
        "updatedAt": generated_at,
    }


def build_manifest(built: dict[str, int]) -> dict:
    """Build the manifest from this run's successes plus any surviving files."""
    now = _utcnow()
    subjects = []
    for subject in SUBJECT_ORDER:
        if subject in built:
            subjects.append(_manifest_entry(subject, now, built[subject]))
            continue
        existing = _read_existing(subject)
        if isinstance(existing, dict):
            subjects.append(
                _manifest_entry(
                    subject,
                    existing.get("generatedAt") or now,
                    int(existing.get("count") or 0),
                )
            )
    return {
        "generatedAt": now,
        "attribution": OGL_ATTRIBUTION,
        "subjects": subjects,
    }


def main(argv=None) -> int:
    api_key = (os.environ.get("OAK_API_KEY") or "").strip()
    if not api_key:
        print(
            "ERROR: the OAK_API_KEY environment variable is not set.\n"
            "       Request a free key at https://open-api.thenational.academy/ "
            "and export it before running:\n"
            "           export OAK_API_KEY=your-key-here",
            file=sys.stderr,
        )
        return 1

    built: dict[str, int] = {}

    for subject in SUBJECT_ORDER:
        try:
            questions = fetch_subject(subject, api_key)
            _write_json(subject_output_path(subject), build_subject_payload(subject, questions))
            built[subject] = len(questions)
            print(
                "Wrote {n} {s} question(s) to {path}".format(
                    n=len(questions),
                    s=subject,
                    path=os.path.relpath(subject_output_path(subject), ROOT),
                )
            )
        except Exception as exc:  # noqa: BLE001 - isolate per-subject failures
            print("ERROR: {s} failed: {msg}".format(s=subject, msg=exc), file=sys.stderr)
            print(
                "  keeping existing {path} unchanged.".format(
                    path=os.path.relpath(subject_output_path(subject), ROOT)
                ),
                file=sys.stderr,
            )

    if not built:
        print(
            "ERROR: every subject failed; no data files were written.",
            file=sys.stderr,
        )
        return 1

    _write_json(MANIFEST_PATH, build_manifest(built))
    print(
        "Wrote manifest to {path} (subjects: {subs})".format(
            path=os.path.relpath(MANIFEST_PATH, ROOT),
            subs=", ".join(sorted(built)),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
