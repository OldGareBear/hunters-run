output "github_variables" {
  description = "Set these as GitHub repository variables (DEPLOY.md, step 5)."
  value = { for k, v in {
    AWS_REGION           = var.region
    AWS_DEPLOY_ROLE_ARN  = aws_iam_role.deploy.arn
    TF_STATE_BUCKET      = aws_s3_bucket.state.bucket
    DOCUMENT_BUCKET      = local.documents ? aws_s3_bucket.documents[0].bucket : ""
    DOCUMENT_KMS_KEY_ARN = local.documents ? aws_kms_key.documents[0].arn : ""
    BOARD_EMAIL_DOMAIN   = var.board_email_domain
    BOARD_EMAIL_BUCKET   = local.board_email ? aws_s3_bucket.board_email[0].bucket : ""
  } : k => v if v != "" }
}

output "secret_name" {
  value = aws_secretsmanager_secret.app.name
}

output "ses_dkim_records" {
  description = "The three CNAME records SES needs. With email_domain in web_domain's zone they're already there; otherwise add them at your DNS host."
  value = var.email_domain == "" ? [] : [
    for t in aws_sesv2_email_identity.domain[0].dkim_signing_attributes[0].tokens :
    { type = "CNAME", name = "${t}._domainkey.${var.email_domain}", value = "${t}.dkim.amazonses.com" }
  ]
}

output "grafana_logs_role_arn" {
  description = "Paste into the CloudWatch data source's Assume Role ARN field (DEPLOY.md, step 11)."
  value       = local.grafana ? aws_iam_role.grafana_logs[0].arn : ""
}

output "web_nameservers" {
  description = "Set these as the domain's nameservers at the registrar (DEPLOY.md, step 9)."
  value       = var.web_domain == "" ? "" : join("\n", sort(aws_route53_zone.web[0].name_servers))
}

output "codebuild" {
  description = "Where to finish and start CodeBuild deploys (DEPLOY.md, step 7)."
  value = local.codebuild ? {
    connection = "https://console.aws.amazon.com/codesuite/settings/connections?region=${var.region}"
    project    = "https://console.aws.amazon.com/codesuite/codebuild/projects/${local.codebuild_name}?region=${var.region}"
    status     = aws_codeconnections_connection.github[0].connection_status
  } : null
}
