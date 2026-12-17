"""What the AWS Lambda deployment relies on: usage limits, keyword search, the
Lambda entry point, background hand-off and large downloads."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.pool import NullPool

from app import background
from app.config import get_settings
from app.db import make_engine
from app.dropbox import DropboxClient
from app.models import ChatUsage, Conversation, Document, User
from app.permissions import Role
from app.rag.llm import Answer, Citation
from app.rag.retrieval import retrieve
from app.services import chat as chat_service
from app.services import chat_limits
from app.services import documents as doc_service

POOL = "Pool rules. The pool is open from 10 AM to 8 PM daily. Guests must be accompanied."
FENCE = "Architectural rules. Fences need board approval and may be at most four feet high."
SECRET = "Executive session. The board discussed fencing bids and the reserve fund."


class FakeLLM:
    def answer(self, *, question, history, sources, tools=None, notes=""):
        return Answer(
            "Here.[[src:0]]",
            [Citation(0, sources[0].text[:20])],
            model="claude-haiku-5-5",
            input_tokens=2_000_000,  # big numbers so a few calls cross a small budget
            output_tokens=200_000,
        )


@pytest.fixture
def llm(monkeypatch):
    monkeypatch.setattr(chat_service, "get_llm", lambda: FakeLLM())


@pytest.fixture
def docs(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    for title, text, roles in [
        ("Pool rules", POOL, ["board", "management", "homeowner"]),
        ("Architectural rules", FENCE, ["board", "management", "homeowner"]),
        ("Executive minutes", SECRET, ["board"]),
    ]:
        doc_service.create_document(
            db,
            uploader=admin,
            title=title,
            description="",
            filename=f"{title}.txt",
            data=text.encode(),
            declared_type="text/plain",
            roles=roles,
        )
    db.commit()


@pytest.fixture
def keyword(monkeypatch):
    monkeypatch.setattr(get_settings(), "retrieval", "keyword")


def _owner(db):
    return db.scalar(select(User).where(User.role == Role.HOMEOWNER.value))


# --- keyword search -----------------------------------------------------------
def test_keyword_search_finds_stems_and_respects_permissions(db, make_user, docs, keyword):
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    found = retrieve(db, owner, "Can I put up a fence?")
    assert [s.title for s in found] == ["Architectural rules"]  # "fence" matches "Fences"
    assert all("Executive" not in s.title for s in retrieve(db, owner, "fencing bids board"))
    board = make_user(Role.BOARD, "board@example.com")
    assert "Executive minutes" in [s.title for s in retrieve(db, board, "fencing bids")]
    assert retrieve(db, owner, "the and of") == []  # only stop words


# --- usage limits -------------------------------------------------------------
def test_daily_limit_per_person(db, make_user, docs, llm, keyword, monkeypatch):
    monkeypatch.setattr(get_settings(), "chat_daily_limit_per_user", 2)
    monkeypatch.setattr(get_settings(), "chat_monthly_budget_usd", 0)
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    conv = Conversation(user_id=owner.id)
    db.add(conv)
    db.flush()
    chat_service.ask(db, owner, conv, "pool hours?")
    chat_service.ask(db, owner, conv, "nothing matches this")  # no sources still counts
    assert chat_limits.status(db, owner).remaining_today == 0
    with pytest.raises(chat_service.LimitReached, match="daily limit"):
        chat_service.ask(db, owner, conv, "fence height?")
    # Deleting the conversation doesn't reset the count.
    db.delete(conv)
    db.commit()
    assert chat_limits.status(db, owner).remaining_today == 0
    # Yesterday's questions don't count today.
    for row in db.scalars(select(ChatUsage)):
        row.created_at = datetime.now(UTC) - timedelta(days=1, hours=1)
    db.commit()
    assert chat_limits.status(db, owner).remaining_today == 2


def test_monthly_budget_pauses_the_assistant(db, make_user, docs, llm, keyword, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "chat_daily_limit_per_user", 0)
    monkeypatch.setattr(s, "chat_monthly_budget_usd", 0.50)
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    conv = Conversation(user_id=owner.id)
    db.add(conv)
    db.flush()
    # Each fake answer: 2M input x $0.10 + 0.2M output x $0.50 per million = $0.30.
    chat_service.ask(db, owner, conv, "pool hours?")
    assert db.scalar(select(ChatUsage.cost_micros)) == 300_000
    chat_service.ask(db, owner, conv, "pool guests?")
    st = chat_limits.status(db, owner)
    assert st.over_budget and round(st.month_spend_usd, 2) == 0.60
    with pytest.raises(chat_service.LimitReached, match="paused until"):
        chat_service.ask(db, owner, conv, "fence?")


def test_chat_page_shows_the_pause(client_for, db, docs, llm, keyword, monkeypatch):
    monkeypatch.setattr(get_settings(), "chat_monthly_budget_usd", 0.01)
    c = client_for(Role.HOMEOWNER)
    db.add(ChatUsage(user_id=None, cost_micros=20_000))
    db.commit()
    page = c.get("/chat").text
    assert "paused until" in page and 'name="question"' not in page
    r = c.post_form("/chat", {"question": "pool?"})
    assert r.status_code == 303
    assert db.scalar(select(Conversation).where(Conversation.user_id == c.user.id)) is None


def test_limit_reached_while_starting_a_chat_is_a_message(client_for, db, monkeypatch):
    def ask(*_a, **_k):  # another tab used the last question after the route's check
        raise chat_service.LimitReached("You've asked 20 questions today")

    monkeypatch.setattr(chat_service, "ask", ask)
    c = client_for(Role.HOMEOWNER)
    r = c.post_form("/chat", {"question": "pool?"})
    assert r.status_code == 303 and r.headers["location"] == "/chat"
    assert db.scalar(select(Conversation)) is None


def test_admins_see_the_month_spend(client_for, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "chat_monthly_budget_usd", 5)
    db.add(ChatUsage(user_id=None, cost_micros=1_230_000))
    db.commit()
    assert "$1.23 of $5.00" in client_for(Role.ADMIN).get("/chat").text
    assert "$1.23" not in client_for(Role.HOMEOWNER).get("/chat").text


# --- Lambda entry point and background hand-off -------------------------------
def test_lambda_tasks_dispatch(monkeypatch):
    from app import lambda_handler

    calls = []
    monkeypatch.setattr(lambda_handler, "_worker", lambda: calls.append("worker") or "ok")
    monkeypatch.setattr(lambda_handler, "_dropbox_sync", lambda a=None: calls.append(a) or "ok")
    assert lambda_handler.handler({"task": "worker"}, None) == {"task": "worker", "result": "ok"}
    lambda_handler.handler({"task": "dropbox-sync", "actor_id": "7"}, None)
    assert calls == ["worker", 7]
    with pytest.raises(ValueError):
        lambda_handler.handler({"task": "rm -rf"}, None)


def test_lambda_serves_http_through_mangum(monkeypatch):
    from app import lambda_handler

    monkeypatch.setattr(lambda_handler, "_http_handler", None)
    event = {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": "/login",
        "rawQueryString": "",
        "headers": {"host": "example.execute-api.us-east-1.amazonaws.com"},
        "requestContext": {
            "http": {"method": "GET", "path": "/login", "sourceIp": "203.0.113.9"},
            "domainName": "example.execute-api.us-east-1.amazonaws.com",
            "stage": "$default",
        },
        "isBase64Encoded": False,
    }
    res = lambda_handler.handler(event, None)
    assert res["statusCode"] == 200 and "Sign in" in res["body"]


def test_background_work_goes_to_the_tasks_function(monkeypatch):
    sent = []

    class FakeLambda:
        def invoke(self, **kw):
            sent.append(kw)

    monkeypatch.setattr(get_settings(), "tasks_function_name", "hoa-portal-tasks")
    monkeypatch.setattr(background, "_lambda_client", lambda: FakeLambda())

    class BG:
        def add_task(self, fn, *a, **kw):
            fn(*a, **kw)

    background.run_later(BG(), "dropbox-sync", lambda **_: pytest.fail("ran locally"), actor_id=3)
    assert sent[0]["FunctionName"] == "hoa-portal-tasks"
    assert sent[0]["InvocationType"] == "Event"
    assert json.loads(sent[0]["Payload"]) == {
        "task": "dropbox-sync",
        "community_id": 1,
        "actor_id": 3,
    }


def test_null_pool_for_lambda():
    assert isinstance(make_engine("postgresql+psycopg://u:p@h/db", null_pool=True).pool, NullPool)


# --- large downloads ----------------------------------------------------------
def test_dropbox_temporary_link():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 14400})
        assert request.url.path.endswith("/files/get_temporary_link")
        assert json.loads(request.content) == {"path": "id:abc"}
        meta = {"id": "id:abc", "name": "a.pdf", "path_lower": "/hoa portal/board/a.pdf"}
        return httpx.Response(
            200, json={"metadata": meta, "link": "https://dl.dropboxusercontent.com/x"}
        )

    client = DropboxClient(
        app_key="k", app_secret="s", refresh_token="r", transport=httpx.MockTransport(handler)
    )
    assert client.temporary_link("id:abc") == "https://dl.dropboxusercontent.com/x"
    link, now = client.temporary_link_with_meta("id:abc")
    assert now.path_lower == "/hoa portal/board/a.pdf"  # where the file is now


def test_big_dropbox_files_redirect(client_for, db, docs, monkeypatch):
    import app.dropbox as dbx

    monkeypatch.setattr(get_settings(), "download_redirect_over_mb", 4)

    def meta(file_id):
        path = "/hoa portal/everyone/x.pdf"
        return dbx.DropboxFile(file_id, "x.pdf", path, path, "", 10)

    class FakeDropbox:
        def temporary_link_with_meta(self, file_id):
            return f"https://dl.dropboxusercontent.com/{file_id}", meta(file_id)

        def download_with_meta(self, file_id):
            return b"small file", meta(file_id)

    monkeypatch.setattr(get_settings(), "document_source", "dropbox")
    monkeypatch.setattr(get_settings(), "dropbox_root", "/HOA Portal")
    monkeypatch.setattr(dbx, "get_dropbox", lambda for_request=False: FakeDropbox())
    big, small = db.scalars(select(Document).order_by(Document.id)).all()[:2]
    for doc, size in ((big, 9 * 1024 * 1024), (small, 1000)):
        doc.source, doc.source_id, doc.size_bytes = "dropbox", f"id:{doc.id}", size
    db.commit()
    c = client_for(Role.HOMEOWNER)
    r = c.get(f"/documents/{big.id}/download", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"https://dl.dropboxusercontent.com/id:{big.id}"
    r = c.get(f"/documents/{small.id}/download", follow_redirects=False)
    assert r.status_code == 200 and r.content == b"small file"


def test_lambda_environment_passes_production_checks(monkeypatch):
    """The settings Terraform gives the Lambda, plus the secret, make a valid production config."""
    import re
    from pathlib import Path

    from app.config import Settings

    tf = (Path(__file__).parents[1] / "infra/app/main.tf").read_text()
    block = tf.split("  env_all = {", 1)[1].split("\n  }", 1)[0]
    env = dict(re.findall(r'^\s*([A-Z_]+)\s*=\s*"?([^"\n]*)"?\s*$', block, re.M))
    env = {
        k: ("placeholder" if "var." in v or "local." in v or "data." in v else v)
        for k, v in env.items()
    }
    assert 'email_provider = var.email_provider != "" ? var.email_provider : "smtp"' in tf
    env.pop("SES_REGION", None)  # only with SES
    env["SIGNUPS_PER_DAY"] = "10"  # a number when set; unset it is left out
    env["TRIAL_DAYS"] = "30"  # likewise
    env["STORAGE_BACKEND"] = "s3"  # with step 15's bucket; unset it is left out
    env["DROPBOX_CONNECT"] = "true"  # step 16; unset it is left out
    env["SIGNUP_BY_REQUEST"] = "false"  # step 14; unset it is left out (requests)
    env["PLATFORM_EMAIL_PROVIDER"] = ""  # unset: the same as EMAIL_PROVIDER (step 14)
    env.update(
        EMAIL_PROVIDER="smtp",  # the default: the HOA's Gmail account
        SMTP_HOST="smtp.gmail.com",
        SMTP_PORT="587",
        SMTP_STARTTLS="true",
        HOA_TIMEZONE="America/New_York",
        CHAT_DAILY_LIMIT_PER_USER="20",
        CHAT_MONTHLY_BUDGET_USD="5",
        ANTHROPIC_MODEL="claude-haiku-5-5",
        CHAT_PRICE_INPUT_PER_MTOK="",  # empty: the known model's prices
        CHAT_PRICE_OUTPUT_PER_MTOK="",
        AWS_SECRETS_MANAGER_SECRET_ID="",
        # what DEPLOY.md puts in the secret
        SECRET_KEY="x" * 48,
        DATABASE_URL="postgresql+psycopg://u:p@db.example/neondb?sslmode=require",
        DROPBOX_APP_KEY="k",
        DROPBOX_APP_SECRET="s",
        DROPBOX_REFRESH_TOKEN="t",
        ANTHROPIC_API_KEY="sk-placeholder",
        SMTP_USERNAME="yourhoa@gmail.com",
        SMTP_PASSWORD="app-password",
        INBOX_ADDRESS="yourhoa@gmail.com",  # the same account reads the inbox people cc
    )
    assert env["RETRIEVAL"] == "hybrid" and env["APP_ENV"] == "production"
    assert env["EMBEDDING_PROVIDER"] == "voyage"  # no VOYAGE_API_KEY yet: keyword search
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings()
    assert s.is_production and s.retrieval == "hybrid" and s.database_null_pool
    assert (s.chat_price_input_per_mtok, s.chat_price_output_per_mtok) == (0.10, 0.50)
    assert (s.email_provider, s.smtp_port, s.smtp_starttls) == ("smtp", 587, True)

    # Without the Gmail login in the secret, production start-up says what's missing.
    monkeypatch.delenv("SMTP_PASSWORD")
    with pytest.raises(ValueError, match="SMTP_USERNAME and SMTP_PASSWORD"):
        Settings()


def test_lambda_gets_no_empty_settings():
    import re
    from pathlib import Path

    tf = (Path(__file__).parents[1] / "infra/app/main.tf").read_text()
    only_set = r'^\s*env\s*=\s*\{ for k, v in local\.env_all : k => v if v != "" \}$'
    assert re.search(only_set, tf, re.M)
    assert tf.count("variables = local.env\n") == 2  # both functions get the filtered map


# --- email on AWS --------------------------------------------------------------
def test_ses_access_denied_is_permanent():
    from botocore.exceptions import ClientError

    from app.email.providers import EmailSendError, OutgoingEmail, SESProvider

    class Client:
        def send_email(self, **_):
            error = {"Error": {"Code": "AccessDeniedException", "Message": "identity/x"}}
            raise ClientError(error, "SendEmail")

    provider = SESProvider.__new__(SESProvider)
    provider.s, provider.client = get_settings(), Client()
    with pytest.raises(EmailSendError) as exc:
        provider.send(OutgoingEmail(to="a@example.com", subject="s", text="t"))
    assert exc.value.permanent  # shown in last_error now, not retried for hours


def test_ses_sends_to_several_with_a_copy_and_reply_to(monkeypatch):
    from email import message_from_bytes

    from app.email.providers import OutgoingEmail, SESProvider

    sent = {}

    class Client:
        def send_email(self, **kw):
            sent.update(kw)
            return {"MessageId": "m-1"}

    monkeypatch.setattr(get_settings(), "email_reply_to", "board@example.com")
    provider = SESProvider.__new__(SESProvider)
    provider.s, provider.client = get_settings(), Client()
    msg = OutgoingEmail(
        to="m1@example.com, m2@example.com",
        cc="owner@example.com",
        reply_to="owner@example.com",
        subject="s",
        text="t",
    )
    assert provider.send(msg) == "m-1"
    assert sent["Destination"] == {
        "ToAddresses": ["m1@example.com", "m2@example.com"],
        "CcAddresses": ["owner@example.com"],
    }
    mime = message_from_bytes(sent["Content"]["Raw"]["Data"])
    assert mime["To"] == "m1@example.com, m2@example.com"
    assert mime["Cc"] == "owner@example.com"
    assert mime["Reply-To"] == "owner@example.com"  # this message's, not the default

    sent.clear()
    provider.send(OutgoingEmail(to="a@example.com", subject="s", text="t"))
    assert sent["Destination"] == {"ToAddresses": ["a@example.com"]}
    mime = message_from_bytes(sent["Content"]["Raw"]["Data"])
    assert mime["Cc"] is None and mime["Reply-To"] == "board@example.com"


def test_postmark_sends_the_copy_and_reply_to(monkeypatch):
    from app.email.providers import OutgoingEmail, PostmarkProvider

    posted = {}

    class Response:
        status_code = 200

        def json(self):
            return {"MessageID": "p-1"}

    class Http:
        def post(self, url, json, headers):
            posted.update(json)
            return Response()

    provider = PostmarkProvider.__new__(PostmarkProvider)
    provider.s, provider.http = get_settings(), Http()
    msg = OutgoingEmail(
        to="m1@example.com, m2@example.com",
        cc="o@example.com",
        reply_to="o@example.com",
        subject="s",
        text="t",
    )
    provider.send(msg)
    assert posted["To"] == "m1@example.com, m2@example.com"
    assert posted["Cc"] == "o@example.com" and posted["ReplyTo"] == "o@example.com"


def test_lambda_may_send_to_sandbox_recipients():
    from pathlib import Path

    tf = (Path(__file__).parents[1] / "infra/app/main.tf").read_text()
    ses = tf.split('"ses:SendRawEmail"]', 1)[1].split("\n", 2)[1]
    assert ses.strip().endswith(':identity/*"')


def test_migrations_accept_a_url_encoded_password(monkeypatch, capsys):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    url = "postgresql+psycopg://neondb_owner:p%40ss@db.example/neondb?sslmode=require"
    monkeypatch.setattr(get_settings(), "database_url", url)
    root = Path(__file__).parents[1]
    cfg = Config()  # no ini file, so the test's logging setup is left alone
    cfg.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(cfg, "head", sql=True)  # offline: prints the SQL, connects to nothing
    assert "CREATE TABLE users" in capsys.readouterr().out


def test_migrate_leaves_a_newer_database_alone(monkeypatch, tmp_path, caplog):
    """Rolling back a change that added a migration: the database is ahead of the code."""
    from alembic import command
    from sqlalchemy import create_engine, inspect, text

    from app import lambda_handler

    url = f"sqlite:///{tmp_path / 'rollback.db'}"
    monkeypatch.setattr(get_settings(), "database_url", url)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0099_from_a_reverted_change')"))
    with caplog.at_level("WARNING", logger="app.lambda"):
        result = lambda_handler._migrate()
    assert "0099_from_a_reverted_change" in result and "newer than this code" in result
    assert "newer than this code" in caplog.text
    assert inspect(engine).get_table_names() == ["alembic_version"]  # nothing touched

    # A database this code knows (here, an empty one) is migrated as before.
    calls = []
    monkeypatch.setattr(command, "upgrade", lambda cfg, rev: calls.append(rev))
    monkeypatch.setattr(get_settings(), "database_url", f"sqlite:///{tmp_path / 'new.db'}")
    assert lambda_handler._migrate() == "migrated" and calls == ["head"]
    engine.dispose()


# --- the deploy (scripts/deploy.sh, run by GitHub Actions and by AWS CodeBuild) ------
def _root():
    from pathlib import Path

    return Path(__file__).resolve().parent.parent


def _deploy_script() -> str:
    return (_root() / "scripts/deploy.sh").read_text()


def _deploy_step(title: str) -> str:
    """The part of scripts/deploy.sh from `step "<title>"` to the next step."""
    script = _deploy_script()
    start = script.index(f'step "{title}')
    end = script.find("\nstep ", start + 1)
    return script[start : end if end != -1 else None]


def _deploy_settings() -> list[str]:
    import re

    return re.search(r'^SETTINGS="([^"]+)"', _deploy_script(), re.M).group(1).split()


def _deploy_passes(name: str) -> None:
    """Both ways of deploying pass the setting to infra/app: GitHub Actions by its
    repository variable, CodeBuild from the settings parameter (same names)."""
    assert name in _deploy_settings()
    workflow = (_root() / ".github/workflows/deploy.yml").read_text()
    assert f"      {name}: ${{{{ vars.{name} }}}}\n" in workflow


def test_both_ways_of_deploying_run_the_same_checks_and_script():
    import yaml  # comes with uvicorn[standard]

    root = _root()
    workflow = yaml.safe_load((root / ".github/workflows/deploy.yml").read_text())
    runs = [s.get("run", "") for s in workflow["jobs"]["deploy"]["steps"]]
    assert runs[-1] == "./scripts/deploy.sh"
    assert workflow["jobs"]["checks"]["uses"] == "./.github/workflows/ci.yml"
    # Not both at once: each reads the same switch first (see the test below).
    for job in ("checks", "deploy"):
        assert workflow["jobs"][job]["if"] == "needs.route.outputs.deploy == 'yes'"
    ci = (root / ".github/workflows/ci.yml").read_text()
    buildspec = (root / "infra/codebuild/buildspec.yml").read_text()
    for check in ("lint", "tests", "migrations", "infra", "image"):
        assert f"./scripts/checks.sh {check}" in ci
        assert f"./scripts/checks.sh {check}" in buildspec
    build = yaml.safe_load(buildspec)["phases"]["build"]["commands"]
    assert build[-1].endswith("./scripts/deploy.sh")
    assert build[0].index("checks.sh tests") < build[0].index("checks.sh image")
    assert 'IMAGE_TAG="$CODEBUILD_RESOLVED_SOURCE_VERSION"' in build[-1]
    boot = (root / "infra/bootstrap/main.tf").read_text()
    assert 'buildspec       = "infra/codebuild/buildspec.yml"' in boot


def test_one_switch_says_which_way_each_merge_deploys():
    """DEPLOY.md, step 7, switching: GitHub Actions and a CodeBuild build that a push
    started both read scripts/deploy-route.sh first, and only the one it names deploys.
    A deploy started by hand always runs. Both roles may read the switch."""
    import yaml

    root = _root()
    workflow = yaml.safe_load((root / ".github/workflows/deploy.yml").read_text())
    route = workflow["jobs"]["route"]
    assert route["if"] == "vars.AWS_DEPLOY_ROLE_ARN != ''"
    run = route["steps"][-1]["run"]
    assert 'route="$(./scripts/deploy-route.sh)"' in run
    assert '[ "$EVENT" = workflow_dispatch ] || [ "$route" = github ]' in run
    buildspec = yaml.safe_load((root / "infra/codebuild/buildspec.yml").read_text())
    first, *rest = buildspec["phases"]["install"]["commands"]
    assert 'if [ -n "${CODEBUILD_WEBHOOK_TRIGGER:-}" ]' in first
    assert 'route="$(./scripts/deploy-route.sh)"' in first
    assert '[ "$route" != codebuild ]' in first and "export SKIP=1" in first
    for command in rest + buildspec["phases"]["build"]["commands"]:
        assert '[ -n "$SKIP" ] ||' in command or '[ -z "$SKIP" ] &&' in command, command
    script = (root / "scripts/deploy-route.sh").read_text()
    assert 'PARAMETER="/hoa-portal/deploy-with"' in script
    assert "ParameterNotFound|AccessDenied" in script  # not set up: GitHub deploys
    boot = (root / "infra/bootstrap/main.tf").read_text()
    statements = boot.split("deploy_statements = [", 1)[1].split("\n  ]\n}", 1)[0]
    assert "parameter/${var.name}/deploy-with" in statements
    parameter = boot.split('resource "aws_ssm_parameter" "deploy_with"', 1)[1].split("\n}\n", 1)[0]
    assert 'value       = "github"' in parameter and "ignore_changes = [value]" in parameter
    tool = (root / "scripts/deploy-settings.sh").read_text()
    assert 'ROUTE="/$NAME/deploy-with"' in tool
    assert "github | codebuild) ;;" in tool


def test_every_setting_the_deploy_passes_is_an_app_variable():
    import re

    declared = set(
        re.findall(r'^variable "(\w+)"', (_root() / "infra/app/variables.tf").read_text(), re.M)
    )
    settings = _deploy_settings()
    assert len(settings) == len(set(settings))
    assert {name.lower() for name in settings} <= declared
    assert "export \"TF_VAR_$(tr '[:upper:]' '[:lower:]' <<< \"$setting\")=${!setting:-}\"" in (
        _deploy_script()
    )
    # scripts/deploy-settings.sh checks names against the same list.
    tool = (_root() / "scripts/deploy-settings.sh").read_text()
    assert '"$REPO/scripts/deploy.sh"' in tool and "^SETTINGS=" in tool
    # Read back from the web function under the names infra/app gives them.
    app = (_root() / "infra/app/main.tf").read_text()
    for setting, env in (
        ("DOCUMENT_BUCKET", "S3_BUCKET"),
        ("DOCUMENT_KMS_KEY_ARN", "S3_KMS_KEY_ID"),
    ):
        assert f'"{setting}": "{env}"' in tool and f"    {env} " in app


def test_codebuild_may_do_what_the_github_deploy_role_may_and_no_more():
    """infra/bootstrap gives both deploy roles one list of permissions, and the CodeBuild
    role is named outside the roles a deploy may create or change."""
    boot = (_root() / "infra/bootstrap/main.tf").read_text()
    assert boot.count("Statement = local.deploy_statements") == 2
    assert boot.count("Statement = local.deploy_web_domain_statements") == 2
    assert 'role_arns = "arn:aws:iam::${local.account}:role/${var.name}-*"' in boot
    assert 'name  = "codebuild-${var.name}"' in boot
    build = boot.split('resource "aws_iam_role_policy" "codebuild_build"', 1)[1].split("\n}\n", 1)[
        0
    ]
    assert '"ssm:GetParameter"' in build and "Resource = local.codebuild_params" in build
    assert '"iam:' not in build and '"*"' not in build
    webhook = boot.split('resource "aws_codebuild_webhook" "deploy"', 1)[1].split("\n}\n", 1)[0]
    assert 'var.codebuild_auto_deploy == "on"' in webhook
    assert 'pattern = "^refs/heads/main$"' in webhook
    settings = boot.split('resource "aws_ssm_parameter" "deploy_settings"', 1)[1]
    assert 'type        = "String"' in settings  # nothing secret: secrets stay in the secret
    assert "ignore_changes = [value]" in settings


def test_deploy_can_be_rerun_for_the_same_commit():
    build = _deploy_step("Build and push the image")
    assert build.index("aws ecr describe-images") < build.index("docker build")


def test_a_new_secret_value_restarts_the_functions():
    script = _deploy_script()
    find = _deploy_step("Find the secret's current version")
    assert "describe-secret" in find and "TF_VAR_secret_version" in find
    assert "get-secret-value" not in script  # metadata only
    assert script.index("Find the secret's current version") < script.index(
        "Update the tasks function"
    )
    tf = (_root() / "infra/app/main.tf").read_text()
    assert "SECRET_VERSION                = var.secret_version" in tf


def test_migrations_run_before_the_web_function_changes():
    script = _deploy_script()
    tasks, migrate, full = (
        script.index('step "Update the tasks function"'),
        script.index('step "Migrate the database"'),
        script.index('step "Apply infrastructure"'),
    )
    assert tasks < migrate < full
    targeted = _deploy_step("Update the tasks function")
    assert "-target=aws_lambda_function.tasks" in targeted
    assert "-target=aws_iam_role_policy.lambda" in targeted  # lets it read the secret
    assert "-target" not in _deploy_step("Apply infrastructure")
    invoke = _deploy_step("Migrate the database")
    assert "AWS_MAX_ATTEMPTS=1 aws lambda invoke" in invoke  # no second, overlapping migration
    assert "--cli-read-timeout 900" in invoke
    assert "die " in invoke  # a failed migration stops the deploy before the web function


def test_codebuild_deploys_one_at_a_time():
    """GitHub's concurrency group does this for Actions; in CodeBuild a build waits for
    any earlier build of the project still running, before Terraform starts."""
    script = _deploy_script()
    wait = script.split("# --- One deploy at a time", 1)[1].split("# --- Terraform", 1)[0]
    assert 'select(.buildStatus == "IN_PROGRESS" and .buildNumber < $mine)' in wait
    assert script.index("# --- One deploy at a time") < script.index("terraform init")


def test_deploy_warns_when_no_migration_ran():
    script = _deploy_script()
    assert "newer than this code" in script and 'echo "::warning::$*"' in script


def test_bootstrap_script_settings_match_terraform():
    """scripts/bootstrap.sh (DEPLOY.md, step 1) passes only settings infra/bootstrap
    declares, and keeps them in a file git ignores, next to the state."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "bootstrap.sh"
    settable = re.search(r'^SETTABLE="([^"]+)"', script.read_text(), re.M).group(1).split()
    declared = re.findall(r'^variable "(\w+)"', (root / "infra/bootstrap/variables.tf").read_text(),
                          re.M)  # fmt: skip
    assert set(settable) == set(declared) - {"name"}
    assert "infra/bootstrap/settings.auto.tfvars.json" in (root / ".gitignore").read_text().split()


def test_a_cold_tasks_function_can_send_email_for_a_community(tmp_path):
    """The tasks function's first import of the models can happen inside a community (the
    "outbox" task right after an invitation). It used to fail with a circular import:
    models read the community's settings, which import the models again. The email then
    waited for the hourly pass."""
    import os
    import subprocess
    import sys

    code = (
        "from app.tenancy import for_community\n"
        "with for_community(1):\n"
        "    import app.email.outbox, app.routes.documents\n"
        "print('imported')\n"
    )
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path / 'cold.db'}"}
    run = subprocess.run(  # noqa: S603  (a fresh interpreter: nothing imported yet)
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )
    assert run.returncode == 0, run.stderr[-2000:]
    assert "imported" in run.stdout


def test_migrating_leaves_the_functions_logging_alone(monkeypatch):
    """alembic.ini's logging setup turned the root logger down to WARNING and disabled the
    app's loggers, so after a deploy's migration the warm tasks function logged nothing."""
    import logging
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    monkeypatch.setattr(get_settings(), "database_url", "postgresql+psycopg://u:p@db.example/x")
    root = logging.getLogger()
    handler = logging.NullHandler()  # Lambda's runtime gives the root logger a handler
    root.addHandler(handler)
    level = root.level
    try:
        app_log = logging.getLogger("app.worker")
        cfg = Config(str(Path(__file__).parents[1] / "alembic.ini"))
        cfg.set_main_option("script_location", str(Path(__file__).parents[1] / "migrations"))
        command.upgrade(cfg, "head", sql=True)  # offline: connects to nothing
        assert root.level == level and not app_log.disabled
    finally:
        root.removeHandler(handler)


def test_deploy_guide_script_steps_start_from_a_fresh_shell():
    """Each command block in DEPLOY.md that runs one of the scripts first goes to the
    clone itself, so it works in a new CloudShell session without an earlier step."""
    import re
    from pathlib import Path

    guide = (Path(__file__).resolve().parent.parent / "DEPLOY.md").read_text()
    blocks = [b for b in re.findall(r"```\n(.*?)```", guide, re.S) if "./scripts/" in b]
    assert blocks
    for block in blocks:
        assert block.lstrip().startswith("cd ~/hunters-run"), block


def test_a_web_address_on_route53_needs_no_certificate_arn():
    """DEPLOY.md, step 9: with infra/bootstrap's web_domain, setting WEB_DOMAIN alone
    serves every community's name: the deploy finds the ISSUED certificate by listing (the
    deploy role can't read certificates themselves), the app adds one wildcard address
    and record, and the deploy checks the site without failing while DNS catches up."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    app = (root / "infra/app/main.tf").read_text()
    assert 'data "aws_acm_certificate"' not in app  # it needs acm:GetCertificate
    assert 'domain_name = "*.${var.web_domain}"' in app
    assert 'name    = "*.${var.web_domain}"' in app
    assert 'resource "aws_route53_record" "custom"' in app
    assert "WEB_DOMAIN                    = var.web_domain" in app
    boot = (root / "infra/bootstrap/main.tf").read_text()
    assert 'resource "aws_route53_zone" "web"' in boot
    assert 'resource "aws_acm_certificate" "web"' in boot
    assert "web_nameservers" in (root / "infra/bootstrap/outputs.tf").read_text()
    script = _deploy_script()
    assert "api_endpoint" in script and "The portal answers at" in script
    _deploy_passes("WEB_DOMAIN")
    assert "aws acm list-certificates --certificate-statuses ISSUED" in script
    assert 'export TF_VAR_web_certificate_arn="$arn"' in script
    # The deploy role may list certificates, which is all the lookup needs.
    assert '"acm:ListCertificates"' in boot


def test_the_domain_itself_is_the_platforms_sign_up_address():
    """DEPLOY.md, step 14: the deploy serves the bare domain (the certificate covers it),
    and passes the platform's sending address and who hears about sign-ups."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    app = (root / "infra/app/main.tf").read_text()
    assert 'resource "aws_apigatewayv2_domain_name" "platform"' in app
    assert "domain_name = var.web_domain\n" in app and "name    = var.web_domain\n" in app
    boot = (root / "infra/bootstrap/main.tf").read_text()
    assert "domain_name               = var.web_domain" in boot
    for name in (
        "PLATFORM_EMAIL_FROM",
        "PLATFORM_EMAIL_PROVIDER",
        "PLATFORM_EMAIL_REPLY_TO",
        "PLATFORM_SMTP_USERNAME",
        "SIGNUP_NOTIFY_EMAILS",
        "SIGNUPS_PER_DAY",
        "TRIAL_DAYS",
        "TERMS_VERSION",
        "SIGNUP_BY_REQUEST",
    ):
        _deploy_passes(name)
        assert f"= var.{name.lower()}" in app
    assert "PLATFORM_SMTP_PASSWORD" in (root / "DEPLOY.md").read_text()


def test_the_platform_alone_can_send_through_ses():
    """DEPLOY.md, step 14: PLATFORM_EMAIL_PROVIDER=ses gets the functions SES's region and
    send permission while EMAIL_PROVIDER stays smtp, and the guide's SES way needs no Gmail."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    app = (root / "infra/app/main.tf").read_text()
    assert 'ses         = !local.smtp || var.platform_email_provider == "ses"' in app
    assert 'SES_REGION                 = local.ses ? local.region : ""' in app
    assert "local.ses ? [" in app and '"ses:SendRawEmail"' in app
    guide = (root / "DEPLOY.md").read_text()
    step = guide[guide.index("### 14.") : guide.index("### 15.")]
    ses = step[step.index("#### With your domain") : step.index("#### With a Gmail")]
    assert "gh variable set PLATFORM_EMAIL_PROVIDER --body ses" in ses
    assert "PLATFORM_SMTP_PASSWORD" not in ses
    assert "EMAIL_PROVIDER` isn't touched" in step


def test_the_functions_may_use_the_document_bucket_only_once_bootstrap_allows_it():
    """Step 15: what infra/app grants for the bucket and key is inside the boundary that
    infra/bootstrap adds with them, and the portal gets no delete there."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    app_tf = (root / "infra/app/main.tf").read_text()
    boot = (root / "infra/bootstrap/main.tf").read_text()
    for actions in ('["s3:GetObject", "s3:PutObject"]', '["kms:GenerateDataKey", "kms:Decrypt"]'):
        assert actions in app_tf and actions in boot
    granted = boot.split("local.documents ? [", 1)[1].split("] : []", 1)[0]
    assert "aws_s3_bucket.documents" in granted and "s3:DeleteObject" not in granted
    documents = app_tf.split("local.documents ? [", 1)[1].split("] : []", 1)[0]
    assert "var.document_bucket" in documents and "s3:DeleteObject" not in documents
    assert 'STORAGE_BACKEND         = local.documents ? "s3" : ""' in app_tf
    _deploy_passes("DOCUMENT_BUCKET")
    _deploy_passes("DOCUMENT_KMS_KEY_ARN")


def test_email_from_the_web_domain_puts_its_records_in_the_zone():
    """DEPLOY.md, step 6: with email_domain in web_domain's zone, bootstrap adds SES's DKIM
    records, a mail. sender with its MX and SPF records, and a DMARC record that rejects
    nothing; with DNS elsewhere it adds the SES identity only."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    boot = (root / "infra/bootstrap/main.tf").read_text()
    section = boot.split("# --- Optional: email from the portal's own domain", 1)[1].split(
        "# --- Optional:", 1
    )[0]
    records = re.findall(
        r'resource "aws_route53_record" "(\w+)" \{\n  count   = local\.email_in_zone \? (\d)',
        section,
    )
    assert dict(records) == {
        "ses_dkim": "3",
        "ses_mail_from_mx": "1",
        "ses_mail_from_spf": "1",
        "dmarc": "1",
    }
    assert 'endswith(var.email_domain, ".${var.web_domain}")' in section
    assert section.count("zone_id = aws_route53_zone.web[0].zone_id") == 4
    assert (
        '"${aws_sesv2_email_identity.domain[0].dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"'
        in section
    )
    assert 'records = ["10 feedback-smtp.${var.region}.amazonses.com"]' in section
    assert 'records = ["v=spf1 include:amazonses.com ~all"]' in section
    assert 'records = ["v=DMARC1; p=none;"]' in section
    assert 'behavior_on_mx_failure = "USE_DEFAULT_VALUE"' in section
    guide = (root / "DEPLOY.md").read_text().split("### 6.", 1)[1].split("### 7.", 1)[0]
    assert "./scripts/bootstrap.sh apply email_domain=your-domain.com" in guide
    assert "**8 to add, 0 to change, 0 to destroy**" in guide
    assert "Request production access" in guide


def test_board_mail_is_received_only_once_bootstrap_sets_it_up():
    """Step 19: the functions may read and delete board mail only in its bucket, inside
    the boundary bootstrap adds with it; SES keeps it there first, then starts the tasks
    function from this one rule."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    app_tf = (root / "infra/app/main.tf").read_text()
    boot = (root / "infra/bootstrap/main.tf").read_text()
    mail = app_tf.split("local.board_email ? [", 1)[1].split("] : []", 1)[0]
    assert '["s3:GetObject", "s3:DeleteObject"]' in mail and "/mail/*" in mail
    granted = boot.split("local.board_email ? [", 1)[1].split("] : []", 1)[0]
    assert '["s3:GetObject", "s3:DeleteObject"]' in granted
    assert "aws_s3_bucket.board_email[0].arn}/${local.board_email_prefix}*" in granted
    rule = boot.split('resource "aws_ses_receipt_rule" "board_email"', 1)[1]
    assert rule.index("s3_action") < rule.index("lambda_action")
    assert re.search(r"scan_enabled\s*=\s*true", rule)
    assert 'invocation_type = "Event"' in rule
    permission = boot.split('resource "aws_lambda_permission" "board_email"', 1)[1].split("\n}", 1)[
        0
    ]
    assert "source_arn     = local.board_email_rule_arn" in permission
    assert "days = 7" in boot.split('"aws_s3_bucket_lifecycle_configuration" "board_email"', 1)[1]
    assert 'board_email_prefix = "mail/"' in boot
    _deploy_passes("BOARD_EMAIL_DOMAIN")
    _deploy_passes("BOARD_EMAIL_BUCKET")
    outputs = (root / "infra/bootstrap/outputs.tf").read_text()
    assert "BOARD_EMAIL_DOMAIN" in outputs and "BOARD_EMAIL_BUCKET" in outputs
    script = (root / "scripts/bootstrap.sh").read_text()
    assert "board_email_domain" in script.split("SETTABLE=", 1)[1].split("\n", 1)[0]
