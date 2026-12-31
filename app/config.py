"""Application settings.

Values come from, in order of precedence: environment variables, an AWS Secrets
Manager secret (when AWS_SECRETS_MANAGER_SECRET_ID is set), a local .env file,
then the defaults below. In production keep every secret in Secrets Manager and
only non-secret settings in the environment.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from app import brand_icons
from app.amenities import DEFAULT_AMENITIES, AmenityGroup, parse_amenities

DEV_SECRET = "dev-insecure-secret-change-me"  # noqa: S105


SECRETS_ID_ENV = "AWS_SECRETS_MANAGER_SECRET_ID"


@dataclass(frozen=True)
class ModelInfo:
    """What the portal needs to know about a Claude model to call it and count its cost."""

    input_per_mtok: float  # USD per million tokens
    output_per_mtok: float
    # The `thinking` type that turns extended thinking off, or None where it can't be
    # (effort is then the only control). Each of these 400s on the other models.
    thinking_off: str | None
    fallbacks: bool  # server-side refusal fallback (`fallbacks: "default"`)


# Where thinking can't be turned off, max_tokens covers the thinking and the answer
# together; at the usual 2,000 answers would often be cut short.
ALWAYS_THINKING_MIN_TOKENS = 4000

MODELS = {
    # Haiku's price is for prompts up to 100K tokens; the portal's are about 6K.
    "claude-haiku-5-5": ModelInfo(0.10, 0.50, "disabled", fallbacks=False),
    "claude-sonnet-5-5": ModelInfo(2.0, 10.0, "between_tools", fallbacks=True),
    "claude-opus-5-5": ModelInfo(4.0, 20.0, None, fallbacks=True),
}


def _secret(**kw) -> Any:
    """A setting that is a secret: never shown in reprs or logs."""
    return Field(default="", repr=False, **kw)


class SecretsManagerSource(PydanticBaseSettingsSource):
    """Loads settings from one AWS Secrets Manager secret holding a JSON object.

    Keys are setting names in upper case, e.g. {"SECRET_KEY": "...", "DATABASE_URL": "..."}.
    The secret is read once at start-up. AWS credentials and region come from the
    usual places (the task or instance role, AWS_REGION).
    """

    def __init__(self, settings_cls: type[BaseSettings], client: Any = None) -> None:
        super().__init__(settings_cls)
        self._client = client
        self._values: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._values is not None:
            return self._values
        secret_id = os.environ.get(SECRETS_ID_ENV, "").strip()
        if not secret_id:
            self._values = {}
            return self._values
        client = self._client
        if client is None:
            import boto3

            client = boto3.client("secretsmanager")
        raw = client.get_secret_value(SecretId=secret_id)["SecretString"]
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{SECRETS_ID_ENV} must point at a JSON secret") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{SECRETS_ID_ENV} must point at a JSON object")
        fields = self.settings_cls.model_fields
        self._values = {k.lower(): v for k, v in data.items() if k.lower() in fields}
        return self._values

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._load().get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._load())


class Settings(BaseSettings):
    # hide_input_in_errors: a bad setting must not print the others (secrets included)
    # into the logs.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (
            init_settings,
            env_settings,
            SecretsManagerSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )

    # --- App ---------------------------------------------------------------
    app_env: Literal["development", "test", "production"] = "development"
    hoa_name: str = "HOA Portal"
    # The little picture beside the HOA's name in the top bar: one of app/brand_icons.py's
    # names (logo, the public site's logo; house, tree, leaf, flower, sun, hills, mailbox),
    # or "none" for the name alone.
    # An administrator picks it on the Setup page.
    topbar_icon: str = brand_icons.DEFAULT
    base_url: str = "http://localhost:8000"
    # The domain each community's address is a name under, e.g. "zencommons.com" for
    # huntersrun.zencommons.com (DEPLOY.md, step 9). An address under it that is no
    # community's BASE_URL gets "not found" rather than the first community.
    web_domain: str = ""

    # --- Sign-up (the platform's own address) ---------------------------------
    # WEB_DOMAIN itself and www under it are the platform's address, where a new HOA signs
    # up (app/platform.py). Sign-up opens once PLATFORM_EMAIL_FROM is set (and, through
    # Gmail, PLATFORM_SMTP_USERNAME and PLATFORM_SMTP_PASSWORD): the platform's own sending
    # address, e.g. "Zen Commons <hello@example.com>". Its display name is the platform's
    # name. A community that has no mail of its own sends from it too, never from the
    # first community's. PLATFORM_EMAIL_PROVIDER=ses sends it through Amazon SES from an
    # address on the SES domain (DEPLOY.md, step 6), while EMAIL_PROVIDER stays smtp for
    # the first community's Gmail; empty means the same as EMAIL_PROVIDER.
    platform_email_from: str = ""
    platform_email_provider: Literal["", "smtp", "ses", "postmark"] = ""
    # Where replies to the platform's own mail go (sign-up, access requests), when the
    # sending address takes no mail, e.g. an SES address on the domain. Mail an HOA sends
    # from the platform's address keeps no reply-to, so its readers never reach you.
    platform_email_reply_to: str = ""
    platform_smtp_username: str = ""
    platform_smtp_password: str = _secret()
    # Payments on Stripe's own checkout page (app/services/billing.py, DEPLOY.md step 17).
    # The keys go in the secret; the price ids come from the Stripe Dashboard. The words
    # are what the Billing page says each costs, e.g. "$10 a month".
    stripe_secret_key: str = _secret()
    stripe_webhook_secret: str = _secret()
    stripe_plan_price_id: str = ""
    stripe_setup_price_id: str = ""
    stripe_plan_words: str = ""
    stripe_setup_words: str = ""
    # A new HOA's free first month, in days (app/services/trial.py); 0 turns it off.
    trial_days: int = Field(default=30, ge=0, le=365)
    # The version of the Terms of Service and Privacy Policy (app/services/terms.py), like
    # 2026-12-01. Empty uses the version in app/services/terms.py, "off" turns the "I agree"
    # step off, and a new name asks everyone again.
    terms_version: str = Field(default="", max_length=40)
    # Who hears about each new sign-up, comma separated.
    signup_notify_emails: str = ""
    # New HOAs ask for access and the owner approves each one (app/access.py); false lets
    # anyone sign up straight away.
    signup_by_request: bool = True
    # At most this many sign-ups are started in any 24 hours; 0 closes sign-up.
    signups_per_day: int = Field(default=10, ge=0)
    # A new HOA's Hunter budget, USD a month, until it's changed with set-community.
    signup_hunter_budget_usd: float = Field(default=2.0, ge=0)
    secret_key: str = Field(default=DEV_SECRET, repr=False)
    database_url: str = Field(default="sqlite:///./dev.db", repr=False)
    # Open a fresh database connection per request instead of keeping a pool. Use it
    # on AWS Lambda with a database that sleeps when idle (Neon): an idle pooled
    # connection would go stale while the database sleeps.
    database_null_pool: bool = False
    # On AWS Lambda: the function that runs background work (email, Dropbox sync).
    # When set, the web function hands that work to it instead of doing it in-request.
    tasks_function_name: str = ""

    # --- Sessions & tokens -------------------------------------------------
    session_cookie_name: str = "hoa_session"
    session_cookie_secure: bool = False
    session_ttl_hours: int = 24 * 14
    invite_ttl_hours: int = 24 * 7
    password_reset_ttl_minutes: int = 60
    login_max_failures: int = 5
    login_lockout_minutes: int = 15
    min_password_length: int = 12

    # --- Storage -----------------------------------------------------------
    # Where documents come from:
    #   dropbox: the board keeps them in a Dropbox folder; the portal reads and indexes
    #            them, and the subfolder a file is in decides who can see it.
    #   upload:  people upload through the portal; files go to STORAGE_BACKEND.
    document_source: Literal["upload", "dropbox"] = "upload"
    dropbox_app_key: str = ""
    dropbox_app_secret: str = _secret()
    dropbox_refresh_token: str = _secret()
    dropbox_root: str = "/HOA Portal"
    # For a Dropbox team space, the namespace that DROPBOX_ROOT is inside: a team folder's
    # own namespace id (then DROPBOX_ROOT is the path inside it), or the team's root
    # namespace (then DROPBOX_ROOT starts with the team folder's name). Empty means the
    # connected account's own folder, which is right for a personal or older team account.
    dropbox_namespace_id: str = ""
    # Subfolder (relative to DROPBOX_ROOT) -> groups who can see files in it. A file
    # takes the deepest matching folder; files outside every listed folder are ignored.
    dropbox_folder_roles: str = json.dumps(
        {
            "Everyone": ["board", "management", "homeowner"],
            "Board and Management": ["board", "management"],
            "Board": ["board"],
            "Management": ["management"],
        }
    )
    # Let the Documents page add files to the Dropbox folder (Add documents). The Dropbox
    # app then needs the files.content.write scope and a new refresh token: DEPLOY.md,
    # step 13, which turns this on. The portal still never replaces, moves or deletes a file.
    dropbox_can_add: bool = False
    # Let each HOA connect its own Dropbox from the Setup page with the deployment's app
    # (DROPBOX_APP_KEY and _SECRET), once its return address is registered (DEPLOY.md 16).
    dropbox_connect: bool = False
    dropbox_sync_minutes: int = 10
    dropbox_max_file_mb: int = 50
    # Send larger downloads straight from Dropbox (a link that works for 4 hours)
    # instead of through the portal. 0 = never. AWS Lambda responses are capped at
    # 6 MB, so set this to 4 there.
    download_redirect_over_mb: int = 0

    # Storage for portal uploads (DOCUMENT_SOURCE=upload).
    storage_backend: Literal["local", "s3"] = "local"
    # Master key for encrypting uploaded files on disk. 32 bytes, urlsafe base64.
    # Generate: python -m app.cli generate-key
    storage_encryption_key: str = _secret()
    # Seals each community's own passwords and each document store's token in the
    # database (32 random bytes, base64). Only needed once a community or store has one.
    secrets_encryption_key: str = _secret()
    local_storage_dir: str = "./var/documents"
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_prefix: str = "documents/"
    s3_kms_key_id: str = ""  # KMS key id/ARN/alias for SSE-KMS
    s3_endpoint_url: str = ""  # optional, e.g. for S3-compatible stores
    max_upload_mb: int = 25

    # --- Search -------------------------------------------------------------
    # How the assistant finds passages:
    #   keyword: Postgres full-text search (word stems, ranked). Needs no other account.
    #   vector:  embeddings from EMBEDDING_PROVIDER (voyage for real use) and pgvector.
    #   hybrid:  both, fused by rank. Until the embeddings exist (no VOYAGE_API_KEY yet,
    #            or a reindex still running) or when Voyage fails, it's keyword search.
    retrieval: Literal["keyword", "vector", "hybrid"] = "hybrid"
    # Before searching, the assistant rewrites the question as search terms ("Can I put up
    # a fence?" also looks for fencing, approval, architectural review). One small model
    # call per question, counted in the monthly budget. Off without the assistant.
    search_rewrite: bool = True
    # How long the rewrite and the question's embedding may each take before search goes
    # on without them, in seconds. Both come before the answer (up to 18 s), and API
    # Gateway gives up at 29 s.
    search_timeout_s: float = Field(default=4.0, gt=0, le=5)
    # How many passages each search brings to the fusion before the best RAG_TOP_K go on.
    search_candidates: int = Field(default=30, ge=5, le=200)
    # Rules and governing documents rank a little higher than minutes or newsletters
    # that mention the same thing. 1 turns it off.
    search_governing_boost: float = Field(default=1.25, ge=1, le=3)
    # A passage from an older edition of a document (the 2020 handbook beside the 2026
    # one) counts for this much of its score, unless the question asks about history
    # ("when did ...", "used to", a year). 1 turns it off. See app/services/editions.py.
    search_older_edition_weight: float = Field(default=0.3, gt=0, le=1)
    # Two documents whose wording is at least this much the same are editions of one
    # another, whatever they're called or wherever they're filed. 1 turns it off.
    edition_shared_text: float = Field(default=0.2, gt=0, le=1)

    # --- Embeddings ---------------------------------------------------------
    embedding_provider: Literal["hashing", "voyage"] = "hashing"
    embedding_dim: int = 1024
    voyage_api_key: str = _secret()
    voyage_model: str = "voyage-4"
    # Passages embedded per worker pass, so a reindex finishes on its own.
    embed_per_pass: int = Field(default=600, ge=0)

    # --- Chat / RAG ---------------------------------------------------------
    llm_provider: Literal["anthropic", "offline"] = "anthropic"
    anthropic_api_key: str = _secret()
    # The cheapest current model; answering from a few quoted passages doesn't need more.
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Extended thinking costs output tokens; answers here are lookups, so it's off.
    anthropic_thinking: bool = False
    # Cap on each answer's output. The prompt asks for about 150 words; the cap leaves
    # room for the citations, which count as output too, so answers aren't cut short.
    anthropic_max_tokens: int = 2000
    anthropic_fallbacks: bool = False  # server-side refusal fallback (not on Haiku)
    # Usage limits. Questions per person per day (HOA_TIMEZONE), and a portal-wide
    # budget per calendar month: once the month's estimated spend reaches it, the
    # assistant pauses until the 1st and points people to management. 0 = no limit.
    chat_daily_limit_per_user: int = 20
    chat_monthly_budget_usd: float = 5.0
    # Prices used for the estimate, in USD per million tokens. Leave them unset for a
    # model in MODELS above and its prices are used; set both for any other model.
    chat_price_input_per_mtok: float | None = None
    chat_price_output_per_mtok: float | None = None
    rag_top_k: int = 8
    rag_min_score: float = 0.15
    rag_history_turns: int = 6
    chunk_size_chars: int = 1800
    chunk_overlap_chars: int = 250

    # --- Email --------------------------------------------------------------
    email_provider: Literal["console", "smtp", "ses", "postmark"] = "console"
    email_from: str = "HOA Portal <no-reply@example.com>"
    email_reply_to: str = ""
    # Process the outbox in-request after commit. Fine for dev and small HOAs;
    # in production prefer running `python -m app.worker` and set this false.
    email_send_inline: bool = True
    email_max_attempts: int = 5
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = _secret()
    smtp_starttls: bool = True
    ses_region: str = "us-east-1"
    ses_configuration_set: str = ""
    postmark_server_token: str = _secret()
    postmark_message_stream: str = "outbound"
    postmark_broadcast_stream: str = "broadcast"

    # --- Asking management --------------------------------------------------
    # Who management is isn't a setting: it's the people with the Management role on the
    # People page (app/services/management.py).
    # What every email to management starts its subject with, so a management company
    # that looks after several communities sees at once which one it's about
    # ("Hunter's Run: ..."). Empty means the community's name (HOA_NAME).
    management_subject_prefix: str = ""
    # How many messages one person can send to management in any 24 hours.
    escalations_per_day: int = Field(default=5, ge=1)

    # --- Weekly review --------------------------------------------------------
    # Once a week the portal reviews the duty calendar and recent documents (meeting
    # minutes above all) and emails the board and management their next best actions,
    # only when something is worth acting on. It runs on this day, from this hour
    # (local time) on.
    weekly_review_day: Literal[
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
    ] = "monday"
    duty_reminder_hour: int = Field(default=7, ge=0, le=23)
    weekly_review_enabled: bool = True
    # The hour the weekly email goes from, when it differs from DUTY_REMINDER_HOUR.
    weekly_review_hour: int | None = Field(default=None, ge=0, le=23)
    # Calendar duties this many days ahead are considered.
    weekly_review_lookahead_days: int = Field(default=21, ge=7, le=90)
    # Documents added or changed this many days back are read; meeting minutes from
    # further back, since their action items run longer.
    weekly_review_document_days: int = Field(default=14, ge=1, le=90)
    weekly_review_minutes_days: int = Field(default=45, ge=1, le=180)
    # Cap on the document text sent per audience (board, management), in characters.
    weekly_review_max_chars: int = Field(default=60_000, ge=5_000, le=400_000)
    weekly_review_max_tokens: int = Field(default=4000, ge=500, le=32_000)
    # The board's weekly email also lists, as inferred todos, what homeowners raised in the
    # board's email that still needs the board.
    weekly_review_homeowner_items: bool = True
    # Inferred todos: what the weekly email finds still needs doing in minutes, documents
    # and email, and the minutes reader's action items. Off, it lists calendar duties only.
    inferred_todos_enabled: bool = True

    # --- The board's own calendar and the note before each meeting ---------------
    # The private calendar address (an iCalendar feed) of the calendar the board's
    # meetings are on: Google Calendar's "Secret address in iCal format", Outlook's ICS
    # link and the like. A board member saves it on the Board meetings page; it's sealed
    # with the community's other secrets. Once a week the portal reads it, adds meetings
    # it doesn't have yet (as board-only meetings), moves the ones that moved and drops
    # the ones called off (app/services/board_meetings.py).
    board_calendar_url: str = _secret()
    board_calendar_sync_days: int = Field(default=7, ge=1, le=31)
    board_calendar_days_ahead: int = Field(default=120, ge=14, le=400)
    # A meeting from the calendar is the same as one already on the portal's calendar
    # when it's on the same day and starts within this many minutes of it, or overlaps it.
    board_calendar_match_minutes: int = Field(default=90, ge=0, le=720)
    # Before each board meeting, the board's email is read for what homeowners asked or
    # raised since the last note, and every board member gets the same summary
    # (app/services/meeting_briefs.py). The portal checks hourly, so it goes between
    # MEETING_BRIEF_MINUTES_BEFORE and an hour more before the meeting. Off unless turned
    # on: the weekly email carries what homeowners raised (WEEKLY_REVIEW_HOMEOWNER_ITEMS),
    # so this is for an association whose meetings fall long after its review day.
    meeting_brief_enabled: bool = False
    meeting_brief_minutes_before: int = Field(default=60, ge=15, le=24 * 60)
    meeting_brief_lookback_days: int = Field(default=35, ge=1, le=120)
    meeting_brief_max_chars: int = Field(default=60_000, ge=5_000, le=400_000)
    # Management's monthly financial reports (app/services/finances), read when an
    # automation waits for one or reads one, and the calculations it can read on them.
    # A payment at or over this many dollars is listed with the approval found for it.
    finance_review_threshold: int = Field(default=2500, ge=0, le=1_000_000)
    # A budget line this many percent and FINANCE_REVIEW_OVER_FLOOR dollars ahead of its
    # pace for the year is raised.
    finance_review_over_percent: int = Field(default=10, ge=1, le=100)
    finance_review_over_floor: int = Field(default=1000, ge=0, le=1_000_000)
    # How urgent a budget line over, ahead of or behind its budget is: the budget is a
    # projection made a year before, so by default it's for information (now, ask or info).
    finance_review_budget_level: Literal["now", "ask", "info"] = "info"
    # For an automation that reads arrears by unit: a unit owing at least this many
    # dollars more than 30 days (two or more missed payments) is raised, unless the board
    # has already said what it knows about it. Owing 0 to 30 days alone never is.
    finance_review_unit_floor: int = Field(default=100, ge=0, le=100_000)
    # How far back the inbox is looked at for reports, and the biggest message read.
    finance_review_lookback_days: int = Field(default=14, ge=1, le=60)
    finance_review_max_mb: int = Field(default=25, ge=1, le=50)
    # The month the association's fiscal year starts (1 is January).
    fiscal_year_start_month: int = Field(default=1, ge=1, le=12)
    # The weekly duties email lists the meetings and events this many days ahead.
    weekly_review_meeting_days: int = Field(default=14, ge=1, le=60)
    # Owners can tell the board how management handled their requests, on the Feedback
    # on management page. In a week with a board meeting, the board's weekly email
    # carries a summary of what was left since the last one (app/services/
    # management_feedback.py). Management never sees it.
    management_feedback_enabled: bool = True
    # How many notes one person may leave in seven days.
    management_feedback_per_week: int = Field(default=3, ge=1, le=20)
    # Automations the board writes in plain words (app/services/automations.py): watch
    # mail from senders it names, and forward what fits to management with a note.
    automations_enabled: bool = True
    # A new automation's first this-many forwards wait for a board member's approval,
    # then it sends on its own.
    automations_first_approvals: int = Field(default=2, ge=0, le=20)
    # The most forwards one automation sends in a day; the rest wait for the next day.
    automations_per_day: int = Field(default=3, ge=1, le=50)

    # --- Sorting documents into the taxonomy -----------------------------------
    # Each worker pass sorts up to DOC_SORTING_PER_PASS waiting documents (new, changed,
    # or sorted with an older taxonomy), DOC_SORTING_BATCH to a request to the assistant,
    # each with the first DOC_SORTING_EXCERPT_CHARS of its text. See app/services/doc_tagging.py.
    doc_sorting_enabled: bool = True
    doc_sorting_per_pass: int = Field(default=60, ge=1, le=1000)
    doc_sorting_batch: int = Field(default=15, ge=1, le=50)
    doc_sorting_excerpt_chars: int = Field(default=1500, ge=0, le=20_000)
    # Action items read from meeting minutes and suggested as one-time duties.
    action_items_enabled: bool = True
    action_items_days: int = Field(default=120, ge=1, le=3650)  # only minutes this recent
    action_items_per_pass: int = Field(default=3, ge=1, le=50)
    action_items_max_chars: int = Field(default=20_000, ge=1000, le=200_000)
    # Hunter's head start on a duty (app/services/helpers): the model a recipe uses when
    # its own isn't set here, the most it may write, and the document text it reads.
    # Each head start is one request, started by a board member; its cost counts toward
    # CHAT_MONTHLY_BUDGET_USD like Hunter's answers.
    helper_model: str = "claude-sonnet-5-5"
    # The stronger model that drafts a reading guide (app/services/reading_guides.py):
    # once per document, and the board checks what it drafts.
    guide_model: str = "claude-opus-5-5"
    # Work that reads and judges (an automation's run, a report's write-up, a head start,
    # a reading guide's draft) thinks before it answers, at this effort. Hunter's quick
    # answers keep ANTHROPIC_EFFORT and ANTHROPIC_THINKING, for lookups.
    helper_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    helper_thinking: bool = True
    # The model a scheduled automation's run reads and writes with, in the background.
    # Hunter's ANTHROPIC_MODEL (a cheap one, for lookups) answers a preview on the page.
    automation_model: str = "claude-sonnet-5-5"
    helper_max_tokens: int = Field(default=16_000, ge=1000, le=64_000)
    helper_max_chars: int = Field(default=80_000, ge=5_000, le=400_000)
    # Open suggestions are checked again against everything the board can read (email
    # included) every SUGGESTION_RECHECK_DAYS, and withdrawn or updated when a later
    # document shows they're done or changed (0 turns it off). A few per worker pass.
    suggestion_recheck_days: int = Field(default=7, ge=0, le=365)
    suggestion_checks_per_pass: int = Field(default=8, ge=1, le=50)

    # --- Inbox to cc ------------------------------------------------------------
    # A dedicated Gmail address board and management members cc on email chains. The
    # portal reads it over IMAP with an app password (read-only: it never sends from it,
    # flags, moves or deletes anything there) and feeds what it reads to the weekly
    # review, and indexes for Hunter as board-only documents (app/services/email_index.py).
    # Leave INBOX_ADDRESS empty to turn this off. It can be the same Gmail account
    # the portal sends from: with INBOX_ADDRESS equal to SMTP_USERNAME, INBOX_APP_PASSWORD
    # may be left empty and SMTP_PASSWORD is used.
    inbox_address: str = ""
    inbox_app_password: str = _secret()
    inbox_imap_host: str = "imap.gmail.com"
    inbox_imap_port: int = 993
    # The server whose Authentication-Results header is trusted: the inbox's own mail
    # server, which writes the topmost one. Any other is the sender's and is ignored.
    inbox_authserv_id: str = "mx.google.com"
    # Mail services whose ARC seals the inbox trusts, so mail forwarded on (a board
    # member's Gmail auto-forward) can still be verified (inbound_email.arc_vouched).
    inbox_arc_sealers: str = "google.com,microsoft.com"
    # Read the inbox this often, and always just before the weekly review. 0 = only then.
    # Hourly, so Hunter knows about board email within the hour of the scheduled pass.
    inbox_fetch_hours: int = Field(default=1, ge=0, le=168)
    # Messages that arrived this many days back are looked at on each read.
    inbox_lookback_days: int = Field(default=10, ge=1, le=60)
    # Kept emails are deleted from the portal this many days after they were read in,
    # except those of a thread indexed for Hunter: those stay until the thread is removed.
    inbox_retention_days: int = Field(default=90, ge=1, le=365)
    inbox_max_message_mb: int = Field(default=10, ge=1, le=50)
    inbox_max_body_chars: int = Field(default=20_000, ge=1_000, le=200_000)
    # Attachments read for Hunter: at most this many per email, this much text each.
    inbox_max_attachments: int = Field(default=10, ge=0, le=50)
    inbox_max_attachment_chars: int = Field(default=2_000_000, ge=10_000, le=5_000_000)
    # Stop reading after this long; what's left is read on the next pass (Lambda allows 15
    # minutes for the whole pass).
    inbox_read_seconds: int = Field(default=300, ge=30, le=600)

    # --- Each association's own board address -------------------------------------
    # An address for every association under this name (birch-grove@board.example.org,
    # from its slug), for board members to copy on email chains instead of a Gmail
    # account of its own (DEPLOY.md, step 19). SES receives the mail, keeps each message
    # in BOARD_EMAIL_BUCKET and hands the tasks function a note of who it went to; the
    # portal files it with each association it was addressed to, under the same checks
    # as the inbox above, and deletes the message. Empty turns it off.
    board_email_domain: str = ""
    board_email_bucket: str = ""
    board_email_prefix: str = "mail/"
    # The server whose Authentication-Results header is trusted for this mail: SES.
    board_email_authserv_id: str = "amazonses.com"

    # --- Reservations -------------------------------------------------------
    # Local time zone for opening hours and calendars (an IANA name).
    hoa_timezone: str = "America/New_York"
    # Only seeds the first community's amenities when migration 0012 moves them into the
    # database; after that they're edited at /admin/amenities. See app/amenities.py.
    amenities: str = json.dumps(DEFAULT_AMENITIES)

    seed_demo_password: str = Field(default="", repr=False)

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def dropbox_folder_map(self) -> list[tuple[str, list[str]]]:
        """(lower-cased folder path, roles), deepest folders first."""
        return parse_folder_roles(self.dropbox_folder_roles)

    @property
    def management_prefix(self) -> str:
        """What emails to management start their subject with: the setting, or the name."""
        return self.management_subject_prefix.strip() or self.hoa_name.strip()

    @property
    def platform_name(self) -> str:
        from email.utils import parseaddr

        return parseaddr(self.platform_email_from)[0].strip() or "HOA Portal"

    @property
    def platform_mail(self) -> dict[str, str]:
        """The platform's sending address, provider and login, as mail settings."""
        return {
            "email_provider": self.platform_provider,
            "email_from": self.platform_email_from,
            "email_reply_to": "",
            "smtp_username": self.platform_smtp_username,
            "smtp_password": self.platform_smtp_password,
        }

    @property
    def platform_provider(self) -> str:
        return self.platform_email_provider or self.email_provider

    @property
    def signup_open(self) -> bool:
        if not (self.web_domain.strip() and self.platform_email_from.strip()):
            return False
        if self.signups_per_day == 0:
            return False
        if self.platform_provider == "smtp":
            return bool(self.platform_smtp_username and self.platform_smtp_password)
        return True

    @property
    def inbox_enabled(self) -> bool:
        return bool(self.inbox_address.strip())

    @property
    def board_email_enabled(self) -> bool:
        return bool(self.board_email_domain.strip() and self.board_email_bucket.strip())

    @property
    def email_kept(self) -> bool:
        """Whether any board email reaches the portal: the inbox, the board address or both."""
        return self.inbox_enabled or self.board_email_enabled

    @property
    def inbox_password(self) -> str:
        if self.inbox_app_password:
            return self.inbox_app_password
        same = self.inbox_address.strip().lower() == self.smtp_username.strip().lower()
        return self.smtp_password if same else ""

    @property
    def model_info(self) -> ModelInfo | None:
        return MODELS.get(self.anthropic_model)

    @field_validator("topbar_icon", mode="before")
    @classmethod
    def _known_icon(cls, v: Any) -> Any:
        name = str(v or "").strip().lower() or brand_icons.DEFAULT
        if name not in brand_icons.CHOICES:
            raise ValueError(f"TOPBAR_ICON {v!r} isn't one of: {', '.join(brand_icons.CHOICES)}")
        return name

    @field_validator("chat_price_input_per_mtok", "chat_price_output_per_mtok", mode="before")
    @classmethod
    def _blank_price(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v

    def _check_model(self) -> list[str]:
        """Fill in the model's prices, and catch settings the API would reject."""
        info = self.model_info
        chosen = set(self.model_fields_set)  # before anything below fills in a value
        priced = None not in (self.chat_price_input_per_mtok, self.chat_price_output_per_mtok)
        fallback = max(MODELS.values(), key=lambda m: m.output_per_mtok)  # err on the high side
        if self.chat_price_input_per_mtok is None:
            self.chat_price_input_per_mtok = (info or fallback).input_per_mtok
        if self.chat_price_output_per_mtok is None:
            self.chat_price_output_per_mtok = (info or fallback).output_per_mtok
        if self.llm_provider != "anthropic":
            return []
        problems = []
        if info is None:
            if self.is_production and not priced:
                problems.append(
                    f"ANTHROPIC_MODEL {self.anthropic_model!r} isn't one the portal knows the "
                    "prices of; set CHAT_PRICE_INPUT_PER_MTOK and CHAT_PRICE_OUTPUT_PER_MTOK"
                )
            return problems
        if info.thinking_off is None:
            # Thinking stays on. Keep it short unless thinking or an effort was asked for,
            # and leave room for it and the answer. Spend is still counted from usage.
            if not self.anthropic_thinking and "anthropic_effort" not in chosen:
                self.anthropic_effort = "low"
            self.anthropic_max_tokens = max(self.anthropic_max_tokens, ALWAYS_THINKING_MIN_TOKENS)
        if (
            not self.anthropic_thinking
            and info.thinking_off
            and self.anthropic_effort in ("xhigh", "max")
        ):
            problems.append(
                f"{self.anthropic_model} can't turn thinking off at effort "
                f"{self.anthropic_effort}; use ANTHROPIC_EFFORT=high or lower, or "
                "ANTHROPIC_THINKING=true"
            )
        if self.anthropic_fallbacks and not info.fallbacks:
            problems.append(f"{self.anthropic_model} has no server-side fallback")
        return problems

    @model_validator(mode="after")
    def _check_production(self) -> Settings:
        parse_folder_roles(self.dropbox_folder_roles)  # fail fast on a bad mapping
        if self.dropbox_namespace_id and not self.dropbox_namespace_id.strip().isdigit():
            raise ValueError("DROPBOX_NAMESPACE_ID must be a number, e.g. 1234567890")
        _amenity_groups(self.amenities)
        try:
            ZoneInfo(self.hoa_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"HOA_TIMEZONE {self.hoa_timezone!r} isn't a known time zone") from exc
        model_problems = self._check_model()
        if self.app_env != "production":
            if model_problems:
                raise ValueError("Bad model settings: " + "; ".join(model_problems))
            return self
        problems = model_problems
        uploads = self.document_source == "upload"
        if self.secret_key == DEV_SECRET or len(self.secret_key) < 32:
            problems.append("SECRET_KEY must be set to a random value of 32+ characters")
        if not self.session_cookie_secure:
            problems.append("SESSION_COOKIE_SECURE must be true")
        if self.database_url.startswith("sqlite"):
            problems.append("DATABASE_URL must point at Postgres")
        if uploads and self.storage_backend == "s3" and not (self.s3_bucket and self.s3_kms_key_id):
            problems.append("S3_BUCKET and S3_KMS_KEY_ID are required for the s3 backend")
        if uploads and self.storage_backend == "local" and not self.storage_encryption_key:
            problems.append("STORAGE_ENCRYPTION_KEY is required for the local storage backend")
        if self.document_source == "dropbox" and not (
            self.dropbox_app_key and self.dropbox_app_secret and self.dropbox_refresh_token
        ):
            problems.append(
                "DROPBOX_APP_KEY, DROPBOX_APP_SECRET and DROPBOX_REFRESH_TOKEN are required "
                "when DOCUMENT_SOURCE=dropbox"
            )
        if self.llm_provider == "anthropic" and not self.anthropic_api_key:
            problems.append("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        if self.email_provider == "console":
            problems.append("EMAIL_PROVIDER must be a real provider (smtp, ses or postmark)")
        if self.email_provider == "smtp" and not self.smtp_host:
            problems.append("SMTP_HOST is required when EMAIL_PROVIDER=smtp")
        if self.email_provider == "smtp" and self.smtp_host.lower().endswith(
            ("gmail.com", "googlemail.com")
        ):
            if not (self.smtp_username and self.smtp_password):
                problems.append(
                    "SMTP_USERNAME and SMTP_PASSWORD (a Gmail app password) are required "
                    "to send through Gmail"
                )
        if self.retrieval == "vector" and self.embedding_provider == "hashing":
            problems.append(
                "EMBEDDING_PROVIDER=hashing is for development; set RETRIEVAL=keyword or "
                "hybrid, or EMBEDDING_PROVIDER=voyage"
            )
        if self.inbox_enabled and not self.inbox_password:
            problems.append(
                "INBOX_APP_PASSWORD is required when INBOX_ADDRESS is set (or make "
                "INBOX_ADDRESS the SMTP_USERNAME account, whose password is then used)"
            )
        if (
            self.retrieval == "vector"
            and self.embedding_provider == "voyage"
            and not self.voyage_api_key
        ):
            problems.append("VOYAGE_API_KEY is required for RETRIEVAL=vector with Voyage")
        if problems:
            raise ValueError("Unsafe production configuration: " + "; ".join(problems))
        return self


def parse_folder_roles(raw: str, what: str = "DROPBOX_FOLDER_ROLES") -> list[tuple[str, list[str]]]:
    """{"folder": ["group", ...]} as (folder path, groups), deepest folders first."""
    shareable = {"board", "management", "homeowner"}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{what} must be a JSON object") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{what} must be a non-empty JSON object")
    out = []
    for folder, roles in data.items():
        path = "/".join(p for p in str(folder).strip().lower().split("/") if p)
        if not path or not isinstance(roles, list) or not roles:
            raise ValueError(f"{what}: bad entry for {folder!r}")
        bad = set(roles) - shareable
        if bad:
            raise ValueError(f"{what}: unknown group(s) {sorted(bad)} for {folder!r}")
        out.append((path, sorted(set(roles))))
    return sorted(out, key=lambda item: item[0].count("/"), reverse=True)


@lru_cache(maxsize=8)
def _amenity_groups(raw: str) -> list[AmenityGroup]:
    return parse_amenities(raw)


# What each community (HOA) may set for itself, in communities.settings. Everything else
# belongs to the whole deployment and comes only from the environment and the secret.
COMMUNITY_FIELDS = frozenset(
    {
        "hoa_name",
        "topbar_icon",
        "base_url",
        "hoa_timezone",
        "management_subject_prefix",
        "escalations_per_day",
        "chat_daily_limit_per_user",
        "chat_monthly_budget_usd",
        "email_from",
        "email_reply_to",
        "smtp_username",
        "inbox_address",
        "duty_reminder_hour",
        "weekly_review_enabled",
        "weekly_review_day",
        "weekly_review_lookahead_days",
        "weekly_review_document_days",
        "weekly_review_minutes_days",
        "weekly_review_meeting_days",
        "weekly_review_homeowner_items",
        "weekly_review_hour",
        "inferred_todos_enabled",
        "management_feedback_enabled",
        "management_feedback_per_week",
        "automations_enabled",
        "automations_first_approvals",
        "automations_per_day",
        "board_calendar_sync_days",
        "board_calendar_days_ahead",
        "board_calendar_match_minutes",
        "meeting_brief_enabled",
        "meeting_brief_minutes_before",
        "meeting_brief_lookback_days",
        "finance_review_threshold",
        "finance_review_over_percent",
        "finance_review_over_floor",
        "finance_review_budget_level",
        "finance_review_unit_floor",
        "fiscal_year_start_month",
    }
)


# A community's own passwords. Set with `set-community-secret`; sealed in communities.secrets.
COMMUNITY_SECRETS = frozenset({"smtp_password", "inbox_app_password", "board_calendar_url"})

# What a community other than the first never borrows from the deployment: who it is, where
# it lives, who hears from it, and its mail and inbox credentials. Unset, these are the
# defaults. (The deployment's Dropbox is the first community's only: see app.stores.)
NOT_INHERITED = frozenset(
    {
        "hoa_name",
        "topbar_icon",
        "base_url",
        "management_subject_prefix",
        "email_from",
        "email_reply_to",
        "smtp_username",
        "smtp_password",
        "inbox_address",
        "inbox_app_password",
        "board_calendar_url",
    }
)


# Settings the portal no longer reads, and what took their place. Set anyway, they're
# ignored, with a warning in the log at start-up so nobody thinks they still do something.
RETIRED = {
    "MANAGEMENT_NOTIFY_EMAILS": (
        "management is now the people with the Management role on the People page; "
        "invite the property manager there"
    ),
}


def _warn_retired() -> None:
    import logging

    for name, instead in RETIRED.items():
        if os.environ.get(name, "").strip():
            logging.getLogger(__name__).warning("%s is no longer read: %s", name, instead)


@lru_cache
def base_settings() -> Settings:
    """The deployment's settings, before any community's own."""
    _warn_retired()
    return Settings()


def with_overrides(
    base: Settings, overrides: dict[str, Any], *, inherit_all: bool = True
) -> Settings:
    """`base` with a community's own values, checked like any other settings.

    inherit_all=False is for any community but the first: NOT_INHERITED start from their
    defaults instead of the deployment's values."""
    unknown = set(overrides) - COMMUNITY_FIELDS - COMMUNITY_SECRETS
    if unknown:
        raise ValueError(f"not a community setting: {', '.join(sorted(unknown))}")
    if not overrides and inherit_all:
        return base
    values = base.model_dump()
    if not inherit_all:
        values.update({k: Settings.model_fields[k].get_default() for k in NOT_INHERITED})
        # With no mail of its own, a community sends from the platform's address.
        if base.platform_email_from and not overrides.get("smtp_username"):
            if not overrides.get("email_from"):
                values.update(base.platform_mail)
    return Settings.model_validate({**values, **overrides})


def get_settings() -> Settings:
    """The settings for the work at hand: the current community's, else the deployment's."""
    from app.tenancy import current_community_id

    cid = current_community_id()
    if cid is None:
        return base_settings()
    from app.communities import settings_for

    return settings_for(cid)
