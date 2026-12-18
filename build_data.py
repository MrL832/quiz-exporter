#!/usr/bin/env python3
"""Build ``data/computing_quizzes.json`` from the Oak National Academy Curriculum API.

The Oak Curriculum API (https://open-api.thenational.academy/) exposes the same
quiz content that powers Oak's lessons. This script pulls the Computing questions
for key stages 1-4, keeps only the questions that can be exported cleanly to
Blooket / Gimkit (single-answer, text-only, multiple choice) and writes a single
JSON file that the static front end (``index.html``) reads.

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
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://open-api.thenational.academy/api/v1"
SUBJECT = "computing"
KEY_STAGES = ("ks1", "ks2", "ks3", "ks4")

# Oak paginates with offset/limit (max 300) and signals more pages with a
# ``Link: <...>; rel="next"`` response header.
PAGE_LIMIT = 300

REQUEST_TIMEOUT = 60

OGL_ATTRIBUTION = (
    "Quiz questions \u00a9 Oak National Academy Limited, licensed under the "
    "Open Government Licence v3.0 (OGL v3.0). "
    "Source: Oak National Academy Curriculum API "
    "(https://open-api.thenational.academy/)."
)

OUTPUT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "computing_quizzes.json"
)

_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel\s*=\s*"?next"?', re.IGNORECASE)


class BuildError(RuntimeError):
    """Raised for any recoverable failure (network, API error, bad response)."""


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def _api_get(path_or_url: str, api_key: str, params: dict | None = None):
    """GET an Oak API resource. Returns ``(parsed_body, headers_dict)``.

    ``path_or_url`` may be an absolute URL (used to follow ``rel="next"`` links)
    or a path relative to :data:`API_BASE`.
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
            "User-Agent": "oak-computing-quiz-exporter/1.0",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            raw = response.read().decode("utf-8", errors="replace")
            body = json.loads(raw) if raw.strip() else None
            headers = {k.lower(): v for k, v in response.headers.items()}
            return body, headers
    except urllib.error.HTTPError as exc:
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


def fetch_restricted_lessons(key_stage: str, api_key: str) -> set[str]:
    """Return the set of lesson slugs Oak flags as third-party restricted.

    Calls ``/key-stages/{ks}/subject/{subject}/check-restricted`` first. The
    response is a record of ``lessonSlug -> "ogl-compatible" | "restricted"``.
    """
    path = "/key-stages/{ks}/subject/{subject}/check-restricted".format(
        ks=key_stage, subject=SUBJECT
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


def fetch_questions(key_stage: str, api_key: str) -> list:
    """Fetch every lesson (with its quizzes) for a key stage + subject."""
    path = "/key-stages/{ks}/subject/{subject}/questions".format(
        ks=key_stage, subject=SUBJECT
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


def iter_question_records(payload, key_stage: str, restricted: set[str]):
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


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def build_payload(questions: list[dict]) -> dict:
    return {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subject": SUBJECT,
        "attribution": OGL_ATTRIBUTION,
        "count": len(questions),
        "keyStages": list(KEY_STAGES),
        "questions": questions,
    }


def write_output(questions: list[dict]) -> None:
    output_dir = os.path.dirname(OUTPUT_PATH)
    os.makedirs(output_dir, exist_ok=True)
    payload = build_payload(questions)

    # Only ever written once everything above has succeeded, so a failed run
    # never clobbers an existing data/computing_quizzes.json.
    tmp_path = OUTPUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp_path, OUTPUT_PATH)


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

    all_questions: list[dict] = []

    try:
        for key_stage in KEY_STAGES:
            print("Checking restricted content for {ks}...".format(ks=key_stage))
            restricted = fetch_restricted_lessons(key_stage, api_key)
            print(
                "  {n} lesson(s) flagged as third-party restricted".format(
                    n=len(restricted)
                )
            )

            print("Fetching {subject} questions for {ks}...".format(
                subject=SUBJECT, ks=key_stage
            ))
            payload = fetch_questions(key_stage, api_key)
            before = len(all_questions)
            for record in iter_question_records(payload, key_stage, restricted):
                all_questions.append(record)
            print(
                "  kept {n} clean question(s)".format(
                    n=len(all_questions) - before
                )
            )

        write_output(all_questions)
    except BuildError as exc:
        print("ERROR: {msg}".format(msg=exc), file=sys.stderr)
        print(
            "No file was written; any existing data/computing_quizzes.json is "
            "unchanged.",
            file=sys.stderr,
        )
        return 1

    print(
        "Wrote {n} question(s) to {path}".format(
            n=len(all_questions),
            path=os.path.relpath(OUTPUT_PATH, os.path.dirname(os.path.abspath(__file__))),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
