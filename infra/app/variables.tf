variable "name" {
  description = "Same prefix as infra/bootstrap."
  type        = string
  default     = "hoa-portal"
}

variable "secret_version" {
  description = "The secret's current version id (set by the deploy workflow). A new value restarts the functions so they read the new secret."
  type        = string
  default     = ""
}

variable "image_tag" {
  description = "Container image tag to run (the deploy workflow passes the git commit)."
  type        = string
}

variable "hoa_name" {
  description = "Shown in the header and in emails."
  type        = string
}

variable "email_from" {
  description = "Sender, e.g. \"Your HOA <yourhoa@gmail.com>\". With Gmail it must be the account's own address; with SES, an address on email_domain."
  type        = string
}

variable "email_provider" {
  description = "smtp (the HOA's Gmail account, the default; no domain needed) or ses (needs email_domain verified by infra/bootstrap). Empty means smtp."
  type        = string
  default     = "smtp"
  validation {
    condition     = contains(["", "smtp", "ses"], var.email_provider)
    error_message = "email_provider must be smtp or ses."
  }
}

variable "email_domain" {
  description = "Only for email_provider = ses: the domain verified in SES by infra/bootstrap."
  type        = string
  default     = ""
}

variable "smtp_host" {
  description = "For email_provider = smtp. The login and app password are in the secret (DEPLOY.md, step 4)."
  type        = string
  default     = "smtp.gmail.com"
}

variable "smtp_port" {
  description = "For email_provider = smtp: 587 with STARTTLS."
  type        = number
  default     = 587
}

variable "inbox_address" {
  description = "Optional: the Gmail address people cc so the weekly review reads the chain (DEPLOY.md, step 10). Usually the account email is sent from."
  type        = string
  default     = ""
}

variable "platform_email_from" {
  description = "Optional: the address new HOAs sign up from, e.g. \"Acme Commons <you@gmail.com>\" (DEPLOY.md, step 14). Empty keeps sign-up closed."
  type        = string
  default     = ""
}

variable "platform_email_provider" {
  description = "Optional: ses sends platform_email_from through SES (an address on the SES domain, DEPLOY.md step 6) while email_provider stays smtp. Empty means the same as email_provider."
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "smtp", "ses"], var.platform_email_provider)
    error_message = "platform_email_provider must be empty, smtp or ses."
  }
}

variable "platform_email_reply_to" {
  description = "Optional: where replies to the platform's own mail go, e.g. an inbox you read when platform_email_from takes no mail (DEPLOY.md, step 14)."
  type        = string
  default     = ""
}

variable "platform_smtp_username" {
  description = "Optional: the Gmail login for platform_email_from; its app password is PLATFORM_SMTP_PASSWORD in the secret (DEPLOY.md, step 14)."
  type        = string
  default     = ""
}

variable "signup_notify_emails" {
  description = "Optional: who hears about each new HOA that signs up, comma separated (DEPLOY.md, step 14)."
  type        = string
  default     = ""
}

variable "dropbox_connect" {
  description = "Optional: true lets each HOA connect its own Dropbox from the Setup page (DEPLOY.md, step 16)."
  type        = string
  default     = ""
}

variable "stripe_plan_price_id" {
  description = "Optional: the Stripe price id of the monthly plan, like price_123 (DEPLOY.md, step 17)."
  type        = string
  default     = ""
}

variable "stripe_setup_price_id" {
  description = "Optional: the Stripe price id of the one-time setup help payment (DEPLOY.md, step 17)."
  type        = string
  default     = ""
}

variable "stripe_plan_words" {
  description = "Optional: what the Billing page says the plan costs, like \"$10 a month\"."
  type        = string
  default     = ""
}

variable "stripe_setup_words" {
  description = "Optional: what the Billing page says setup help costs, like \"$250 once\"."
  type        = string
  default     = ""
}

variable "signups_per_day" {
  description = "Optional: how many new HOAs may start signing up in any 24 hours; 0 closes sign-up. Empty means 10."
  type        = string
  default     = ""
}

variable "trial_days" {
  description = "Optional: how many days a new HOA's free first month lasts; 0 turns it off. Empty means 30."
  type        = string
  default     = ""
}

variable "signup_by_request" {
  description = "Optional: false lets new HOAs sign up straight away; empty or true has them request access, and you approve each one."
  type        = string
  default     = ""
}

variable "terms_version" {
  description = "Optional: the version of the Terms of Service and Privacy Policy everyone agrees to, like 2026-12-01. Empty uses the version in the code, and off turns the agree step off."
  type        = string
  default     = ""
}

variable "management_notify_emails" {
  description = "Extra addresses that get homeowners' questions to management, comma separated."
  type        = string
  default     = ""
}

variable "management_subject_prefix" {
  description = "What every email to the management company starts its subject with. Empty means hoa_name."
  type        = string
  default     = ""
}

variable "hoa_timezone" {
  type    = string
  default = "America/New_York"
}

variable "web_domain" {
  description = <<-EOT
    Optional, e.g. zencommons.com: infra/bootstrap's web_domain (DEPLOY.md, step 9). Every
    name under it reaches the portal, and each community's BASE_URL picks its own.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z]{2,}$", var.web_domain)) || var.web_domain == ""
    error_message = "web_domain is a domain in lower case, e.g. zencommons.com."
  }
}

variable "web_certificate_arn" {
  description = "Set by the Deploy workflow: the ISSUED certificate infra/bootstrap made for the domain."
  type        = string
  default     = ""
}

variable "custom_domain" {
  description = <<-EOT
    Optional, e.g. huntersrun.zencommons.com (DEPLOY.md, step 9). The name after the first
    dot is infra/bootstrap's web_domain, unless custom_domain_certificate_arn is set too.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = var.custom_domain == "" || length(split(".", var.custom_domain)) >= 3
    error_message = "custom_domain is a name under your domain, e.g. huntersrun.zencommons.com."
  }
}

variable "custom_domain_certificate_arn" {
  description = "Only when the domain's DNS isn't in Route 53: an ISSUED ACM certificate for custom_domain, in this region."
  type        = string
  default     = ""
}

variable "worker_schedule" {
  description = "How often to sync Dropbox, retry email and tidy up. Hourly lets the database sleep."
  type        = string
  default     = "rate(1 hour)"
}

variable "anthropic_model" {
  description = "The portal knows claude-haiku-5-5, claude-sonnet-5-5 and claude-opus-5-5. For any other model, also set both chat_price variables."
  type        = string
  default     = "claude-haiku-5-5"
}

variable "chat_price_input_per_mtok" {
  description = "USD per million input tokens, for the budget. Leave empty for a model the portal knows."
  type        = string
  default     = ""
}

variable "chat_price_output_per_mtok" {
  description = "USD per million output tokens, for the budget. Leave empty for a model the portal knows."
  type        = string
  default     = ""
}

variable "chat_daily_limit_per_user" {
  description = "Questions per person per day. 0 = no limit."
  type        = number
  default     = 20
}

variable "chat_monthly_budget_usd" {
  description = "Estimated assistant spend per month before it pauses. 0 = no limit."
  type        = number
  default     = 5
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "document_bucket" {
  description = "Optional: the bucket for documents kept with the portal (bootstrap output, DEPLOY.md step 15)."
  type        = string
  default     = ""
}

variable "document_kms_key_arn" {
  description = "The KMS key that encrypts document_bucket (bootstrap output). Needed with document_bucket."
  type        = string
  default     = ""
}


variable "board_email_domain" {
  description = "Optional: the name each association's board address is under, like board.zencommons.com (bootstrap output, DEPLOY.md step 19)."
  type        = string
  default     = ""
}

variable "board_email_bucket" {
  description = "The bucket SES keeps board mail in (bootstrap output). Needed with board_email_domain."
  type        = string
  default     = ""
}
