variable "region" {
  description = "AWS region for everything, e.g. us-east-1."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Prefix for every resource. Changing it later means recreating everything."
  type        = string
  default     = "hoa-portal"
}

variable "github_repo" {
  description = "The GitHub repository allowed to deploy, as owner/name."
  type        = string
}

variable "github_subject_prefix" {
  description = <<-EOT
    Only if the repository uses GitHub's immutable OIDC subject (owner and repository ids
    in the token's sub claim): its sub_claim_prefix, e.g.
    "repo:octo-org@123/octo-repo@456". DEPLOY.md, step 1, says how to find it. Empty means
    the plain "repo:owner/name".
  EOT
  type        = string
  default     = ""
  validation {
    condition     = var.github_subject_prefix == "" || startswith(var.github_subject_prefix, "repo:")
    error_message = "github_subject_prefix starts with repo:, e.g. repo:octo-org@123/octo-repo@456."
  }
}

variable "email_domain" {
  description = <<-EOT
    Domain the portal sends email from through Amazon SES (DEPLOY.md, step 6), e.g.
    your-domain.com. When it's web_domain or a name under it, its DKIM, SPF and DMARC
    records go into web_domain's zone by themselves. Leave empty to set up email later.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = var.email_domain == "" || can(regex("^([a-z0-9-]+\\.)+[a-z]{2,}$", var.email_domain))
    error_message = "email_domain is a bare domain in lower case, e.g. your-domain.com."
  }
}

variable "create_github_oidc_provider" {
  description = "Set false if this AWS account already has the GitHub Actions OIDC provider."
  type        = bool
  default     = true
}

variable "grafana_account_id" {
  description = <<-EOT
    Optional: lets Grafana Cloud read the portal's logs in place (DEPLOY.md, step 11).
    The Grafana account ID shown on the CloudWatch data source's Settings tab, under
    "How to create an IAM role for grafana to assume". Leave empty to skip.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = var.grafana_account_id == "" || can(regex("^[0-9]{12}$", var.grafana_account_id))
    error_message = "grafana_account_id is a 12-digit AWS account ID."
  }
}

variable "grafana_external_id" {
  description = "The External ID shown next to the Grafana account ID (step 11). Needed with grafana_account_id."
  type        = string
  default     = ""
}

variable "web_domain" {
  description = <<-EOT
    Optional: a domain you bought for the portal, e.g. zencommons.com (DEPLOY.md, step 9).
    Makes a Route 53 hosted zone for it (about $0.50 a month) and a free certificate for
    the domain and every name under it, and lets deploys add the portal's DNS record.
    Point the domain's nameservers at the zone's (output web_nameservers). Leave empty
    to skip.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = var.web_domain == "" || can(regex("^([a-z0-9-]+\\.)+[a-z]{2,}$", var.web_domain))
    error_message = "web_domain is a bare domain in lower case, e.g. zencommons.com."
  }
}

variable "document_storage" {
  description = <<-EOT
    Optional: "on" lets HOAs keep their documents with the portal (DEPLOY.md, step 15).
    Makes a private S3 bucket and a KMS key that encrypts it (the key is $1 a month,
    storage is billed by size), and lets the portal's functions read and add files there.
    Leave empty to skip.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "on"], var.document_storage)
    error_message = "document_storage is \"on\" or empty."
  }
}

variable "board_email_domain" {
  description = <<-EOT
    Optional: the name each association's board address is under, like
    board.zencommons.com (DEPLOY.md, step 19). Mail sent to any address there is kept
    for the portal to read, and handed to its tasks function, so set this only once the
    portal is deployed. It must be email_domain or a name under it, in web_domain's zone.
  EOT
  type        = string
  default     = ""
}

variable "codebuild" {
  description = <<-EOT
    Optional: "on" deploys from AWS CodeBuild instead of GitHub Actions (DEPLOY.md,
    step 7). Makes a connection to GitHub (finished once in the console), a CodeBuild
    project that runs the checks and scripts/deploy.sh, its role (the same permissions
    as GitHub's deploy role), its log group and the SSM parameter it reads the portal's
    settings from. Free for about 4 deploys a month, then about 11 cents a deploy.
    Leave empty to skip.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "on"], var.codebuild)
    error_message = "codebuild is \"on\" or empty."
  }
}

variable "codebuild_auto_deploy" {
  description = <<-EOT
    Optional, with codebuild: "on" starts a CodeBuild deploy on every push to main.
    Set it only once the GitHub connection is finished (DEPLOY.md, step 7); until then
    deploys are started by hand. Leave empty for that.
  EOT
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "on"], var.codebuild_auto_deploy)
    error_message = "codebuild_auto_deploy is \"on\" or empty."
  }
}
