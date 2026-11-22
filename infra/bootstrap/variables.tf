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
  description = "Domain the portal sends email from (its DNS must be yours). Leave empty to set up email later."
  type        = string
  default     = ""
}

variable "create_github_oidc_provider" {
  description = "Set false if this AWS account already has the GitHub Actions OIDC provider."
  type        = bool
  default     = true
}
