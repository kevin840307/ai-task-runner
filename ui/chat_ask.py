"""Normalized Project Chat Ask / clarification schema.

This module owns only the transport model for interactive questions. Persistence
belongs to ChatService; Agent-specific question transport belongs to adapters.
"""
from __future__ import annotations

import re
from typing import Any

MODEL_ASK_SOURCE = "agent_form"
MAX_QUESTIONS = 12
MAX_OPTIONS = 4
MAX_HEADER = 80
MAX_PROMPT = 1200
MAX_OPTION_TEXT = 240
MAX_ANSWER_TEXT = 4000


def _text(value: Any, label: str, limit: int, *, required: bool = True) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label} is required")
    if len(text) > limit:
        raise ValueError(f"{label} is too long")
    return text


def normalize_questions(raw: Any) -> list[dict[str, Any]]:
    """Return the one canonical Ask question shape used by API and UI."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("Ask questions must be a non-empty list")
    if len(raw) > MAX_QUESTIONS:
        raise ValueError(f"Ask supports at most {MAX_QUESTIONS} questions")

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, value in enumerate(raw):
        if not isinstance(value, dict):
            raise ValueError("Ask question must be an object")
        question_id = _text(
            value.get("question_id") or value.get("id") or f"q{index + 1}",
            "Ask question id",
            80,
        )
        if question_id in seen:
            raise ValueError("Ask question ids must be unique")
        seen.add(question_id)

        prompt = _text(
            value.get("prompt") or value.get("question"),
            "Ask question",
            MAX_PROMPT,
        )
        header = _text(
            value.get("header") or f"Question {index + 1}",
            "Ask header",
            MAX_HEADER,
        )
        raw_options = value.get("options")
        kind = str(value.get("kind") or ("choice" if raw_options else "text")).strip().lower()
        if value.get("multiple") is True and kind == "choice":
            kind = "multi_choice"
        if kind not in {"choice", "multi_choice", "text"}:
            raise ValueError("Ask question kind must be choice, multi_choice, or text")

        options: list[dict[str, str]] = []
        option_seen: set[str] = set()
        if kind in {"choice", "multi_choice"}:
            if not isinstance(raw_options, list) or not raw_options:
                raise ValueError("Choice Ask question requires options")
            if len(raw_options) > MAX_OPTIONS:
                raise ValueError(
                    f"Choice Ask question supports at most {MAX_OPTIONS} options plus Other"
                )
            for option in raw_options:
                if isinstance(option, dict):
                    option_value = _text(
                        option.get("value") or option.get("label"),
                        "Ask option value",
                        MAX_OPTION_TEXT,
                    )
                    label = _text(
                        option.get("label") or option_value,
                        "Ask option label",
                        MAX_OPTION_TEXT,
                    )
                    description = _text(
                        option.get("description"),
                        "Ask option description",
                        MAX_OPTION_TEXT,
                        required=False,
                    )
                else:
                    option_value = _text(option, "Ask option value", MAX_OPTION_TEXT)
                    label = option_value
                    description = ""
                if option_value in option_seen:
                    raise ValueError("Ask option values must be unique")
                option_seen.add(option_value)
                options.append({
                    "value": option_value,
                    "label": label,
                    "description": description,
                })
        elif raw_options not in (None, [], ()):
            raise ValueError("Text Ask question cannot define options")

        result.append({
            "question_id": question_id,
            "header": header,
            "prompt": prompt,
            "kind": kind,
            "options": options,
            "allow_other": kind in {"choice", "multi_choice"},
        })
    return result


def validate_answers(
    questions: list[dict[str, Any]],
    raw: Any,
) -> dict[str, Any]:
    """Validate and canonicalize a complete answer set for one Ask."""
    if not isinstance(raw, dict):
        raise ValueError("Ask answers must be an object")
    expected = {item["question_id"] for item in questions}
    unknown = set(str(key) for key in raw) - expected
    if unknown:
        raise ValueError(f"Unknown Ask answer: {sorted(unknown)[0]}")

    result: dict[str, Any] = {}
    for question in questions:
        question_id = question["question_id"]
        if question_id not in raw:
            raise ValueError(f"Ask answer is required: {question_id}")
        answer = raw[question_id]
        if question["kind"] == "text":
            result[question_id] = _text(
                answer,
                "Ask text answer",
                MAX_ANSWER_TEXT,
            )
            continue

        values = {item["value"] for item in question["options"]}
        if question["kind"] == "multi_choice":
            if not isinstance(answer, dict):
                raise ValueError(f"Ask multi-choice answer must be an object: {question_id}")
            raw_values = answer.get("values", [])
            if not isinstance(raw_values, list):
                raise ValueError(f"Ask multi-choice values must be a list: {question_id}")
            selected_values: list[str] = []
            for raw_value in raw_values:
                selected = _text(raw_value, "Ask choice answer", MAX_OPTION_TEXT)
                if selected not in values:
                    raise ValueError(f"Invalid Ask option for {question_id}")
                if selected not in selected_values:
                    selected_values.append(selected)
            custom = ""
            if "other" in answer and str(answer.get("other") or "").strip():
                custom = _text(answer.get("other"), "Ask custom answer", MAX_ANSWER_TEXT)
            if not selected_values and not custom:
                raise ValueError(f"Ask answer is required: {question_id}")
            result[question_id] = {"values": selected_values}
            if custom:
                result[question_id]["other"] = custom
            continue
        if isinstance(answer, dict) and "other" in answer:
            custom = _text(answer.get("other"), "Ask custom answer", MAX_ANSWER_TEXT)
            result[question_id] = {"other": custom}
            continue
        selected = answer.get("value") if isinstance(answer, dict) else answer
        selected_text = _text(selected, "Ask choice answer", MAX_OPTION_TEXT)
        if selected_text not in values:
            raise ValueError(f"Invalid Ask option for {question_id}")
        result[question_id] = {"value": selected_text}
    return result



def format_ask_reply(
    questions: list[dict[str, Any]], answers: dict[str, Any], *, include_prompts: bool = False,
) -> str:
    """Render validated answers using the labels the user saw in the form."""
    lines = []
    for index, question in enumerate(questions, start=1):
        answer = answers[question["question_id"]]
        if question["kind"] == "text":
            text = answer
        else:
            labels = {option["value"]: option["label"] for option in question["options"]}
            selected = answer.get("values", [answer["value"]] if "value" in answer else [])
            parts = [labels[value] for value in selected]
            if answer.get("other"):
                parts.append(answer["other"])
            text = ", ".join(parts)
        if include_prompts:
            lines.append(f"Question: {question['prompt']}\nAnswer: {text}")
        else:
            lines.append(f"{index}. {question['header']}: {text}" if len(questions) > 1 else text)
    return "\n".join(lines)


_ASK_INVITATION = re.compile(
    r"^(?:(?:請|请|現在|现在|先|你可以|你能不能)\s*)*(?:(?:隨便|随便|任意|隨機|随机|直接|來|来)\s*)?"
    r"問我(?=\s|[一兩两幾几个個題题問问题些]|[，。！!？?、]|$)"
    r"|^(?:(?:please|can you|could you)\s+)?ask me(?:\s+(?:a|one|any|some|anything|something|\d+)\b|[.!?]|$)",
    re.IGNORECASE,
)


_ASK_LIST_ITEM = re.compile(r"^(?:[-+*]\s+|(?:\d+|[A-Za-z])[.)）、]\s*)(.+)$")
_ASK_BOLD = r"\*\*([^*\n]+)\*\*"
_ASK_DESCRIBED_OPTION = re.compile(_ASK_BOLD + r"\s*[-–—:：]\s*(\S.*)")
_ASK_INLINE_PAIR = re.compile(
    _ASK_BOLD + r"(?:\s+[\w-]+){0,2}\s*(?:\bor\b|或者?|／)\s*" + _ASK_BOLD,
    re.IGNORECASE,
)
_ASK_MULTIPLE = re.compile(r"多[選选]|[複复][選选]|\b(?:multi[- ](?:select|choice)|(?:choose|select) multiple)\b", re.IGNORECASE)


def invited_plain_questions(message: str, answer: str) -> list[dict[str, Any]] | None:
    """Recover explicitly requested questions and their visible Markdown options."""
    if not _ASK_INVITATION.match(message.strip().replace("问", "問")):
        return None
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    prompts = []
    for index, line in enumerate(lines):
        item = _ASK_LIST_ITEM.fullmatch(line)
        text = (item[1] if item else line).strip("*_").strip()
        if text.endswith(("?", "？")) and len(text) <= MAX_PROMPT:
            prompts.append((index, text))

    questions = []
    for number, (index, prompt) in enumerate(prompts[:MAX_QUESTIONS], start=1):
        end = prompts[number][0] if number < len(prompts) else len(lines)
        options: dict[str, str] = {}
        for line in lines[index + 1:end]:
            option = _ASK_LIST_ITEM.fullmatch(line)
            if option is None:
                break
            described = _ASK_DESCRIBED_OPTION.fullmatch(option[1])
            if described:
                label, description = (part.strip() for part in described.groups())
            else:
                label, description = option[1].strip("*_").strip(), ""
            options.setdefault(label, description)
        if not options:
            pairs = _ASK_INLINE_PAIR.findall(prompt)
            if len(pairs) == 1:
                options = {label.strip(): "" for label in pairs[0]}
        question: dict[str, Any] = {
            "id": f"q{number}", "header": "提問" if re.search(r"[㐀-鿿]", prompt) else "Question",
            "question": re.sub(_ASK_BOLD, r"\1", prompt), "kind": "text",
        }
        if 1 < len(options) <= MAX_OPTIONS and all(
            0 < len(label) <= MAX_OPTION_TEXT and len(description) <= MAX_OPTION_TEXT
            for label, description in options.items()
        ):
            question["kind"] = "multi_choice" if _ASK_MULTIPLE.search(f"{message}\n{prompt}") else "choice"
            question["options"] = [
                {"value": label, "label": label, "description": description}
                for label, description in options.items()
            ]
        questions.append(question)
    return questions or None


def normalize_agent_questions(raw: Any) -> list[dict[str, Any]]:
    """Validate Agent-provided fields before normalizing them for the Ask UI."""
    if not isinstance(raw, list):
        raise ValueError("Agent Ask questions must be an array")
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"id", "header", "question", "kind", "options"}:
            raise ValueError("Invalid Agent Ask question fields")
        for field in ("id", "header", "question", "kind"):
            if not isinstance(item.get(field), str) or not item[field].strip():
                raise ValueError(f"Agent Ask question {field} must be a non-empty string")
        if item["kind"] not in {"choice", "multi_choice", "text"}:
            raise ValueError("Invalid Agent Ask question kind")
        if "options" in item:
            if not isinstance(item["options"], list):
                raise ValueError("Agent Ask options must be an array")
            for option in item["options"]:
                if not isinstance(option, dict) or set(option) - {"value", "label", "description"}:
                    raise ValueError("Invalid Agent Ask option fields")
                if any(not isinstance(option.get(field), str) or not option[field].strip() for field in ("value", "label")):
                    raise ValueError("Agent Ask options require string values and labels")
                if "description" in option and not isinstance(option["description"], str):
                    raise ValueError("Agent Ask option description must be a string")
    return normalize_questions(raw)


def demo_questions() -> list[dict[str, Any]]:
    """Deterministic explicit Ask fixture used by @ask-demo only."""
    return normalize_questions([
        {
            "id": "approach",
            "header": "Approach",
            "question": "Which implementation approach should this Chat use?",
            "options": [
                {"value": "safe", "label": "Safe", "description": "Prefer the narrowest compatible change."},
                {"value": "clean", "label": "Clean", "description": "Prefer the cleaner architecture even if broader."},
            ],
        },
        {
            "id": "features",
            "header": "Features",
            "question": "Which areas should the Agent prioritize?",
            "kind": "multi_choice",
            "options": [
                {"value": "queue", "label": "Queue", "description": "Preserve queued-next-turn behavior."},
                {"value": "ask", "label": "Ask", "description": "Preserve clarification flow."},
                {"value": "tasks", "label": "Tasks", "description": "Preserve Task creation flow."},
            ],
        },
        {
            "id": "reason",
            "header": "Reason",
            "question": "Add any context the Agent should consider.",
            "kind": "text",
        },
    ])
