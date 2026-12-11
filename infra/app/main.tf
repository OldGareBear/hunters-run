# The portal on AWS Lambda behind an API Gateway HTTP API. No VPC: the functions
# reach Neon, Dropbox and the Anthropic API over the internet, so there's no NAT
# gateway to pay for. That includes email: by default it goes out through the HOA's
# Gmail account over SMTP (smtp.gmail.com:587, STARTTLS), so no domain is needed.
# Applied by .github/workflows/deploy.yml.

data "aws_caller_identity" "me" {}
data "aws_region" "current" {}

data "aws_ecr_repository" "app" {
  name = var.name
}

data "aws_secretsmanager_secret" "app" {
  name = "${var.name}/production"
}

data "aws_iam_policy" "boundary" {
  name = "${var.name}-lambda-boundary"
}

locals {
  region         = data.aws_region.current.region
  account        = data.aws_caller_identity.me.account_id
  image          = "${data.aws_ecr_repository.app.repository_url}:${var.image_tag}"
  tasks_function = "${var.name}-tasks"
  base_url       = var.custom_domain != "" ? "https://${var.custom_domain}" : aws_apigatewayv2_api.http.api_endpoint
  # The deploy workflow passes an unset GitHub variable as "", which means the default.
  email_provider = var.email_provider != "" ? var.email_provider : "smtp"
  smtp           = local.email_provider == "smtp"
  # SES is needed when either the HOAs' mail or the platform's own address uses it.
  ses         = !local.smtp || var.platform_email_provider == "ses"
  documents   = var.document_bucket != "" && var.document_kms_key_arn != ""
  board_email = var.board_email_domain != "" && var.board_email_bucket != ""

  # Non-secret settings. The secrets (database URL, API keys, Dropbox) come from the
  # Secrets Manager secret at start-up; see DEPLOY.md for its contents.
  env_all = {
    APP_ENV                       = "production"
    AWS_SECRETS_MANAGER_SECRET_ID = data.aws_secretsmanager_secret.app.name
    SECRET_VERSION                = var.secret_version # not read by the app; see variables.tf
    HOA_NAME                      = var.hoa_name
    BASE_URL                      = local.base_url
    WEB_DOMAIN                    = var.web_domain
    SESSION_COOKIE_SECURE         = "true"
    HOA_TIMEZONE                  = var.hoa_timezone
    DATABASE_NULL_POOL            = "true"
    TASKS_FUNCTION_NAME           = local.tasks_function
    DOCUMENT_SOURCE               = "dropbox"
    DOWNLOAD_REDIRECT_OVER_MB     = "4"
    # Keyword search alone until VOYAGE_API_KEY is in the secret (DEPLOY.md, step 12).
    RETRIEVAL                  = "hybrid"
    EMBEDDING_PROVIDER         = "voyage"
    LLM_PROVIDER               = "anthropic"
    ANTHROPIC_MODEL            = var.anthropic_model
    CHAT_PRICE_INPUT_PER_MTOK  = var.chat_price_input_per_mtok
    CHAT_PRICE_OUTPUT_PER_MTOK = var.chat_price_output_per_mtok
    CHAT_DAILY_LIMIT_PER_USER  = tostring(var.chat_daily_limit_per_user)
    CHAT_MONTHLY_BUDGET_USD    = tostring(var.chat_monthly_budget_usd)
    EMAIL_PROVIDER             = local.email_provider
    SES_REGION                 = local.ses ? local.region : ""
    SMTP_HOST                  = local.smtp ? var.smtp_host : ""
    SMTP_PORT                  = local.smtp ? tostring(var.smtp_port) : ""
    SMTP_STARTTLS              = local.smtp ? "true" : ""
    EMAIL_FROM                 = var.email_from
    EMAIL_SEND_INLINE          = "true"
    MANAGEMENT_NOTIFY_EMAILS   = var.management_notify_emails
    MANAGEMENT_SUBJECT_PREFIX  = var.management_subject_prefix
    INBOX_ADDRESS              = var.inbox_address
    BOARD_EMAIL_DOMAIN         = local.board_email ? var.board_email_domain : ""
    BOARD_EMAIL_BUCKET         = local.board_email ? var.board_email_bucket : ""
    PLATFORM_EMAIL_FROM        = var.platform_email_from
    PLATFORM_EMAIL_PROVIDER    = var.platform_email_provider
    PLATFORM_EMAIL_REPLY_TO    = var.platform_email_reply_to
    PLATFORM_SMTP_USERNAME     = var.platform_smtp_username
    SIGNUP_NOTIFY_EMAILS       = var.signup_notify_emails
    SIGNUPS_PER_DAY            = var.signups_per_day
    TRIAL_DAYS                 = var.trial_days
    TERMS_VERSION              = var.terms_version
    SIGNUP_BY_REQUEST          = var.signup_by_request
    DROPBOX_CONNECT            = var.dropbox_connect
    # Payments on Stripe's page (DEPLOY.md, step 17); its keys are in the secret.
    STRIPE_PLAN_PRICE_ID  = var.stripe_plan_price_id
    STRIPE_SETUP_PRICE_ID = var.stripe_setup_price_id
    STRIPE_PLAN_WORDS     = var.stripe_plan_words
    STRIPE_SETUP_WORDS    = var.stripe_setup_words
    # Documents HOAs keep with the portal (DEPLOY.md, step 15).
    STORAGE_BACKEND         = local.documents ? "s3" : ""
    S3_BUCKET               = local.documents ? var.document_bucket : ""
    S3_KMS_KEY_ID           = local.documents ? var.document_kms_key_arn : ""
    S3_REGION               = local.documents ? local.region : ""
    PYTHONDONTWRITEBYTECODE = "1"
  }
  # An optional setting left empty is left out, the same to the app as unset.
  env = { for k, v in local.env_all : k => v if v != "" }
}

# --- Permissions for the functions --------------------------------------------------
resource "aws_iam_role" "lambda" {
  name                 = "${var.name}-lambda"
  permissions_boundary = data.aws_iam_policy.boundary.arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "lambda" {
  name = "app"
  role = aws_iam_role.lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["${aws_cloudwatch_log_group.web.arn}:*", "${aws_cloudwatch_log_group.tasks.arn}:*"]
      },
      {
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = data.aws_secretsmanager_secret.app.arn
      },
      {
        # The web function hands email and Dropbox syncs to the tasks function.
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.tasks.arn
      },
      ], local.documents ? [
      {
        # Documents HOAs keep with the portal: read and add, never delete.
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "arn:aws:s3:::${var.document_bucket}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource = var.document_kms_key_arn
      },
      ] : [], local.board_email ? [
      {
        # Board mail SES received (DEPLOY.md, step 19): read each message once, then delete it.
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:DeleteObject"]
        Resource = "arn:aws:s3:::${var.board_email_bucket}/mail/*"
      },
      ] : [], local.ses ? [
      {
        # Only when sending through SES. Every identity in this account and region, not
        # just the sending domain: in the SES sandbox, SES also checks the (verified)
        # recipient's identity against this.
        Effect   = "Allow"
        Action   = ["ses:SendEmail", "ses:SendRawEmail"]
        Resource = "arn:aws:ses:${local.region}:${local.account}:identity/*"
      },
    ] : [])
  })
}

resource "aws_cloudwatch_log_group" "web" {
  name              = "/aws/lambda/${var.name}-web"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "tasks" {
  name              = "/aws/lambda/${local.tasks_function}"
  retention_in_days = var.log_retention_days
}

# --- Functions (one image, two jobs) ------------------------------------------------
resource "aws_lambda_function" "web" {
  function_name = "${var.name}-web"
  role          = aws_iam_role.lambda.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["x86_64"]
  memory_size   = 1024
  timeout       = 29 # API Gateway gives up at 30 seconds
  environment {
    variables = local.env
  }
  depends_on = [aws_cloudwatch_log_group.web]
}

resource "aws_lambda_function" "tasks" {
  function_name = local.tasks_function
  role          = aws_iam_role.lambda.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["x86_64"]
  memory_size   = 1024
  timeout       = 900 # a first Dropbox import can take a few minutes
  environment {
    variables = local.env
  }
  depends_on = [aws_cloudwatch_log_group.tasks]
}

# --- HTTPS front door ----------------------------------------------------------------
resource "aws_apigatewayv2_api" "http" {
  name          = var.name
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "web" {
  api_id                 = aws_apigatewayv2_api.http.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.web.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 29000
}

resource "aws_apigatewayv2_route" "all" {
  api_id    = aws_apigatewayv2_api.http.id
  route_key = "$default"
  target    = "integrations/${aws_apigatewayv2_integration.web.id}"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.http.id
  name        = "$default"
  auto_deploy = true
  # Plenty for a few dozen people, and a ceiling on what abuse could cost.
  default_route_settings {
    throttling_rate_limit  = 20
    throttling_burst_limit = 40
  }
}

resource "aws_lambda_permission" "api" {
  statement_id  = "AllowApiGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.web.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.http.execution_arn}/*/*"
}

# --- Optional: the communities' web addresses (DEPLOY.md, step 9) ------------------
# With web_domain (infra/bootstrap's domain, e.g. zencommons.com), every name under it
# reaches the portal through one wildcard address, *.zencommons.com, and each community
# picks its own name with its BASE_URL (huntersrun.zencommons.com): adding a community
# needs no change here. The certificate (the domain and *.domain) is infra/bootstrap's,
# found by the Deploy workflow once it's ISSUED (web_certificate_arn). custom_domain is the older single-address way; with it alone the
# zone is the name after its first dot. With a certificate ARN too, DNS is elsewhere: add
# the CNAME from the custom_domain_target output by hand.
locals {
  custom_labels  = split(".", var.custom_domain)
  custom_route53 = var.custom_domain != "" && var.custom_domain_certificate_arn == ""
  custom_parent  = join(".", slice(local.custom_labels, 1, length(local.custom_labels)))
  zone_name      = var.web_domain != "" ? var.web_domain : (local.custom_route53 ? local.custom_parent : "")
}

data "aws_route53_zone" "web" {
  count        = local.zone_name != "" ? 1 : 0
  name         = local.zone_name
  private_zone = false
}

resource "aws_apigatewayv2_domain_name" "communities" {
  count       = var.web_domain == "" ? 0 : 1
  domain_name = "*.${var.web_domain}"
  domain_name_configuration {
    certificate_arn = var.web_certificate_arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }
  lifecycle {
    precondition {
      condition     = var.web_certificate_arn != ""
      error_message = "No certificate for web_domain: the Deploy workflow finds it once it's ISSUED."
    }
  }
}

resource "aws_apigatewayv2_api_mapping" "communities" {
  count       = var.web_domain == "" ? 0 : 1
  api_id      = aws_apigatewayv2_api.http.id
  domain_name = aws_apigatewayv2_domain_name.communities[0].id
  stage       = aws_apigatewayv2_stage.default.id
}

resource "aws_route53_record" "communities" {
  count   = var.web_domain == "" ? 0 : 1
  zone_id = data.aws_route53_zone.web[0].zone_id
  name    = "*.${var.web_domain}"
  type    = "A"
  alias {
    name                   = aws_apigatewayv2_domain_name.communities[0].domain_name_configuration[0].target_domain_name
    zone_id                = aws_apigatewayv2_domain_name.communities[0].domain_name_configuration[0].hosted_zone_id
    evaluate_target_health = false
  }
}

# The domain itself (zencommons.com, say) is the platform's own address, where a new HOA
# signs up (app/platform.py); www under it is too, through the wildcard. The certificate
# already covers it.
resource "aws_apigatewayv2_domain_name" "platform" {
  count       = var.web_domain == "" ? 0 : 1
  domain_name = var.web_domain
  domain_name_configuration {
    certificate_arn = var.web_certificate_arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }
}

resource "aws_apigatewayv2_api_mapping" "platform" {
  count       = var.web_domain == "" ? 0 : 1
  api_id      = aws_apigatewayv2_api.http.id
  domain_name = aws_apigatewayv2_domain_name.platform[0].id
  stage       = aws_apigatewayv2_stage.default.id
}

resource "aws_route53_record" "platform" {
  count   = var.web_domain == "" ? 0 : 1
  zone_id = data.aws_route53_zone.web[0].zone_id
  name    = var.web_domain
  type    = "A"
  alias {
    name                   = aws_apigatewayv2_domain_name.platform[0].domain_name_configuration[0].target_domain_name
    zone_id                = aws_apigatewayv2_domain_name.platform[0].domain_name_configuration[0].hosted_zone_id
    evaluate_target_health = false
  }
}

resource "aws_apigatewayv2_domain_name" "custom" {
  count       = var.custom_domain == "" ? 0 : 1
  domain_name = var.custom_domain
  domain_name_configuration {
    certificate_arn = local.custom_route53 ? var.web_certificate_arn : var.custom_domain_certificate_arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }
  lifecycle {
    precondition {
      condition     = !local.custom_route53 || var.web_domain == "" || local.custom_parent == var.web_domain
      error_message = "custom_domain must be a name under web_domain, or leave custom_domain unset."
    }
    precondition {
      condition     = !local.custom_route53 || var.web_certificate_arn != ""
      error_message = "No certificate for custom_domain's zone: the Deploy workflow finds it once it's ISSUED."
    }
  }
}

resource "aws_apigatewayv2_api_mapping" "custom" {
  count       = var.custom_domain == "" ? 0 : 1
  api_id      = aws_apigatewayv2_api.http.id
  domain_name = aws_apigatewayv2_domain_name.custom[0].id
  stage       = aws_apigatewayv2_stage.default.id
}

resource "aws_route53_record" "custom" {
  count   = local.custom_route53 ? 1 : 0
  zone_id = data.aws_route53_zone.web[0].zone_id
  name    = var.custom_domain
  type    = "A"
  alias {
    name                   = aws_apigatewayv2_domain_name.custom[0].domain_name_configuration[0].target_domain_name
    zone_id                = aws_apigatewayv2_domain_name.custom[0].domain_name_configuration[0].hosted_zone_id
    evaluate_target_health = false
  }
}

# --- Schedule: Dropbox sync, email retries, tidy-up ---------------------------------
resource "aws_cloudwatch_event_rule" "worker" {
  name                = "${var.name}-worker"
  schedule_expression = var.worker_schedule
}

resource "aws_cloudwatch_event_target" "worker" {
  rule  = aws_cloudwatch_event_rule.worker.name
  arn   = aws_lambda_function.tasks.arn
  input = jsonencode({ task = "worker" })
}

resource "aws_lambda_permission" "schedule" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.tasks.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.worker.arn
}

# --- Keep one copy of the web function loaded ------------------------------------------
# Without traffic Lambda unloads the web function, and the next visitor waits seconds for
# a copy to start. Every 5 minutes this sends it {"task": "ping"}, which loads nothing
# new and never touches the database, so the database can still sleep. About 9,000 calls
# a month: inside Lambda's free tier.
resource "aws_cloudwatch_event_rule" "keep_warm" {
  name                = "${var.name}-keep-warm"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "keep_warm" {
  rule  = aws_cloudwatch_event_rule.keep_warm.name
  arn   = aws_lambda_function.web.arn
  input = jsonencode({ task = "ping" })
}

resource "aws_lambda_permission" "keep_warm" {
  statement_id  = "AllowKeepWarm"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.web.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.keep_warm.arn
}
