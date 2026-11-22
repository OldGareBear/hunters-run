"""Online forms: the field format, and checking a person's answers against it.

A form is a JSON object, which is also what Export gives and Import takes:

    {
      "title": "Architectural review request",
      "description": "Ask before changing the outside of your home.",
      "recipients": ["arb@example.com"],        # who gets each submission
      "notify_management": true,                 # also management's addresses
      "copy_submitter": true,                    # send the person a copy too
      "fields": [
        {"key": "about", "type": "section", "label": "About you"},
        {"key": "name", "type": "text", "label": "Name", "required": true, "prefill": "name"},
        {"key": "project", "type": "checkboxes", "label": "Project",
         "options": ["Deck", "Patio", "Other"], "required": true},
        {"key": "deck_material", "type": "radio", "label": "Deck material",
         "options": ["Wood", "Composite"], "show_if": {"field": "project", "value": "Deck"}},
        {"key": "insurance", "type": "file", "label": "Proof of insurance", "multiple": true},
        {"key": "signature", "type": "signature", "label": "Owner's signature", "required": true}
      ]
    }

Field types: section (a heading and text, no answer), text, textarea, email, phone, date,
number, select, radio, checkboxes (pick any), checkbox (one box to tick), file and
signature (the person types their full name). Any field may have help, required,
show_if (shown only when another field's answer is, or includes, a value) and, for text,
email and signature, prefill from the person's account (name, email or unit).

This module imports nothing from the app, so it can be tested on its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

FIELD_TYPES = (
    "section",
    "text",
    "textarea",
    "email",
    "phone",
    "date",
    "number",
    "select",
    "radio",
    "checkboxes",
    "checkbox",
    "file",
    "signature",
)
CHOICE_TYPES = {"select", "radio", "checkboxes"}
PREFILL = {"name", "email", "unit"}
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,59}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,58}$")
EMAIL_RE = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")
FIELD_KEYS = {
    "key",
    "type",
    "label",
    "help",
    "required",
    "options",
    "show_if",
    "prefill",
    "multiple",
    "max_length",
}
FORM_KEYS = {"title", "description", "recipients", "notify_management", "copy_submitter", "fields"}
MAX_FIELDS = 200
DEFAULT_MAX = {"text": 300, "textarea": 5000, "signature": 200}


class FormError(ValueError):
    pass


@dataclass(frozen=True)
class Field:
    key: str
    type: str
    label: str
    help: str = ""
    required: bool = False
    options: tuple[str, ...] = ()
    show_if: tuple[str, str] | None = None  # (field key, value)
    prefill: str = ""
    multiple: bool = False
    max_length: int = 0

    @property
    def answers(self) -> bool:
        return self.type not in ("section", "file")

    def to_json(self) -> dict:
        out: dict = {"key": self.key, "type": self.type, "label": self.label}
        if self.help:
            out["help"] = self.help
        if self.required:
            out["required"] = True
        if self.options:
            out["options"] = list(self.options)
        if self.show_if:
            out["show_if"] = {"field": self.show_if[0], "value": self.show_if[1]}
        if self.prefill:
            out["prefill"] = self.prefill
        if self.multiple:
            out["multiple"] = True
        if self.max_length and self.max_length != DEFAULT_MAX.get(self.type):
            out["max_length"] = self.max_length
        return out


@dataclass
class FormSpec:
    title: str
    fields: list[Field]
    description: str = ""
    recipients: list[str] = field(default_factory=list)
    notify_management: bool = False
    copy_submitter: bool = True

    def to_json(self) -> dict:
        return {
            "title": self.title,
            "description": self.description,
            "recipients": list(self.recipients),
            "notify_management": self.notify_management,
            "copy_submitter": self.copy_submitter,
            "fields": [f.to_json() for f in self.fields],
        }


def parse_field(raw, where: str = "field") -> Field:
    if not isinstance(raw, dict):
        raise FormError(f"{where} must be an object")
    unknown = set(raw) - FIELD_KEYS
    if unknown:
        raise FormError(f"{where}: unknown setting(s) {sorted(unknown)}")
    key = str(raw.get("key", ""))
    where = f"field {key!r}" if key else where
    if not KEY_RE.match(key):
        raise FormError(
            f"{where}: keys use lower-case letters, digits and _, starting with a letter"
        )
    ftype = raw.get("type", "text")
    if ftype not in FIELD_TYPES:
        raise FormError(f"{where}: type must be one of {', '.join(FIELD_TYPES)}")
    label = str(raw.get("label") or "").strip()
    if not label:
        raise FormError(f"{where} needs a label")
    options = raw.get("options", [])
    if ftype in CHOICE_TYPES:
        if not isinstance(options, list) or not options:
            raise FormError(f"{where}: list its options")
        options = [str(o).strip() for o in options]
        if any(not o for o in options) or len(set(options)) != len(options):
            raise FormError(f"{where}: options must be different and not blank")
    elif options:
        raise FormError(f"{where}: only select, radio and checkboxes have options")
    show_if = raw.get("show_if")
    if show_if is not None:
        if not isinstance(show_if, dict) or set(show_if) != {"field", "value"}:
            raise FormError(f"{where}: show_if needs a field and a value")
        show_if = (str(show_if["field"]), str(show_if["value"]))
    prefill = str(raw.get("prefill") or "")
    if prefill and (prefill not in PREFILL or ftype not in ("text", "email", "signature")):
        raise FormError(f"{where}: prefill is name, email or unit, on a text or email field")
    for flag in ("required", "multiple"):
        if not isinstance(raw.get(flag, False), bool):
            raise FormError(f"{where}: {flag} must be true or false")
    max_length = raw.get("max_length", DEFAULT_MAX.get(ftype, 0))
    if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length < 0:
        raise FormError(f"{where}: max_length must be a whole number")
    return Field(
        key=key,
        type=ftype,
        label=label,
        help=str(raw.get("help") or "").strip(),
        required=bool(raw.get("required", False)) and ftype != "section",
        options=tuple(options),
        show_if=show_if,
        prefill=prefill,
        multiple=bool(raw.get("multiple", False)) and ftype == "file",
        max_length=min(max_length, 20000),
    )


def parse_fields(raw) -> list[Field]:
    if not isinstance(raw, list):
        raise FormError("fields must be a list")
    if len(raw) > MAX_FIELDS:
        raise FormError(f"a form can have at most {MAX_FIELDS} fields")
    fields_ = [parse_field(f, f"field {i + 1}") for i, f in enumerate(raw)]
    seen: dict[str, Field] = {}
    for f in fields_:
        if f.key in seen:
            raise FormError(f"field {f.key!r} is listed twice")
        if f.show_if:
            target = seen.get(f.show_if[0])
            if target is None:
                raise FormError(f"field {f.key!r}: show_if must name a field above it")
            if target.type in CHOICE_TYPES and f.show_if[1] not in target.options:
                raise FormError(f"field {f.key!r}: {f.show_if[1]!r} isn't one of the options")
        seen[f.key] = f
    return fields_


def parse_recipients(raw) -> list[str]:
    if isinstance(raw, str):
        raw = [a for a in re.split(r"[,\s;]+", raw) if a]
    if not isinstance(raw, list):
        raise FormError("recipients must be a list of email addresses")
    out = []
    for a in raw:
        a = str(a).strip()
        if not EMAIL_RE.match(a):
            raise FormError(f"{a!r} isn't an email address")
        if a.lower() not in {x.lower() for x in out}:
            out.append(a)
    return out


def parse_form(raw) -> FormSpec:
    if not isinstance(raw, dict):
        raise FormError("a form is a JSON object with a title and fields")
    unknown = set(raw) - FORM_KEYS
    if unknown:
        raise FormError(f"unknown setting(s) {sorted(unknown)}")
    title = str(raw.get("title") or "").strip()
    if not title:
        raise FormError("the form needs a title")
    for flag in ("notify_management", "copy_submitter"):
        if not isinstance(raw.get(flag, False), bool):
            raise FormError(f"{flag} must be true or false")
    return FormSpec(
        title=title[:200],
        description=str(raw.get("description") or "").strip(),
        fields=parse_fields(raw.get("fields", [])),
        recipients=parse_recipients(raw.get("recipients", [])),
        notify_management=bool(raw.get("notify_management", False)),
        copy_submitter=bool(raw.get("copy_submitter", True)),
    )


# --- Answers -------------------------------------------------------------------------


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def visible(f: Field, answers: dict) -> bool:
    if not f.show_if:
        return True
    key, value = f.show_if
    return value in _as_list(answers.get(key))


def visible_fields(fields_: list[Field], answers: dict) -> list[Field]:
    """Fields shown for these answers. A field hidden by a hidden field is hidden too."""
    shown: list[Field] = []
    keys: set[str] = set()
    for f in fields_:
        if f.show_if and f.show_if[0] not in keys:
            continue
        if visible(f, answers):
            shown.append(f)
            keys.add(f.key)
    return shown


def clean(fields_: list[Field], form_data) -> dict:
    """Answers from a submitted HTML form (anything with get and getlist), as saved in a
    draft: trimmed, cut to length, choices kept only when they're options. Nothing is
    required yet."""
    out: dict = {}
    for f in fields_:
        if not f.answers:
            continue
        if f.type == "checkboxes":
            picked = [v for v in form_data.getlist(f.key) if v in f.options]
            if picked:
                out[f.key] = picked
            continue
        raw = form_data.get(f.key)
        if raw is None:
            continue
        value = str(raw).replace("\r\n", "\n").strip()
        if f.type == "checkbox":
            if value:
                out[f.key] = True
            continue
        if f.type in ("select", "radio") and value not in f.options:
            continue
        if f.max_length:
            value = value[: f.max_length]
        if value:
            out[f.key] = value
    return out


def problems(fields_: list[Field], answers: dict, files: dict[str, int]) -> dict[str, str]:
    """What stops these answers being submitted, by field key. `files` counts the files
    saved for each file field."""
    errors: dict[str, str] = {}
    for f in visible_fields(fields_, answers):
        if f.type == "section":
            continue
        if f.type == "file":
            if f.required and not files.get(f.key):
                errors[f.key] = "Attach a file."
            continue
        value = answers.get(f.key)
        if value in (None, "", []):
            if f.required:
                errors[f.key] = "Tick this box." if f.type == "checkbox" else "Fill this in."
            continue
        if f.type == "email" and not EMAIL_RE.match(str(value)):
            errors[f.key] = "Enter an email address."
        elif f.type == "phone" and len(re.sub(r"\D", "", str(value))) < 7:
            errors[f.key] = "Enter a phone number."
        elif f.type == "date":
            try:
                date.fromisoformat(str(value))
            except ValueError:
                errors[f.key] = "Enter a date."
        elif f.type == "number":
            try:
                float(str(value).replace(",", ""))
            except ValueError:
                errors[f.key] = "Enter a number."
    return errors


def display(f: Field, value) -> str:
    """An answer as text for the finished copy."""
    if value in (None, "", []):
        return ""
    if f.type == "checkboxes":
        return ", ".join(_as_list(value))
    if f.type == "checkbox":
        return "Yes"
    if f.type == "date":
        try:
            return date.fromisoformat(str(value)).strftime("%B %-d, %Y")
        except ValueError:
            return str(value)
    return str(value)
