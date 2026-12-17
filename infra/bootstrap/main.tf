# One-time setup, run by hand with your own AWS credentials (see DEPLOY.md):
# the Terraform state bucket, the container registry, the empty secret, the email
# identity, and the role GitHub Actions assumes to deploy. Everything else is in
# infra/app and is applied by the deploy workflow.

data "aws_caller_identity" "me" {}

locals {
  account   = data.aws_caller_identity.me.account_id
  fn_arns   = "arn:aws:lambda:${var.region}:${local.account}:function:${var.name}-*"
  role_arns = "arn:aws:iam::${local.account}:role/${var.name}-*"
  log_arns  = "arn:aws:logs:${var.region}:${local.account}:log-group:/aws/lambda/${var.name}-*"
}

# --- Terraform state for infra/app -----------------------------------------------
resource "aws_s3_bucket" "state" {
  bucket = "${var.name}-tfstate-${local.account}"
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }
}

# --- Container registry -------------------------------------------------------------
resource "aws_ecr_repository" "app" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE" # images are tagged with the git commit
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 5 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 5 }
      action       = { type = "expire" }
    }]
  })
}

# Lets the portal's Lambda functions pull the image.
resource "aws_ecr_repository_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "LambdaPull"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
      Condition = { StringLike = { "aws:sourceArn" = local.fn_arns } }
    }]
  })
}

# --- The app's one secret -------------------------------------------------------------
# Terraform creates it empty; you put the JSON value in yourself (DEPLOY.md, step 4),
# so no secret value ever passes through Terraform state or GitHub.
resource "aws_secretsmanager_secret" "app" {
  name                    = "${var.name}/production"
  description             = "Secrets for the HOA portal, as one JSON object."
  recovery_window_in_days = 7
}

# --- Email (Amazon SES) -----------------------------------------------------------------
resource "aws_sesv2_email_identity" "domain" {
  count          = var.email_domain == "" ? 0 : 1
  email_identity = var.email_domain
}

# --- GitHub Actions -> AWS, with no stored keys -----------------------------------------
resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_github_oidc_provider ? 1 : 0
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 0 : 1
  url   = "https://token.actions.githubusercontent.com"
}

locals {
  # What GitHub puts before ":ref:..." in the token's sub claim.
  github_subject = var.github_subject_prefix != "" ? var.github_subject_prefix : "repo:${var.github_repo}"

  oidc_arn = var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : data.aws_iam_openid_connect_provider.github[0].arn
}

resource "aws_iam_role" "deploy" {
  name = "github-actions-${var.name}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.oidc_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          # Only the main branch of this one repository can deploy.
          "token.actions.githubusercontent.com:sub" = "${local.github_subject}:ref:refs/heads/main"
        }
      }
    }]
  })
}

# The most the portal's own Lambda role can ever do. The deploy role may only create
# roles that carry this boundary, so a change to infra/app can't grant itself more.
resource "aws_iam_policy" "lambda_boundary" {
  name = "${var.name}-lambda-boundary"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${local.log_arns}:*"
      },
      {
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.app.arn
      },
      {
        Effect   = "Allow"
        Action   = ["ses:SendEmail", "ses:SendRawEmail"]
        Resource = "arn:aws:ses:${var.region}:${local.account}:*"
      },
      {
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = local.fn_arns
      },
      ], local.documents ? [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.documents[0].arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource = aws_kms_key.documents[0].arn
      },
      ] : [], local.board_email ? [
      {
        # Board mail SES received: read each message once, then delete it.
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.board_email[0].arn}/${local.board_email_prefix}*"
      },
    ] : [])
  })
}

# What a deploy may do, for both ways of deploying: GitHub Actions (aws_iam_role.deploy)
# and AWS CodeBuild (aws_iam_role.codebuild, below). One list, so they can't drift apart.
locals {
  deploy_statements = [
    {
      Sid      = "State"
      Effect   = "Allow"
      Action   = ["s3:ListBucket"]
      Resource = aws_s3_bucket.state.arn
    },
    {
      Sid      = "StateObjects"
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
      Resource = "${aws_s3_bucket.state.arn}/*"
    },
    {
      Sid      = "EcrLogin"
      Effect   = "Allow"
      Action   = "ecr:GetAuthorizationToken"
      Resource = "*"
    },
    {
      Sid    = "EcrPush"
      Effect = "Allow"
      Action = [
        "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
        "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage",
        "ecr:GetDownloadUrlForLayer", "ecr:DescribeRepositories", "ecr:DescribeImages",
        "ecr:GetRepositoryPolicy", "ecr:ListTagsForResource",
      ]
      Resource = aws_ecr_repository.app.arn
    },
    {
      Sid    = "Functions"
      Effect = "Allow"
      Action = [
        "lambda:CreateFunction", "lambda:DeleteFunction", "lambda:UpdateFunctionCode",
        "lambda:UpdateFunctionConfiguration", "lambda:AddPermission",
        "lambda:RemovePermission", "lambda:InvokeFunction", "lambda:TagResource",
        "lambda:UntagResource", "lambda:Get*", "lambda:List*",
        "lambda:PutFunctionConcurrency", "lambda:DeleteFunctionConcurrency",
      ]
      Resource = local.fn_arns
    },
    {
      Sid      = "AppRoles"
      Effect   = "Allow"
      Action   = ["iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy"]
      Resource = local.role_arns
      Condition = {
        StringEquals = { "iam:PermissionsBoundary" = aws_iam_policy.lambda_boundary.arn }
      }
    },
    {
      Sid    = "AppRolesManage"
      Effect = "Allow"
      Action = [
        "iam:GetRole", "iam:DeleteRole", "iam:UpdateRole", "iam:TagRole", "iam:UntagRole",
        "iam:GetRolePolicy", "iam:DeleteRolePolicy", "iam:DetachRolePolicy",
        "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
        "iam:ListInstanceProfilesForRole", "iam:UpdateAssumeRolePolicy",
      ]
      Resource = local.role_arns
    },
    {
      Sid       = "PassAppRoles"
      Effect    = "Allow"
      Action    = "iam:PassRole"
      Resource  = local.role_arns
      Condition = { StringEquals = { "iam:PassedToService" = "lambda.amazonaws.com" } }
    },
    {
      Sid      = "KeepTheBoundary"
      Effect   = "Deny"
      Action   = ["iam:DeleteRolePermissionsBoundary", "iam:PutRolePermissionsBoundary"]
      Resource = "*"
    },
    {
      Sid      = "ReadBoundary"
      Effect   = "Allow"
      Action   = ["iam:GetPolicy", "iam:GetPolicyVersion"]
      Resource = aws_iam_policy.lambda_boundary.arn
    },
    {
      Sid      = "FindBoundary"
      Effect   = "Allow"
      Action   = "iam:ListPolicies"
      Resource = "*"
    },
    {
      Sid    = "Logs"
      Effect = "Allow"
      Action = [
        "logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy",
        "logs:DeleteRetentionPolicy", "logs:TagResource", "logs:UntagResource",
        "logs:ListTagsForResource", "logs:ListTagsLogGroup", "logs:TagLogGroup",
      ]
      Resource = [local.log_arns, "${local.log_arns}:*"]
    },
    {
      Sid      = "LogsDescribe"
      Effect   = "Allow"
      Action   = "logs:DescribeLogGroups"
      Resource = "*"
    },
    {
      Sid    = "Api"
      Effect = "Allow"
      Action = ["apigateway:GET", "apigateway:POST", "apigateway:PUT", "apigateway:PATCH", "apigateway:DELETE", "apigateway:TagResource", "apigateway:UntagResource"]
      Resource = [
        "arn:aws:apigateway:${var.region}::/apis",
        "arn:aws:apigateway:${var.region}::/apis/*",
        "arn:aws:apigateway:${var.region}::/domainnames",
        "arn:aws:apigateway:${var.region}::/domainnames/*",
        "arn:aws:apigateway:${var.region}::/tags/*",
      ]
    },
    {
      Sid    = "Schedule"
      Effect = "Allow"
      Action = [
        "events:PutRule", "events:DeleteRule", "events:DescribeRule", "events:PutTargets",
        "events:RemoveTargets", "events:ListTargetsByRule", "events:ListTagsForResource",
        "events:TagResource", "events:UntagResource",
      ]
      Resource = "arn:aws:events:${var.region}:${local.account}:rule/${var.name}-*"
    },
    {
      Sid      = "ReadSecretMetadata"
      Effect   = "Allow"
      Action   = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy"]
      Resource = aws_secretsmanager_secret.app.arn
    },
    {
      Sid      = "CustomDomainCertificate"
      Effect   = "Allow"
      Action   = ["acm:DescribeCertificate", "acm:ListCertificates", "acm:ListTagsForCertificate"]
      Resource = "*"
      }, {
      # scripts/deploy-route.sh: which of GitHub Actions and CodeBuild deploys a merge.
      Sid      = "DeployRoute"
      Effect   = "Allow"
      Action   = "ssm:GetParameter"
      Resource = "arn:aws:ssm:${var.region}:${local.account}:parameter/${var.name}/deploy-with"
    },
  ]
}

resource "aws_iam_role_policy" "deploy" {
  name = "deploy"
  role = aws_iam_role.deploy.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.deploy_statements
  })
}

# --- Optional: the portal's own domain (DEPLOY.md, step 9) ----------------------------
# A hosted zone for a domain bought elsewhere, and one free certificate for the domain
# and every name under it (huntersrun.zencommons.com, and later other communities).
# The certificate is checked through a DNS record in the zone, so it's issued only once
# the registrar's nameservers point here; until then it waits (for up to 72 hours).
# Deploys add the portal's own record (infra/app, custom_domain).
resource "aws_route53_zone" "web" {
  count = var.web_domain == "" ? 0 : 1
  name  = var.web_domain
}

resource "aws_acm_certificate" "web" {
  count                     = var.web_domain == "" ? 0 : 1
  domain_name               = var.web_domain
  subject_alternative_names = ["*.${var.web_domain}"]
  validation_method         = "DNS"
  lifecycle {
    create_before_destroy = true
  }
}

# Lets deploys add the portal's own record (infra/app), in this one zone and no other.
# Used only with web_domain (both deploy roles' web-domain policies have count).
locals {
  deploy_web_domain_statements = [
    {
      Sid    = "Records"
      Effect = "Allow"
      Action = [
        "route53:GetHostedZone", "route53:ListResourceRecordSets",
        "route53:ChangeResourceRecordSets", "route53:ListTagsForResource",
      ]
      Resource = one(aws_route53_zone.web[*].arn)
    },
    {
      Sid      = "Lookup"
      Effect   = "Allow"
      Action   = ["route53:ListHostedZones", "route53:ListHostedZonesByName", "route53:GetChange"]
      Resource = "*"
    },
  ]
}

resource "aws_iam_role_policy" "deploy_web_domain" {
  count = var.web_domain == "" ? 0 : 1
  name  = "deploy-web-domain"
  role  = aws_iam_role.deploy.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.deploy_web_domain_statements
  })
}

# The domain and its wildcard are checked with the same record.
locals {
  web_check = var.web_domain == "" ? null : one([
    for o in aws_acm_certificate.web[0].domain_validation_options : o if o.domain_name == var.web_domain
  ])
}

resource "aws_route53_record" "web_validation" {
  count           = var.web_domain == "" ? 0 : 1
  zone_id         = aws_route53_zone.web[0].zone_id
  name            = local.web_check.resource_record_name
  type            = local.web_check.resource_record_type
  records         = [local.web_check.resource_record_value]
  ttl             = 300
  allow_overwrite = true
}

# --- Optional: email from the portal's own domain, its DNS in that zone (DEPLOY.md, step 6)
# When email_domain is web_domain or a name under it, the records SES needs go straight
# into the zone above, so nothing is copied by hand: three DKIM records (they sign each
# email as the domain's), a "mail." subdomain as the envelope sender with its MX and SPF
# records (so SPF lines up with the domain too), and a DMARC record that only asks
# mail servers to report, never to reject. None of these costs anything.
locals {
  email_in_zone = var.email_domain != "" && var.web_domain != "" && (
    var.email_domain == var.web_domain || endswith(var.email_domain, ".${var.web_domain}")
  )
  mail_from = "mail.${var.email_domain}"
}

resource "aws_route53_record" "ses_dkim" {
  count   = local.email_in_zone ? 3 : 0
  zone_id = aws_route53_zone.web[0].zone_id
  name    = "${aws_sesv2_email_identity.domain[0].dkim_signing_attributes[0].tokens[count.index]}._domainkey.${var.email_domain}"
  type    = "CNAME"
  records = ["${aws_sesv2_email_identity.domain[0].dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"]
  ttl     = 1800
}

resource "aws_sesv2_email_identity_mail_from_attributes" "domain" {
  count            = local.email_in_zone ? 1 : 0
  email_identity   = aws_sesv2_email_identity.domain[0].email_identity
  mail_from_domain = local.mail_from
  # Until the MX record below is seen, SES keeps using its own envelope sender.
  behavior_on_mx_failure = "USE_DEFAULT_VALUE"
}

resource "aws_route53_record" "ses_mail_from_mx" {
  count   = local.email_in_zone ? 1 : 0
  zone_id = aws_route53_zone.web[0].zone_id
  name    = local.mail_from
  type    = "MX"
  records = ["10 feedback-smtp.${var.region}.amazonses.com"]
  ttl     = 1800
}

resource "aws_route53_record" "ses_mail_from_spf" {
  count   = local.email_in_zone ? 1 : 0
  zone_id = aws_route53_zone.web[0].zone_id
  name    = local.mail_from
  type    = "TXT"
  records = ["v=spf1 include:amazonses.com ~all"]
  ttl     = 1800
}

resource "aws_route53_record" "dmarc" {
  count   = local.email_in_zone ? 1 : 0
  zone_id = aws_route53_zone.web[0].zone_id
  name    = "_dmarc.${var.email_domain}"
  type    = "TXT"
  records = ["v=DMARC1; p=none;"]
  ttl     = 1800
}

# --- Optional: Grafana Cloud reads the logs in place (DEPLOY.md, step 11) ----------
# A role Grafana Cloud's CloudWatch data source assumes ("Grafana Assume Role"). It can
# only read the portal's own Lambda log groups; nothing is copied out of AWS, and no
# access keys are stored in Grafana. The external ID ties the trust to one Grafana stack.
locals {
  grafana = var.grafana_account_id != "" && var.grafana_external_id != ""
}

resource "aws_iam_role" "grafana_logs" {
  count = local.grafana ? 1 : 0
  name  = "${var.name}-grafana-logs"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${var.grafana_account_id}:root" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "sts:ExternalId" = var.grafana_external_id } }
    }]
  })
}

resource "aws_iam_role_policy" "grafana_logs" {
  count = local.grafana ? 1 : 0
  name  = "read-portal-logs"
  role  = aws_iam_role.grafana_logs[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadPortalLogs"
        Effect = "Allow"
        Action = [
          "logs:GetLogGroupFields", "logs:StartQuery", "logs:GetLogEvents",
          "logs:FilterLogEvents",
        ]
        Resource = [local.log_arns, "${local.log_arns}:*"]
      },
      {
        # These don't take a resource; queries can only be started on the groups above.
        Sid      = "ListAndFetch"
        Effect   = "Allow"
        Action   = ["logs:DescribeLogGroups", "logs:StopQuery", "logs:GetQueryResults", "ec2:DescribeRegions"]
        Resource = "*"
      },
    ]
  })
}

# --- Optional: documents kept with the portal (DEPLOY.md, step 15) -------------------
# For HOAs with nowhere to keep their files. One private bucket; every object is
# encrypted with this account's own KMS key (an S3 Bucket Key keeps the key's request
# count, and so its cost, low). Versioning keeps an earlier copy if a file is ever
# overwritten. The portal never deletes here, so its functions get no delete permission.
locals {
  documents = var.document_storage == "on"
}

resource "aws_kms_key" "documents" {
  count                   = local.documents ? 1 : 0
  description             = "${var.name}: documents HOAs keep with the portal"
  deletion_window_in_days = 30
}

resource "aws_kms_alias" "documents" {
  count         = local.documents ? 1 : 0
  name          = "alias/${var.name}-documents"
  target_key_id = aws_kms_key.documents[0].key_id
}

resource "aws_s3_bucket" "documents" {
  count  = local.documents ? 1 : 0
  bucket = "${var.name}-documents-${local.account}"
}

resource "aws_s3_bucket_public_access_block" "documents" {
  count                   = local.documents ? 1 : 0
  bucket                  = aws_s3_bucket.documents[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "documents" {
  count  = local.documents ? 1 : 0
  bucket = aws_s3_bucket.documents[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "documents" {
  count  = local.documents ? 1 : 0
  bucket = aws_s3_bucket.documents[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  count  = local.documents ? 1 : 0
  bucket = aws_s3_bucket.documents[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.documents[0].arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_policy" "documents" {
  count  = local.documents ? 1 : 0
  bucket = aws_s3_bucket.documents[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TlsOnly"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.documents[0].arn, "${aws_s3_bucket.documents[0].arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  depends_on = [aws_s3_bucket_public_access_block.documents]
}


# --- Optional: each association's own board address (DEPLOY.md, step 19) ------------
# Every association gets an address like birch-grove@board.zencommons.com, made from its
# name in the portal's web address. SES receives mail for every address under
# board_email_domain, keeps each message in a private bucket and hands the tasks function
# a note of who it was sent to; the portal reads the message, files it with each
# association it was addressed to (if the sender checks out) and deletes it. The bucket
# also deletes anything left after a few days. Only one SES rule set can be active in a
# region: this one becomes it.
locals {
  board_email        = var.board_email_domain != ""
  board_email_prefix = "mail/"
  board_email_rule   = "${var.name}-board-email"
  board_email_rule_arn = (
    "arn:aws:ses:${var.region}:${local.account}:receipt-rule-set/${var.name}:receipt-rule/${local.board_email_rule}"
  )
  board_email_in_zone = local.board_email && local.email_in_zone && (
    var.board_email_domain == var.email_domain || endswith(var.board_email_domain, ".${var.email_domain}")
  )
}

resource "aws_s3_bucket" "board_email" {
  count  = local.board_email ? 1 : 0
  bucket = "${var.name}-board-email-${local.account}"
}

resource "aws_s3_bucket_public_access_block" "board_email" {
  count                   = local.board_email ? 1 : 0
  bucket                  = aws_s3_bucket.board_email[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "board_email" {
  count  = local.board_email ? 1 : 0
  bucket = aws_s3_bucket.board_email[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "board_email" {
  count  = local.board_email ? 1 : 0
  bucket = aws_s3_bucket.board_email[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "board_email" {
  count  = local.board_email ? 1 : 0
  bucket = aws_s3_bucket.board_email[0].id
  rule {
    id     = "delete-unread-mail"
    status = "Enabled"
    filter {}
    expiration {
      days = 7
    }
  }
}

resource "aws_s3_bucket_policy" "board_email" {
  count  = local.board_email ? 1 : 0
  bucket = aws_s3_bucket.board_email[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TlsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.board_email[0].arn, "${aws_s3_bucket.board_email[0].arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "SesKeepsMail"
        Effect    = "Allow"
        Principal = { Service = "ses.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.board_email[0].arn}/${local.board_email_prefix}*"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.account }
          ArnLike      = { "aws:SourceArn" = local.board_email_rule_arn }
        }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.board_email]
}

# SES may start the tasks function (made by the first deploy), from this rule only.
resource "aws_lambda_permission" "board_email" {
  count          = local.board_email ? 1 : 0
  statement_id   = "board-email-from-ses"
  action         = "lambda:InvokeFunction"
  function_name  = "${var.name}-tasks"
  principal      = "ses.amazonaws.com"
  source_account = local.account
  source_arn     = local.board_email_rule_arn
}

resource "aws_route53_record" "board_email_mx" {
  count   = local.board_email ? 1 : 0
  zone_id = one(aws_route53_zone.web[*].zone_id) # the precondition says why it's missing
  name    = var.board_email_domain
  type    = "MX"
  records = ["10 inbound-smtp.${var.region}.amazonaws.com"]
  ttl     = 1800
  lifecycle {
    precondition {
      condition     = local.board_email_in_zone
      error_message = "board_email_domain must be email_domain or a name under it, and email_domain must be in web_domain's zone."
    }
  }
}

resource "aws_ses_receipt_rule_set" "main" {
  count         = local.board_email ? 1 : 0
  rule_set_name = var.name
}

resource "aws_ses_active_receipt_rule_set" "main" {
  count         = local.board_email ? 1 : 0
  rule_set_name = aws_ses_receipt_rule_set.main[0].rule_set_name
}

resource "aws_ses_receipt_rule" "board_email" {
  count         = local.board_email ? 1 : 0
  name          = local.board_email_rule
  rule_set_name = aws_ses_receipt_rule_set.main[0].rule_set_name
  recipients    = [var.board_email_domain] # every address under it
  enabled       = true
  scan_enabled  = true # spam and virus verdicts for the portal to act on
  tls_policy    = "Optional"

  s3_action {
    bucket_name       = aws_s3_bucket.board_email[0].id
    object_key_prefix = local.board_email_prefix
    position          = 1
  }

  lambda_action {
    function_arn    = "arn:aws:lambda:${var.region}:${local.account}:function:${var.name}-tasks"
    invocation_type = "Event"
    position        = 2
  }

  depends_on = [aws_s3_bucket_policy.board_email, aws_lambda_permission.board_email]
}

# --- Optional: deploy from AWS CodeBuild instead of GitHub Actions (DEPLOY.md, step 7) ---
# A CodeBuild project that runs infra/codebuild/buildspec.yml: the same checks and the same
# scripts/deploy.sh as GitHub Actions, with a role that may do exactly what GitHub's deploy
# role may (local.deploy_statements). It reads the code through a GitHub connection, which
# is finished once by hand in the console (AWS can't approve the GitHub side by itself),
# and the portal's settings from one SSM parameter instead of GitHub's variables.
locals {
  codebuild        = var.codebuild == "on"
  codebuild_name   = "${var.name}-deploy"
  codebuild_logs   = "/aws/codebuild/${local.codebuild_name}"
  codebuild_params = "arn:aws:ssm:${var.region}:${local.account}:parameter/${var.name}/deploy-settings"
}

resource "aws_codeconnections_connection" "github" {
  count         = local.codebuild ? 1 : 0
  name          = "${var.name}-github"
  provider_type = "GitHub"
}

# The portal's settings, under their GitHub variable names. scripts/deploy-settings.sh
# writes it; Terraform only creates it, and leaves its value alone after that.
resource "aws_ssm_parameter" "deploy_settings" {
  count       = local.codebuild ? 1 : 0
  name        = "/${var.name}/deploy-settings"
  description = "The portal's settings for CodeBuild deploys (scripts/deploy-settings.sh). Not secret."
  type        = "String"
  value       = "{}"
  lifecycle {
    ignore_changes = [value]
  }
}

# Which way merges deploy: "github" or "codebuild" (scripts/deploy-route.sh). Both deploys
# read it, so exactly one of them deploys each merge. Starts at github, so nothing changes
# until it's switched (scripts/deploy-settings.sh deploy-with); Terraform leaves it alone.
resource "aws_ssm_parameter" "deploy_with" {
  count       = local.codebuild ? 1 : 0
  name        = "/${var.name}/deploy-with"
  description = "Which way merges to main deploy: github or codebuild (scripts/deploy-settings.sh deploy-with)."
  type        = "String"
  value       = "github"
  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_cloudwatch_log_group" "codebuild" {
  count             = local.codebuild ? 1 : 0
  name              = local.codebuild_logs
  retention_in_days = 30
}

# Named outside role/${var.name}-*, the roles deploys may create and change, so a deploy
# can never change its own permissions.
resource "aws_iam_role" "codebuild" {
  count = local.codebuild ? 1 : 0
  name  = "codebuild-${var.name}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "codebuild.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account }
        ArnLike = {
          "aws:SourceArn" = "arn:aws:codebuild:${var.region}:${local.account}:project/${local.codebuild_name}"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "codebuild_deploy" {
  count = local.codebuild ? 1 : 0
  name  = "deploy"
  role  = aws_iam_role.codebuild[0].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.deploy_statements
  })
}

resource "aws_iam_role_policy" "codebuild_web_domain" {
  count = local.codebuild && var.web_domain != "" ? 1 : 0
  name  = "deploy-web-domain"
  role  = aws_iam_role.codebuild[0].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.deploy_web_domain_statements
  })
}

# What CodeBuild itself needs, beyond what a deploy does.
resource "aws_iam_role_policy" "codebuild_build" {
  count = local.codebuild ? 1 : 0
  name  = "build"
  role  = aws_iam_role.codebuild[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "BuildLog"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:${var.region}:${local.account}:log-group:${local.codebuild_logs}:*"
      },
      {
        Sid    = "ReadTheCode"
        Effect = "Allow"
        Action = [
          "codeconnections:GetConnection", "codeconnections:GetConnectionToken",
          "codeconnections:UseConnection",
        ]
        Resource = aws_codeconnections_connection.github[0].arn
      },
      {
        Sid      = "ReadSettings"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = local.codebuild_params
      },
      {
        # scripts/deploy.sh waits for an earlier deploy still running.
        Sid      = "OneDeployAtATime"
        Effect   = "Allow"
        Action   = ["codebuild:ListBuildsForProject", "codebuild:BatchGetBuilds"]
        Resource = "arn:aws:codebuild:${var.region}:${local.account}:project/${local.codebuild_name}"
      },
    ]
  })
}

resource "aws_codebuild_project" "deploy" {
  count         = local.codebuild ? 1 : 0
  name          = local.codebuild_name
  description   = "Checks and deploys the portal (infra/codebuild/buildspec.yml)."
  service_role  = aws_iam_role.codebuild[0].arn
  build_timeout = 60 # minutes

  source {
    type            = "GITHUB"
    location        = "https://github.com/${var.github_repo}.git"
    git_clone_depth = 1
    buildspec       = "infra/codebuild/buildspec.yml"
    auth {
      type     = "CODECONNECTIONS"
      resource = aws_codeconnections_connection.github[0].arn
    }
  }
  source_version = "main"

  environment {
    # 2 vCPUs and 3 GB: the size CodeBuild's free 100 minutes a month are for.
    compute_type    = "BUILD_GENERAL1_SMALL"
    image           = "aws/codebuild/standard:8.0"
    type            = "LINUX_CONTAINER"
    privileged_mode = true # to build the Lambda image with Docker
    # CodeBuild sets AWS_REGION itself, to the project's region (var.region).
    environment_variable {
      name  = "TF_STATE_BUCKET"
      value = aws_s3_bucket.state.bucket
    }
    environment_variable {
      name  = "DEPLOY_SETTINGS_PARAMETER"
      value = aws_ssm_parameter.deploy_settings[0].name
    }
  }

  artifacts {
    type = "NO_ARTIFACTS"
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.codebuild[0].name
    }
  }

  # The role's permissions must be in place before the first build.
  depends_on = [aws_iam_role_policy.codebuild_deploy, aws_iam_role_policy.codebuild_build]
}

# Starts a deploy on every push to main. Only once the connection is finished: until
# then GitHub can't tell CodeBuild about pushes.
resource "aws_codebuild_webhook" "deploy" {
  count        = local.codebuild && var.codebuild_auto_deploy == "on" ? 1 : 0
  project_name = aws_codebuild_project.deploy[0].name
  build_type   = "BUILD"
  filter_group {
    filter {
      type    = "EVENT"
      pattern = "PUSH"
    }
    filter {
      type    = "HEAD_REF"
      pattern = "^refs/heads/main$"
    }
  }
}

# Lets the Grafana role (step 11) read the deploy log too.
resource "aws_iam_role_policy" "grafana_codebuild_logs" {
  count = local.grafana && local.codebuild ? 1 : 0
  name  = "read-deploy-logs"
  role  = aws_iam_role.grafana_logs[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "ReadDeployLogs"
      Effect = "Allow"
      Action = [
        "logs:GetLogGroupFields", "logs:StartQuery", "logs:GetLogEvents",
        "logs:FilterLogEvents",
      ]
      Resource = [
        "arn:aws:logs:${var.region}:${local.account}:log-group:${local.codebuild_logs}",
        "arn:aws:logs:${var.region}:${local.account}:log-group:${local.codebuild_logs}:*",
      ]
    }]
  })
}
