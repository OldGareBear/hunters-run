# Deploying to AWS

This sets the portal up on AWS for a few dozen people at close to no cost. Once it's set up, every merge to `main` deploys automatically.

## What runs where

| Piece | Service | Cost for ~25 people |
|---|---|---|
| Web app | AWS Lambda (container image) behind an API Gateway HTTP API | $0 (Lambda's always-free tier: 1M requests and 400,000 GB-seconds a month) |
| Background work (email, Dropbox checks, migrations) | A second Lambda, run hourly by EventBridge and on demand by the web app | $0 |
| Database | [Neon](https://neon.com) Postgres, free plan | $0 |
| Documents | The board's Dropbox folder (read-only unless step 13 lets the portal add files) | $0 |
| Secrets | One AWS Secrets Manager secret | $0.40 a month |
| Email | The HOA's free Gmail account, over SMTP | $0 (Gmail allows about 500 recipients a day) |
| Container images | ECR (keeps the last 5) | a few cents |
| Deploys | GitHub Actions, or AWS CodeBuild in your own AWS account (step 7) | $0 on GitHub; on CodeBuild, about 4 deploys a month free, then about 11 cents each |
| Logs | CloudWatch, kept 30 days | about $0 |
| Chatbot | Anthropic API, prepaid credits | capped by the portal's monthly budget (default $5) |

**Total: about $0.50 a month for AWS, plus whatever the chatbot uses, which can't pass the budget you set.** API Gateway is free for the first 12 months and about a cent a month after that at this size. No domain is needed.

There's no VPC and no NAT gateway (a NAT gateway alone would be about $32 a month). The functions reach Neon, Dropbox, Anthropic and Gmail (`smtp.gmail.com`, port 587) over the internet with TLS.

### Email without a domain

The portal sends its email (invitations, password resets, questions to management, announcements) from a free Gmail account the HOA creates for it, such as `yourhoa@gmail.com`, using an app password. People see that address as the sender, and replies go to it. Gmail lets an account send to about 500 recipients a day. That's plenty here: an announcement to every household is one email per recipient, so even 150 homes leaves room for the day's other email. Anything Gmail refuses is retried hourly, up to five times. If the HOA ever gets its own domain, it can switch to Amazon SES ([step 6](#6-optional-send-through-amazon-ses-with-your-own-domain)).

### Why Neon and not Supabase

Both have free Postgres with pgvector. Neon fits Lambda better:

- **Neon free plan:** **1 GB storage per project**, 100 compute-hours a month, 5 GB of data transfer a month, pgvector and connection pooling included, no card needed. The database sleeps after 5 minutes idle and wakes in under a second on the next request. It is never paused for inactivity.
- **Supabase free plan:** 500 MB, and the project is **paused after a week without activity** and must be restored by hand, which is a real risk for a portal people use a few times a month. No backups on the free plan.

What Neon's limits mean here: the portal's data (accounts, bookings and the text of a few hundred documents) is well under 1 GB. Compute is billed only while the database is awake. The hourly background check wakes it 24 times a day for about 5 minutes each, which is about 15 compute-hours a month at the smallest size, leaving plenty for real use. If a limit were ever hit, Neon suspends the database until the next month (it doesn't charge you), so watch the usage page in Neon's console for the first month. The paid plan, if ever needed, is pay-as-you-go at roughly $0.11 per compute-hour.

### The chatbot and its limits

The chatbot uses Claude through the Anthropic API with a **separate API key on prepaid credits**, not your personal Claude account. Usage is limited three ways:

1. **Per person:** 20 questions a day (`CHAT_DAILY_LIMIT_PER_USER`). After that the assistant points them to management until the next day. Deleting a conversation doesn't reset the count.
2. **Portal-wide:** a monthly budget of $5 (`CHAT_MONTHLY_BUDGET_USD`). The portal records the tokens of every answer and pauses the assistant for everyone when the month's estimated spend reaches the budget. People see a friendly message with a link to send their question to management instead. It comes back on the 1st. Admins see the month's spend under the chat box.
3. **The hard backstop, in the Anthropic Console:** prepaid credits with auto-reload off, and a spend limit on the workspace (step 3). Even if the portal's own count were wrong, Anthropic stops at that limit.

Each answer uses Claude Haiku 5.5 (`claude-haiku-5-5`, $0.10 per million input tokens and $0.50 per million output tokens), with extended thinking off and at most 2,000 output tokens (answers aim for about 150 words; the room is for the citations, which count as output). A typical question sends about 6,000 tokens of handbook text, so it costs about a tenth of a cent. $5 covers roughly 5,000 questions a month. To change any of these, edit the defaults in `infra/app/variables.tf` (or set `TF_VAR_...` in the deploy workflow) and merge. The portal knows Claude Haiku 5.5, Sonnet 5.5 ($2 / $10 per million tokens) and Opus 5.5 ($4 / $20): switching `anthropic_model` to one of them also switches the prices the budget counts with and the way thinking is turned off, which differs between them. For any other model, also set `chat_price_input_per_mtok` and `chat_price_output_per_mtok`, or the functions refuse to start rather than count the wrong spend. Opus 5.5 can't switch thinking off, so its answers also pay for thinking tokens: the portal runs it at low effort with room for 4,000 output tokens, which makes an answer cost a few cents rather than a tenth of one.

**Search** finds the passages to send with each question in two ways and combines them. First Hunter rewrites the question into search terms, adding the words the documents are likely to use ("Can I put up a fence?" also looks for enclosure, architectural review and approval); that's one small model call per question, about $0.0001, counted in the monthly budget but not in anyone's daily questions. Then Postgres full-text search runs on both the question and the rewrite, and, once you add a Voyage key (step 12), so does a search by meaning with Voyage embeddings. The results are merged by rank, with rules and governing documents ranked a little higher than minutes or newsletters that mention the same thing. Without a Voyage key, or whenever Voyage is down, it's the word searches alone.

## What you need first

- An AWS account you can sign in to as an administrator, with the [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) set up (`aws sts get-caller-identity` should work).
- AWS CloudShell (in the AWS console) for the Terraform steps. `scripts/bootstrap.sh` downloads [Terraform](https://developer.hashicorp.com/terraform/install) there when it's missing; elsewhere, install Terraform 1.10 or newer.
- The [GitHub CLI](https://cli.github.com) signed in with access to this repository (or you can set the variables on github.com).
- A free Gmail account for the HOA (step 4 says how to set it up). No domain is needed.
- Python 3.12 and this repository cloned, for the one-time commands in steps 4 and 8.
- The Dropbox folder and Dropbox app from the README's **Documents (Dropbox)** section, and the refresh token from `python -m app.cli dropbox-auth`.

Pick one AWS region and use it everywhere. The examples use `us-east-1`.

## Steps

### 1. Set up AWS (once)

This creates the pieces the automatic deploys need: a bucket for Terraform's state, the container registry, the empty secret, and a role that GitHub Actions can use without any stored AWS keys. The role can only be used by workflows running on this repository's `main` branch.

Open AWS CloudShell from the AWS console (the `>_` icon at the top) and paste this, with your repository in place of `OWNER/REPO`:

```
cd ~/hunters-run 2>/dev/null || { git clone https://github.com/OWNER/REPO.git ~/hunters-run && cd ~/hunters-run; }
git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply
```

`scripts/bootstrap.sh` does the rest by itself, and the later steps that change these pieces (5, 6, 7 and 11) run it the same way, so each one works from a new CloudShell session:

- It downloads Terraform if CloudShell doesn't have it, runs `terraform init`, and keeps Terraform's plugins in `/tmp`, because the CloudShell home folder holds only 1 GB.
- It finds the repository from the clone and asks GitHub whether it uses the **immutable OIDC subject** (owner and repository ids in GitHub's token). If it does, the deploy role trusts that subject. Without it, the first deploy fails with "Not authorized to perform sts:AssumeRoleWithWebIdentity".
- It uses GitHub's OIDC provider if the AWS account already has one from another project.
- It shows the plan and changes nothing until you type **yes**. If the plan would change or remove something that exists, it says so first.

It remembers its settings in `infra/bootstrap/settings.auto.tfvars.json`, next to the `terraform.tfstate` file Terraform writes there, so a later step passes only what it adds. Git ignores both files. Keep a copy of `terraform.tfstate` somewhere safe too (in CloudShell, **Actions** → **Download file**, `hunters-run/infra/bootstrap/terraform.tfstate`): it isn't secret, but it's needed to change or remove these pieces later, and CloudShell deletes a home folder that goes unused for 120 days. Each CloudShell region has its own home folder, so open CloudShell in the same region every time you run the script (any region works; the portal's region is one of the script's settings).

- If the script says it couldn't read the OIDC subject from GitHub (for example, a private repository), run `gh api repos/OWNER/REPO/actions/oidc/customization/sub` where the GitHub CLI is signed in. If that shows `"use_immutable_subject": true`, add its `sub_claim_prefix`: `./scripts/bootstrap.sh apply github_subject_prefix='repo:octo-org@123/octo-repo@456'`.
- For another region, add `region=your-region` the first time. Outside CloudShell, the script needs the AWS CLI signed in to the account and Python 3.
- Set up AWS before this script existed? Run `./scripts/bootstrap.sh plan` once with the settings you used then (for example `email_domain=…` or `grafana_account_id=… grafana_external_id=…`). The plan should say there's nothing to change; if it would change or remove something, a setting is still missing.

### 2. Create the database on Neon

1. Sign up at [neon.com](https://neon.com) and create a project. Choose the AWS region closest to the one you picked (for `us-east-1`, AWS US East N. Virginia) and Postgres 17.
2. In the project's compute settings, set autoscaling to **0.25–0.5 CU**. That's plenty for this portal and makes the free compute-hours last.
3. Under **Connect**, turn **Connection pooling off** and copy the connection string. The portal opens a short connection for each request and closes it, so the database can go back to sleep between visits.
4. Change its start from `postgresql://` to `postgresql+psycopg://` and make sure it ends with `?sslmode=require`. It should look like:
   `postgresql+psycopg://neondb_owner:PASSWORD@ep-example-123456.us-east-1.aws.neon.tech/neondb?sslmode=require`

### 3. Set up the Anthropic API key with a hard limit

1. Sign in at [console.anthropic.com](https://console.anthropic.com). This is separate from a claude.ai Pro subscription and doesn't use it.
2. Create a workspace for the portal (Settings → Workspaces), and set its **spend limit** to the most you're willing to spend in a month, for example $10.
3. Under Billing, buy a small amount of prepaid credit (for example $10) and leave **auto-reload off**. When the credit runs out, the API simply stops answering and the portal tells people to ask management.
4. Create an API key in that workspace. You'll paste it into the secret in the next step.

### 4. Fill in the secret

First, the Gmail account the portal sends from:

1. Create a new Gmail account for the HOA at [accounts.google.com](https://accounts.google.com/signup), for example `yourhoa@gmail.com`. Use it only for the portal, and give a board member the recovery phone.
2. Turn on **2-Step Verification** for it (Google Account → Security). App passwords need it.
3. Create an **app password** (Google Account → Security → 2-Step Verification → App passwords, or search the account settings for "App passwords"). Name it "HOA portal". Google shows a 16-letter password once; copy it. It only lets the portal send and read mail, can't change the account, and you can revoke it there at any time.

Then create the secret file, outside the repository. In AWS CloudShell, paste this. It writes `~/hoa-secret.json`, readable only by you, with a random `SECRET_KEY` already filled in and a placeholder for everything else (it won't overwrite a file that's already there):

```
if [ -e ~/hoa-secret.json ]; then echo "You already have ~/hoa-secret.json; open it with: nano ~/hoa-secret.json"; else
umask 077
cat > ~/hoa-secret.json <<EOF
{
  "SECRET_KEY": "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')",
  "DATABASE_URL": "PASTE_NEON_CONNECTION_STRING",
  "ANTHROPIC_API_KEY": "PASTE_ANTHROPIC_KEY",
  "SMTP_USERNAME": "PASTE_HOA_GMAIL_ADDRESS",
  "SMTP_PASSWORD": "PASTE_16_LETTER_APP_PASSWORD",
  "DROPBOX_APP_KEY": "PASTE_DROPBOX_APP_KEY",
  "DROPBOX_APP_SECRET": "PASTE_DROPBOX_APP_SECRET",
  "DROPBOX_REFRESH_TOKEN": "PASTE_DROPBOX_REFRESH_TOKEN",
  "DROPBOX_NAMESPACE_ID": ""
}
EOF
echo "Created ~/hoa-secret.json"
fi
```

Open it with `nano ~/hoa-secret.json` and replace each `PASTE_…` value, keeping the quotes:

- `DATABASE_URL`: the Neon connection string from step 2 (`postgresql+psycopg://…?sslmode=require`).
- `ANTHROPIC_API_KEY`: the key from step 3.
- `SMTP_USERNAME` and `SMTP_PASSWORD`: the HOA's Gmail address and its 16-letter app password from above, without spaces.
- `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET` and `DROPBOX_REFRESH_TOKEN`: from the Dropbox app; README.md, Documents (Dropbox), says how to get them.
- `DROPBOX_NAMESPACE_ID`: only if the Dropbox folder is in a **team space** (a Dropbox team folder rather than your own folder), the team folder's namespace id; the same README section says how to find it. Leave it `""` for a personal Dropbox.

Save with Ctrl+O and Enter, then quit with Ctrl+X. Typing the values in the editor, not on the command line, keeps them out of your shell history. Check the file is valid JSON:

```
python3 -m json.tool ~/hoa-secret.json > /dev/null && echo OK
```

Then store it and delete the file:

```
aws secretsmanager put-secret-value --region us-east-1 \
  --secret-id hoa-portal/production --secret-string file://$HOME/hoa-secret.json
rm ~/hoa-secret.json
```

To change a value later, run the same command with the whole JSON again, then run the **Deploy** workflow from the Actions tab (or wait for the next merge). The deploy passes the secret's current version to the functions, so a new value restarts them and they read it; re-running for a commit that's already deployed reuses its image.

### 5. Tell GitHub where to deploy

In CloudShell, this prints three values:

```
cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh output github_variables
```

Set them, plus the portal's settings, as repository **variables** (not secrets; none of these is sensitive):

```
gh variable set AWS_REGION --body us-east-1
gh variable set AWS_DEPLOY_ROLE_ARN --body arn:aws:iam::123456789012:role/github-actions-hoa-portal
gh variable set TF_STATE_BUCKET --body hoa-portal-tfstate-123456789012
gh variable set HOA_NAME --body "Your HOA name"
gh variable set EMAIL_FROM --body "Your HOA <yourhoa@gmail.com>"
gh variable set MANAGEMENT_SUBJECT_PREFIX --body "Your HOA name"
```

Every email to the management company starts its subject with `MANAGEMENT_SUBJECT_PREFIX` ("Your HOA name: …"), so a firm with many associations can tell them apart. Leave it unset to use `HOA_NAME`.

`EMAIL_FROM` must be the Gmail account's own address, or Gmail replaces it with that address. Deploys are skipped until `AWS_DEPLOY_ROLE_ARN` is set, so nothing happens before this step.

### 6. Optional: send through Amazon SES with your own domain

Skip this unless you have a domain and want email to come from it (say `no-reply@your-domain.com`) instead of Gmail. SES has no monthly fee: it costs $0.10 per 1,000 emails, and the DNS records cost nothing. Each step below works in a fresh CloudShell session (us-east-1). It sets the domain up for sending only; mail sent to the address isn't received anywhere.

1. Add the domain to SES, with yours in place of `your-domain.com`:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply email_domain=your-domain.com
   ```
   - **If it's the domain from step 9** (or a name under it), the plan should say **8 to add, 0 to change, 0 to destroy**: the SES identity, its `mail.` sender setting, and six records in the domain's Route 53 zone (three DKIM records, the `mail.` subdomain's MX and SPF records, and a DMARC record that asks for nothing to be rejected). Type **yes**. Nothing to copy by hand.
   - **If its DNS is somewhere else**, the plan says **1 to add**. Type **yes**, then print the three DKIM records and add them at your DNS host, with an SPF record on the domain (`v=spf1 include:amazonses.com ~all`) and a DMARC record (`_dmarc.your-domain.com`, `v=DMARC1; p=none;`):
     ```
     cd ~/hunters-run && ./scripts/bootstrap.sh output ses_dkim_records
     ```
   - If the plan would change or remove anything that already exists, type **no**: a setting from an earlier step is missing (step 1 says how to add it back).
2. Check that SES sees the records. Usually within an hour, this says `SUCCESS` and `true` (and, for the step 9 case, `SUCCESS` for the `mail.` sender):
   ```
   aws sesv2 get-email-identity --region us-east-1 --email-identity your-domain.com --output text --query "[DkimAttributes.Status, VerifiedForSendingStatus, MailFromAttributes.MailFromDomainStatus]"
   ```
3. New SES accounts are in a **sandbox** that only sends to addresses verified in SES, at most 200 a day. Check whether yours still is (`false` means sandbox):
   ```
   aws sesv2 get-account --region us-east-1 --query ProductionAccessEnabled
   ```
   To leave it, open the SES console in us-east-1, choose **Get set up** → **Request production access**, pick **Transactional**, give the portal's address as the website, and describe it as email for an HOA portal: invitations, password resets, homeowners' questions to management and board announcements, only to people who signed up, with bounces and complaints handled by SES. AWS replies by email, usually within a day; sometimes it asks a follow-up question first. Until then, verify your own address to test with (SES emails it a link to click):
   ```
   aws sesv2 create-email-identity --region us-east-1 --email-identity you@example.com
   ```
4. Switch the portal over: in GitHub, under the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, set these three, then run the **Deploy** workflow from the Actions tab. Pick the sender's name and address; any address on the domain works, nothing has to be created for it. With the GitHub CLI:
   ```
   gh variable set EMAIL_PROVIDER --body ses
   gh variable set EMAIL_DOMAIN --body your-domain.com
   gh variable set EMAIL_FROM --body "Your HOA <no-reply@your-domain.com>"
   ```
   The Gmail login can stay in the secret; it's not used for sending with SES.

   This moves every HOA's mail to SES. To send only the platform's sign-up mail from the domain, and leave each HOA's mail on Gmail, skip this step and follow [step 14](#14-optional-let-new-hoas-sign-up)'s SES way instead.

### 7. Deploy

There are two ways to deploy, and both run the same checks (`scripts/checks.sh`) and the same deploy (`scripts/deploy.sh`): GitHub Actions, or AWS CodeBuild in your own AWS account. Once both are set up, one switch in AWS says which of them deploys each merge, and you can flip it whenever you like (see "Switching between them" below), for example to use one's free minutes when the other's run out.

#### With GitHub Actions

Merge the pull request into `main`, or if it's already merged, run the **Deploy** workflow from the Actions tab. It runs the tests, builds the image, updates the tasks function, runs the database migrations with it, applies the rest of `infra/app` and checks that the site answers. If the first run fails (say the secret wasn't filled in yet), fix the cause and use **Re-run jobs**: the image built the first time is reused. On the very first deploy the migration can also fail with an access-denied error on the secret, because AWS takes a few seconds to apply the functions' new permissions; re-run it. The workflow summary shows the portal's address, which looks like `https://abc123.execute-api.us-east-1.amazonaws.com`.

#### With AWS CodeBuild

CodeBuild reads the code from GitHub through a connection you approve once, and deploys with a role that may do exactly what GitHub's deploy role may. Everything is done in the AWS console and CloudShell.

**What it costs.** CodeBuild's free tier is 100 build minutes a month on its smallest machine, and it doesn't end after the first year. A deploy takes about 25 minutes, most of it the tests, so about 4 deploys a month are free, and each one after that is about 11 cents ($0.005 a minute). The connection, the settings parameter and the deploy log cost about nothing.

One-time setup:

1. In AWS CloudShell, in the same region as step 1, add the CodeBuild pieces:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply codebuild=on
   ```
   The plan should say **8 to add, 1 to change, 0 to destroy**, plus one more to add with `web_domain` (step 9) and one more with Grafana (step 11). The one change is GitHub's deploy role, which may now read which way merges deploy; the script warns about it, and that change is expected. Type **yes**. If it would change anything else, or remove anything, type anything else and see step 1's last bullet. If `git pull` asks for a username and password, the repository is private: use your GitHub username, and as the password a [fine-grained token](https://github.com/settings/personal-access-tokens/new) for this one repository with **Contents: Read-only**.
2. Approve the connection to GitHub. AWS can't do this part by itself. Print the console links:
   ```
   cd ~/hunters-run && ./scripts/bootstrap.sh output codebuild
   ```
   Open the `connection` link, choose **hoa-portal-github** (its status is **Pending**) and **Update pending connection**. Sign in to GitHub if asked, choose **Install a new app**, pick the account that owns the repository, choose **Only select repositories** and this repository, and **Install**. Back in AWS, choose **Connect**. The status turns **Available**.
3. Give CodeBuild the portal's settings. They're the same names and values as GitHub's variables in step 5, kept in one parameter in AWS. If the portal is already deployed, this reads them from it, shows them and saves them once you type **yes**:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/deploy-settings.sh copy-from-live
   ```
   For a portal that was never deployed, set them by name instead, for example `./scripts/deploy-settings.sh set HOA_NAME="Your HOA name" EMAIL_FROM="Your HOA <yourhoa@gmail.com>"`. To see them later, run `cd ~/hunters-run && ./scripts/deploy-settings.sh show`.
4. Check before anything changes. Open the `project` link from item 2, then **Start build** → **Start build with overrides**. Under **Environment variables override**, add `DEPLOY_MODE` with the value `plan`, and **Start build**. In a few minutes the log ends with what a deploy would change. Expect the two functions' image and nothing else. If it would remove or change a setting, one is missing or different: fix it with `./scripts/deploy-settings.sh set NAME=value` and check again.
5. Deploy: on the same page, **Start build** (with no overrides). The log shows the tests, the image, the migration and the site check, and its last line is `Deployed <commit> to <address>`. If a build fails, fix the cause and start it again; an image that was already pushed is reused.
6. Deploy on every merge to `main` from now on:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply codebuild_auto_deploy=on
   ```
   The plan should say **1 to add, 0 to change, 0 to destroy**; type **yes**. Then send merges to CodeBuild (until now they still go to GitHub Actions):
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/deploy-settings.sh deploy-with codebuild
   ```

After that, each merge to `main` deploys by itself, one at a time and in order. Watch it on the project page, or in Grafana (step 11) under `/aws/codebuild/hoa-portal-deploy`. A changed setting takes effect at the next deploy; to apply it now, **Start build**.

- If a build fails at once with "Cannot have more than 0 builds in queue", the account's CodeBuild limit is still at its starting value. Ask for a higher **Concurrently running builds** limit in **Service Quotas** → **AWS CodeBuild**, or open a support case, and start the build again once it's raised.
- To remove CodeBuild altogether, switch merges to GitHub (below), then run `cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply codebuild= codebuild_auto_deploy=`.

#### Switching between them

With both set up, every merge starts both, and each first reads one switch in AWS: the one it names deploys, and the other stops within a minute. So switching takes one command in CloudShell, and the next merge goes the new way:

```
cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/deploy-settings.sh deploy-with github
```

Put `codebuild` in place of `github` to switch back, or leave the last word off to see which way merges deploy now. Starting a deploy by hand works either way: **Run workflow** on GitHub's Deploy workflow, or **Start build** in CodeBuild.

**Free minutes.** GitHub's free plan includes 2,000 Actions minutes a month for a private repository, and a deploy there uses about 35 of them, since its tests run in three jobs at once. CodeBuild's 100 free minutes cover about 4 deploys. Both reset each month. So to deploy for free as often as possible, deploy through GitHub until its minutes run out, switch to CodeBuild for the rest of the month, and switch back when GitHub's minutes reset. Each merge that the other way stops still uses about a minute there.

### 8. Create the first administrator

In AWS CloudShell, the same place as steps 1 and 4, paste this (with your repository in place of `OWNER/REPO` if you haven't cloned it there yet):

```
cd ~/hunters-run 2>/dev/null || { git clone https://github.com/OWNER/REPO.git ~/hunters-run && cd ~/hunters-run; }
git checkout -q main && git pull -q && ./scripts/create-admin.sh
```

`scripts/create-admin.sh` does the rest by itself. It reads the database address from the secret you stored in step 4, installs Python 3.12 and the portal's libraries the first time (a minute or two), then asks for:

1. **Your email address**, the one you'll sign in with.
2. **A password** of at least 12 characters, twice. It isn't shown as you type.

It ends with "Created administrator …". Sign in at the portal's address (the deploy's summary in the Actions tab shows it) and invite everyone else from the **People** page. Running the script again for the same address only says that the account already exists. The first Dropbox import runs within the hour, or press **Check Dropbox now** on the Documents page.

Outside CloudShell the script needs the AWS CLI signed in to the same account and Python 3.12 or newer. If you deployed to another region, run it as `HOA_REGION=your-region ./scripts/create-admin.sh`. It ignores `AWS_REGION`, because CloudShell sets that to whichever region its tab is in.

### 9. Optional: your own web address

To serve each HOA at its own name under a domain you own, say `oakhill.your-domain.com`, with a domain bought from any registrar. Route 53 then answers for the domain's DNS (about $0.50 a month); the certificate is free and covers every name one level under the domain, so a new HOA needs only its own setting, never a new record or certificate. Each step below works in a fresh CloudShell session (us-east-1). Do steps 1 and 2 on the same day: the certificate waits at most 72 hours for step 2.

1. Make the domain's zone and certificate, with your domain in place of `your-domain.com`:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply web_domain=your-domain.com
   ```
   The plan should say **4 to add, 1 to change, 0 to destroy**: the zone, the certificate, the record that proves the domain is yours, and the deploy role's permission for that zone; the change lets the deploy role read the certificate's tags. The script warns about that one change; it's expected, so type **yes**.
2. Print the zone's nameservers:
   ```
   cd ~/hunters-run && ./scripts/bootstrap.sh output web_nameservers
   ```
   At the registrar, replace the domain's nameservers with these four (some registrars add their own by default; remove those) and save. The registrar's own DNS records stop being used.
3. Check the certificate:
   ```
   aws acm list-certificates --region us-east-1 --output text --query "CertificateSummaryList[?DomainName=='your-domain.com'].Status"
   ```
   It says `PENDING_VALIDATION` until the registrar's change reaches DNS (usually within an hour), then `ISSUED`. If it says `FAILED` because more than 72 hours passed, delete it and run step 1's command again:
   ```
   aws acm delete-certificate --region us-east-1 --certificate-arn "$(aws acm list-certificates --region us-east-1 --output text --query "CertificateSummaryList[?DomainName=='your-domain.com'].CertificateArn")"
   ```
4. Once it's `ISSUED`, point the domain at the portal. First let API Gateway serve custom addresses in this AWS account (once per account; the deploy role isn't allowed to). If it says the role name "has been taken", it's already done:
   ```
   aws iam create-service-linked-role --aws-service-name ops.apigateway.amazonaws.com
   ```
   Then, in GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, add `WEB_DOMAIN` with the value `your-domain.com`, then run the **Deploy** workflow from the Actions tab. (With the GitHub CLI: `gh variable set WEB_DOMAIN --repo OWNER/REPO --body your-domain.com`.) The deploy adds one wildcard record, `*.your-domain.com`. Every name under the domain then reaches the portal, and each answers "not found" until an HOA uses it (step 5). If the deploy says there's no ISSUED certificate, step 3 says why.
5. Give an HOA its name, with yours in place of `oakhill`. For the first HOA, the one the portal was set up with, its short name is `default`:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/portal.sh set-community default BASE_URL=https://oakhill.your-domain.com
   ```
   Within a minute the portal answers there, and from then on that HOA's invitations, password resets and every other email link use it. People signed in at the old address sign in again at the new one. The name is one word of letters, digits and hyphens: `oak-hill.your-domain.com` works, `portal.oakhill.your-domain.com` doesn't. `./scripts/portal.sh communities` lists every HOA with its address. A second HOA gets its address when it's added, either a path on the domain itself, which is what sign-ups get (`https://your-domain.com/pine-ridge`), or a name of its own like the first one's, and then its first administrator:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/portal.sh add-community pine-ridge "Pine Ridge HOA" BASE_URL=https://your-domain.com/pine-ridge
   ```
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/portal.sh --community pine-ridge create-admin you@example.com
   ```

If you set `CUSTOM_DOMAIN` before `WEB_DOMAIN` existed, move over in this order so the address never stops answering: run step 5 for `default` with the same address, add `WEB_DOMAIN`, delete the `CUSTOM_DOMAIN` variable, then run the **Deploy** workflow once.

Email still goes out from Gmail, so nothing about email changes. To send from the domain itself later, step 6 puts its DKIM, SPF and DMARC records in this zone by itself.

If the domain's DNS has to stay at another host, skip the steps above; this serves one address only. Request a certificate for the name in AWS Certificate Manager (us-east-1) and add the CNAME it shows at that host; once it's issued, set `CUSTOM_DOMAIN` and `CUSTOM_DOMAIN_CERTIFICATE_ARN` (the certificate's ARN), run the Deploy workflow, then add a CNAME from the name to the `custom_domain_target` output.

### 10. Optional: an address to cc, so Hunter and the weekly review read board email

Board and management members can add the HOA's Gmail address as a recipient on any email chain about board business, such as a contractor's quote or a renewal notice. The portal reads that inbox every hour (on the scheduled pass) and just before each weekly review, and shows what it kept on the **Inbox** page. Each thread, and the text of its attachments, is indexed for Hunter, which answers **board members and admins only** from it and cites the thread and its date. A board member can share a thread with residents from its page on the Inbox; a new message on a shared thread makes it board-only again until someone shares it again. **Take out of Hunter** on that page removes a thread for good.

It reads the inbox without changing it: nothing is marked read, moved or deleted there, and it never sends from it for this. It keeps a message only when Gmail confirms the sender really sent it, and either the sender is an active board, admin or management member of the portal, or a board member or admin is on the email too (a vendor or lawyer replying to the board). Mailing lists, automatic replies and the portal's own mail are skipped. It keeps the text, plus the text read from attachments in PDF, Word (.docx), Excel (.xlsx, .xls), .csv, .txt or .md; the files themselves stay in Gmail, and other kinds (pictures, old .doc files, scanned PDFs with no text) are skipped. Emails are deleted from the portal after 90 days, except threads that are in Hunter. The board's weekly review reads all of it, attachments included, and management sees only members' emails on chains a management user or the management company's inbox was on.

To turn it on, use the same Gmail account the portal sends from:

1. In that Gmail account, open Settings → **See all settings** → **Forwarding and POP/IMAP**. If it offers **Enable IMAP**, choose it and save; newer accounts have IMAP on already.
2. Set the address, then re-run the **Deploy** workflow from the Actions tab:
   ```
   gh variable set INBOX_ADDRESS --body yourhoa@gmail.com
   ```
   It uses the app password already in the secret (`SMTP_PASSWORD`). To use a separate Gmail account instead, give it its own app password as `INBOX_APP_PASSWORD` in the secret (step 4).

To give each association an address of its own instead of one shared Gmail inbox, see step 19.

Then tell the board and management the address. Mail that reaches the inbox before it's turned on is read too, back to 10 days. If it was already on before Hunter read email, the emails already kept are indexed on the next scheduled pass, each as a thread of its own (they were kept without the headers that tie replies together), and without attachments (they weren't kept before).

To check it's on, open the **Inbox** page: it says when the inbox was last read, and whether that failed.

### 11. Optional: read the logs from Grafana Cloud

Grafana Cloud's free tier can read the portal's CloudWatch logs where they are, so you (or an assistant connected to your Grafana stack) can search them without opening the AWS console. Nothing is copied out of AWS and no AWS keys are stored in Grafana: Grafana assumes a role that can only read the portal's own log groups. Each search is a CloudWatch Logs Insights query, billed at $0.005 per GB scanned; the portal's logs are a few megabytes, so that rounds to nothing.

1. In Grafana Cloud, open **Connections** → **Add new connection** → **Amazon CloudWatch** → **Add new data source**. Under **Authentication provider**, choose **Grafana Assume Role**, set **Default region** to the portal's region (`us-east-1`), and expand **How to create an IAM role for grafana to assume**. Leave the tab open; you need the **Grafana account ID** and **External ID** it shows.
2. In AWS CloudShell, paste this with the two values from that tab in place of `GRAFANA_ACCOUNT_ID` and `EXTERNAL_ID`:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply grafana_account_id=GRAFANA_ACCOUNT_ID grafana_external_id=EXTERNAL_ID
   ```
   The plan should say **2 to add, 0 to change, 0 to destroy** (the role and its policy); type **yes**. If the script warns that it would change or remove something, type anything else and see step 1's last bullet.
3. Print the role:
   ```
   cd ~/hunters-run && ./scripts/bootstrap.sh output grafana_logs_role_arn
   ```
   Paste it into **Assume Role ARN** on the Grafana tab, then **Save & test**.

In Grafana, **Explore** → the CloudWatch data source → **CloudWatch Logs**, and pick `/aws/lambda/hoa-portal-web` or `/aws/lambda/hoa-portal-tasks`. To undo it, delete the data source in Grafana and run step 2's command with the two settings left empty: `grafana_account_id= grafana_external_id=`.

### 12. Optional: search by meaning with Voyage

Word search misses a question worded differently from the handbook. Voyage AI embeddings match by meaning instead. Voyage gives 200 million free tokens on `voyage-4`; embedding the whole document library takes a few million and each question about twenty, so this should stay free. After that it's $0.06 per million tokens. Voyage's usual limits (2,000 requests and 8 million tokens a minute) need a payment method on the account; without one they're much lower, and the first embedding can take hours instead of minutes. The portal slows down when Voyage says it's going too fast, so either way it finishes.

1. Create an account at [dashboard.voyageai.com](https://dashboard.voyageai.com), add a payment method under **Billing** (for the higher limits; the free tokens are used first), and create an API key under **API keys**.
2. In AWS CloudShell (us-east-1), copy the secret into a file, add the key and store it again:
   ```
   aws secretsmanager get-secret-value --region us-east-1 --secret-id hoa-portal/production \
     --query SecretString --output text > ~/hoa-secret.json
   nano ~/hoa-secret.json
   ```
   Add a line `"VOYAGE_API_KEY": "pa-...",` after the opening `{`, with your key, then save with Ctrl+O and Enter and quit with Ctrl+X. Check it and store it:
   ```
   python3 -m json.tool ~/hoa-secret.json > /dev/null && echo OK
   aws secretsmanager put-secret-value --region us-east-1 \
     --secret-id hoa-portal/production --secret-string file://$HOME/hoa-secret.json
   rm ~/hoa-secret.json
   ```
3. Run the **Deploy** workflow from the Actions tab, so the functions read the new secret.
4. Embed the documents. The hourly pass embeds 600 passages each time, so this happens on its own within a few hours; to do it now, run:
   ```
   aws lambda invoke --region us-east-1 --function-name hoa-portal-tasks \
     --cli-binary-format raw-in-base64-out --payload '{"task":"embed"}' \
     --cli-read-timeout 900 /dev/stdout
   ```
   It answers with something like `embedded 3150 passages, 0 left`. If it says some are left, run it again. Search uses each passage as soon as it's embedded, so answers improve while it runs. New and changed documents are embedded when they're read.

To turn it off, take `VOYAGE_API_KEY` out of the secret the same way and run the Deploy workflow; search goes back to words alone.

### 13. Optional: add documents to Dropbox from the portal

Board, management and admin members can then add files on the Documents page (**Add documents**) without opening Dropbox: they pick a folder they can see, and the file goes into that folder in Dropbox, where the portal reads it within a minute. A folder filed by year (one with subfolders like `2025` and `2026`) takes each file into the year in its name, or this year's, making the folder if it's new. The folder decides who sees the file, as if it had been put there by hand. The portal still never replaces, moves or deletes anything in Dropbox: a name that's taken gets a numbered one, like `Minutes (1).pdf`. Files are added as the Dropbox account that connected the portal, and up to 4 MB go at a time (bigger ones still go in Dropbox itself).

1. In AWS CloudShell, paste this and follow what it says: it has you tick the app's **files.content.write** permission in the Dropbox App Console, approve the app again, and paste the code Dropbox shows. It stores the new token in the secret, with `DROPBOX_CAN_ADD` on.
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/dropbox-allow-adding.sh
   ```
2. Run the **Deploy** workflow from the Actions tab, so the portal reads the new secret.

To turn it off, set `"DROPBOX_CAN_ADD": "false"` in the secret the way step 12 adds a key, and run the Deploy workflow.

### 14. Optional: let new HOAs sign up

Your domain itself (and `www` under it) shows a page where a board member asks to start their own HOA's portal. They give their name and email, the HOA's name, roughly how many homes it has, whether a management company runs it and how they heard about you. You get an email for each request, with a private link that opens it; pressing **Approve and send the link** there (with the web address you'd like them to have) emails them the sign-up link, and they become its first administrator at `https://your-domain.com/NAME` when they follow it. **Decline** sends nothing. Each email also links to a list of every request. These links work for 30 days and anyone holding one can approve, so don't forward them. If someone arrives from an ad, the request keeps the link's `utm_source`, `utm_campaign` and other `utm_` parts (and Google's `gclid`), so you can see which ad brought each one; the referring site is kept too when the browser sends it. Hunter isn't on these pages, so nobody reaches it without an account; a new HOA starts with a $2 a month Hunter budget, which `set-community` changes with `CHAT_MONTHLY_BUDGET_USD`, and at most 10 sign-ups start in any 24 hours. A new HOA sends its invitations and resets from this address until it has its own mail. This needs step 9's `WEB_DOMAIN` first.

The platform sends from an address on your own domain through Amazon SES, or from a Gmail account of its own. Each HOA's own mail stays as it is either way: `EMAIL_PROVIDER` isn't touched. Use one of the two ways below.

#### With your domain, through Amazon SES

Use this once your domain is in SES ([step 6](#6-optional-send-through-amazon-ses-with-your-own-domain), its first two steps). No Gmail account is needed. Mail sent to the platform's address isn't received anywhere, since step 6 sets the domain up for sending only. Each step below works in a fresh CloudShell session (us-east-1), with yours in place of `your-domain.com`.

1. Check that SES can send from the domain. It should say `SUCCESS` and `true`; if it doesn't, do step 6's first two steps:
   ```
   aws sesv2 get-email-identity --region us-east-1 --email-identity your-domain.com --output text --query "[DkimAttributes.Status, VerifiedForSendingStatus]"
   ```
2. Check whether the account is still in the SES sandbox (`false` means it is):
   ```
   aws sesv2 get-account --region us-east-1 --query ProductionAccessEnabled
   ```
   In the sandbox, sign-up emails reach only addresses verified in SES, so nobody else can sign up yet. Step 6's third step says how to ask for production access, and how to verify your own address to try sign-up with in the meantime.
3. Set the platform's address, with the platform's name and any address on the domain (nothing has to be created for it), and where to send each access request:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q
   gh variable set PLATFORM_EMAIL_PROVIDER --body ses
   gh variable set PLATFORM_EMAIL_FROM --body "Acme Commons <hello@your-domain.com>"
   gh variable set SIGNUP_NOTIFY_EMAILS --body "you@example.com"
   ```
   The name is what the sign-up pages call the platform. Nothing receives mail at that address, so to have replies reach an inbox you read, add one more:
   ```
   gh variable set PLATFORM_EMAIL_REPLY_TO --body "you@example.com"
   ```
   It applies only to the platform's own mail (sign-up and access requests), never to mail an HOA sends. Or set the same variables in GitHub, under the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**. If you set `PLATFORM_SMTP_USERNAME` the Gmail way before, it isn't used now; `gh variable delete PLATFORM_SMTP_USERNAME` removes it.
4. Run the **Deploy** workflow from the Actions tab. It adds the domain's own address (`your-domain.com`, at no cost); `www.your-domain.com` already reaches the portal. Open `https://your-domain.com`: it offers **Request access**.

#### With a Gmail account of its own

1. Make a Gmail account for the platform, separate from any HOA's, at [accounts.google.com](https://accounts.google.com/signup). Turn on **2-Step Verification** and create an **app password** named "HOA portal", as in step 4, and copy its 16 letters.
2. In AWS CloudShell (us-east-1), copy the secret into a file and add the app password:
   ```
   aws secretsmanager get-secret-value --region us-east-1 --secret-id hoa-portal/production \
     --query SecretString --output text > ~/hoa-secret.json
   nano ~/hoa-secret.json
   ```
   Add a line `"PLATFORM_SMTP_PASSWORD": "abcdabcdabcdabcd",` after the opening `{`, with the app password and no spaces, then save with Ctrl+O and Enter and quit with Ctrl+X. Check it and store it:
   ```
   python3 -m json.tool ~/hoa-secret.json > /dev/null && echo OK
   aws secretsmanager put-secret-value --region us-east-1 \
     --secret-id hoa-portal/production --secret-string file://$HOME/hoa-secret.json
   rm ~/hoa-secret.json
   ```
3. In GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, and add three variables:
   - `PLATFORM_EMAIL_FROM`: the platform's name and the new Gmail address, like `Acme Commons <acmecommons@gmail.com>`. The name is what the sign-up pages call the platform.
   - `PLATFORM_SMTP_USERNAME`: the new Gmail address alone.
   - `SIGNUP_NOTIFY_EMAILS`: where to send each access request.
4. Run the **Deploy** workflow from the Actions tab. It reads the new secret and adds the domain's own address (`your-domain.com`, at no cost); `www.your-domain.com` already reaches the portal. Open `https://your-domain.com`: it offers **Request access**.

To let anyone sign up straight away without asking, add the variable `SIGNUP_BY_REQUEST` with the value `false` and run the Deploy workflow; the page then offers **Start your HOA's portal**, and you still get an email for each new HOA. Delete the variable to go back to requests.

To close sign-up, add the variable `SIGNUPS_PER_DAY` with the value `0` and run the Deploy workflow; the page then says you're not taking new HOAs. Delete the variable to open it again (10 a day). HOAs that already signed up keep working and keep sending from the platform's address. `./scripts/portal.sh communities` lists them.

Each new HOA's first 30 days are free, and sign-up asks for no card. A week before that month ends, the portal emails the HOA's administrators once, and from then on they see **We'd like to keep it** at the top of each page. Pressing it emails `SIGNUP_NOTIFY_EMAILS`, replying to that administrator, so you can take it from there; once step 17's monthly plan is set up, it opens Stripe's checkout instead. When the month ends, `SIGNUP_NOTIFY_EMAILS` gets one email saying whether the HOA asked to keep it. Nothing is locked at any point. To change the length, add the variable `TRIAL_DAYS` (`0` turns the free month off) and run the Deploy workflow; it applies to HOAs that sign up afterwards.

### 15. Optional: let HOAs keep their documents with you

For an HOA with no shared drive. Its administrator presses **Keep them here** on the Setup page (step 14's sign-up leads there), and the HOA gets three folders on the Documents page: **Board** (the board and management), **Homeowners** (everyone) and **Archive** (the board and management). People add files with **Add documents**, as in step 13, and the folder decides who sees each one. The files sit in a private S3 bucket, each encrypted with a KMS key of your own. The key is $1 a month; storage and requests are billed by use, which is small for an HOA's papers. The portal never deletes a file there, and a name that's taken gets a numbered one. Each step below works in a fresh CloudShell session (us-east-1).

1. Make the bucket and its key:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply document_storage=on
   ```
   The plan should say **8 to add, 1 to change, 0 to destroy**: the key and its name, the bucket and five of its settings (private, owned by you, versioned, encrypted with the key, reachable only over HTTPS), and a change that lets the portal's functions read and add files in this one bucket with this one key. Type **yes**.
2. Print the two values the deploy needs:
   ```
   cd ~/hunters-run && ./scripts/bootstrap.sh output github_variables
   ```
3. In GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, and add `DOCUMENT_BUCKET` and `DOCUMENT_KMS_KEY_ARN` with the values step 2 printed. Then run the **Deploy** workflow from the Actions tab. The Setup page then offers **Keep them here**.

An HOA that didn't sign up can keep its documents here too:
```
cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/portal.sh --community pine-ridge add-store portal "Kept with us"
```

To stop offering it, delete the two variables and run the Deploy workflow. Files already kept stay in the bucket.

### 16. Optional: let HOAs connect their own Dropbox

For an HOA that already keeps its documents in Dropbox. Its administrator presses **Connect Dropbox** on the Setup page, approves the portal in Dropbox, picks the folder that holds the HOA's documents, and says who sees each folder inside it: **the board and management**, **everyone**, or **not shared** (not read at all). The portal reads those folders as it reads yours, and can add files to them from the Documents page if they tick that box. It never moves, replaces or deletes their files. Each HOA uses your Dropbox app (the one in the secret, step 4) with its own account, so this costs nothing. Dropbox lets an app in development connect up to 500 accounts; once 50 have connected, you have two weeks to apply for production in the App Console. This needs step 9's `WEB_DOMAIN` first. Each step below works on its own.

1. Open the [Dropbox App Console](https://www.dropbox.com/developers/apps), pick the portal's app, and on the **Settings** tab, under **OAuth 2** → **Redirect URIs**, add `https://your-domain.com/dropbox/callback` (your domain itself, no HOA name in front) and press **Add**.
2. On the same app's **Permissions** tab, make sure **account_info.read**, **files.metadata.read**, **files.content.read** and **files.content.write** are ticked, and press **Submit** if you ticked any. This doesn't change your own HOA's connection.
3. In GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, add `DROPBOX_CONNECT` with the value `true`, and run the **Deploy** workflow from the Actions tab. The Setup page then offers **Connect Dropbox**.

To stop offering it, delete the variable and run the Deploy workflow. HOAs that already connected keep their connection; an HOA's administrator can press **Disconnect Dropbox** on its folder page.

### 17. Optional: take payments with Stripe

An HOA's administrator pays on the **Billing** page: a monthly plan, and a one-time payment for setup help. Both are paid on Stripe's own checkout page, so the portal never sees or keeps a card. Stripe tells the portal what was paid at `https://your-domain.com/stripe/webhook`, and the portal believes only calls Stripe signed. Card changes, invoices and cancelling happen on Stripe's own billing page, which **Manage billing** opens. Stripe has no monthly fee on its pay-as-you-go plan; it keeps 2.9% + 30¢ of each US card payment, and 0.7% more of each subscription payment (stripe.com/pricing and stripe.com/billing/pricing, read Nov 26, 2026). This needs step 9's `WEB_DOMAIN` first. Each step below works on its own.

Start in Stripe's test mode (keys that begin `sk_test_`): no real money moves, the Billing page says so, and Stripe's test card `4242 4242 4242 4242` pays. Do every step in test mode first, then again in live mode when you're ready to charge.

1. Make a Stripe account at [stripe.com](https://stripe.com) and stay in test mode.
2. In the Stripe Dashboard's product catalog, add two products: one for the monthly plan with a **recurring, monthly** price, and one for setup help with a **one-off** price. Copy each price's id (it begins `price_`).
3. In the Dashboard's webhook settings (under **Developers**), add an endpoint at `https://your-domain.com/stripe/webhook` that sends these events: `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `customer.subscription.created`, `customer.subscription.updated` and `customer.subscription.deleted`. Copy its signing secret (it begins `whsec_`).
4. In the Dashboard's customer portal settings, turn on the portal and let customers update their payment method, see invoices and cancel.
5. Copy the secret key from the Dashboard's API keys page (it begins `sk_test_`, or `sk_live_` in live mode). In AWS CloudShell (us-east-1), copy the portal's secret into a file and add both:
   ```
   aws secretsmanager get-secret-value --region us-east-1 --secret-id hoa-portal/production \
     --query SecretString --output text > ~/hoa-secret.json
   nano ~/hoa-secret.json
   ```
   Add the lines `"STRIPE_SECRET_KEY": "sk_test_...",` and `"STRIPE_WEBHOOK_SECRET": "whsec_...",` after the opening `{`, with your values, then save with Ctrl+O and Enter and quit with Ctrl+X. Check it and store it:
   ```
   python3 -m json.tool ~/hoa-secret.json > /dev/null && echo OK
   aws secretsmanager put-secret-value --region us-east-1 \
     --secret-id hoa-portal/production --secret-string file://$HOME/hoa-secret.json
   rm ~/hoa-secret.json
   ```
6. In GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, and add `STRIPE_PLAN_PRICE_ID` and `STRIPE_SETUP_PRICE_ID` with step 2's ids, and `STRIPE_PLAN_WORDS` and `STRIPE_SETUP_WORDS` with what the Billing page should say each costs, like `$10 a month` and `$250 once`. Leave out either price to offer only the other. Then run the **Deploy** workflow from the Actions tab. The Setup page then links to **Billing**.

To stop taking payments, delete the price variables and run the Deploy workflow. Plans already paid keep running in Stripe until cancelled there.

### 18. Your terms and the agree step

The portal shows the Terms of Service and Privacy Policy at `/terms` and `/privacy` and asks people to agree. The person who signs an HOA up ticks a box for their HOA, everyone who accepts an invite ticks one, and everyone already using a portal is asked once, on their next page after signing in, before they can go on. Each agreement is kept on the person's account, with the version and the time, and in the audit log. The text is in `app/templates/legal/`, and the version people agree to is `DEFAULT_VERSION` in `app/services/terms.py`. It is on as soon as it is deployed. Each step below works on its own.

- **Change the text:** edit `_terms.html`, `_privacy.html` or `_user_terms.html` in `app/templates/legal/` as plain HTML (`<h2>`, `<p>`, `<ul>`, `<table>` inside `<div class="table-scroll">`), change `DEFAULT_VERSION` in `app/services/terms.py` to a new name such as today's date, and merge. Everyone is asked to agree again.
- **Use another version name without a code change:** in GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, set `TERMS_VERSION` to the name, and run the **Deploy** workflow from the Actions tab. Deleting the variable and running Deploy goes back to the version in the code.
- **Stop asking:** set the repository variable `TERMS_VERSION` to `off` the same way and run the **Deploy** workflow. What people already agreed to stays recorded.

### 19. Optional: an address for each association's board

Each association gets an address of its own to copy on board email, like `birch-grove@board.your-domain.com`, made from its name in the portal's web address. A board member adds it as a recipient (To or Cc) on any chain about board business, and the portal files the message with that association only, so two associations never see each other's mail. An address with a tag after a plus sign, like `birch-grove+roof@board.your-domain.com`, reaches the same association. The address shows on the association's **Inbox** and **Setup** pages. It works alongside step 10's Gmail inbox, or without it.

Amazon SES receives the mail, keeps each message in a private S3 bucket and tells the portal's tasks function who it was sent to. The portal reads the message, keeps it under the same rules as step 10 (the sender must check out, and must be a board, admin or management member, or have one on the email), then deletes it from the bucket. Mail that SES marks as a virus or spam is deleted unread, and so is mail for an address no association has. The bucket deletes anything left after 7 days in any case. Receiving costs about 10¢ per 1,000 messages, plus a little S3 storage for the few minutes each one is kept.

This needs step 6's SES domain and step 9's web domain in Route 53, and the portal deployed (step 7), since SES hands mail to the function that deploy made. Use a name of its own under your domain, like `board.your-domain.com`, not the `mail.` name step 6 sends bounces through. Only one set of SES receiving rules can be active in a region, and this makes the portal's the active one; if you already receive mail with SES in us-east-1, those rules stop. Each step below works in a fresh CloudShell session (us-east-1).

1. Make the bucket, the receiving rule and the DNS record:
   ```
   cd ~/hunters-run && git checkout -q main && git pull -q && ./scripts/bootstrap.sh apply board_email_domain=board.your-domain.com
   ```
   The plan should say **11 to add, 1 to change, 0 to destroy**: the bucket and five of its settings (private, owned by you, encrypted, emptied after 7 days, reachable only over HTTPS, with SES allowed to add mail), the MX record that sends the name's mail to SES, SES's rule set, making it active, and its rule (keep the message, then tell the portal), a permission for SES to start the tasks function from that rule only, and a change that lets the portal's functions read and delete mail in this one bucket. Type **yes**.
2. Print the two values the deploy needs:
   ```
   cd ~/hunters-run && ./scripts/bootstrap.sh output github_variables
   ```
3. In GitHub, open the repository's **Settings** → **Secrets and variables** → **Actions** → **Variables**, and add `BOARD_EMAIL_DOMAIN` and `BOARD_EMAIL_BUCKET` with the values step 2 printed. Then run the **Deploy** workflow from the Actions tab. The Setup page then shows each association its address.

To check it works, send an email from a board member's own address to the association's address, then open its **Inbox** page: the message shows within a minute or two.

To stop it, delete the two variables and run the Deploy workflow, then run step 1's command with `board_email_domain=` (nothing after the `=`). Mail already filed stays in the portal on the usual 90-day schedule.

### 20. A board's own calendar, and the note before each meeting

Each association does this from its own **Board meetings** page (linked from the Calendar page, board members and admins only). The page keeps the calendar's address sealed, which needs `SECRETS_ENCRYPTION_KEY` in the portal's secret; until it's there, the page says so and won't save an address. If the page says so, add it once, in AWS CloudShell (us-east-1):

1. Make a key and copy what it prints:
   ```
   python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```
2. Copy the secret into a file and open it:
   ```
   aws secretsmanager get-secret-value --region us-east-1 --secret-id hoa-portal/production \
     --query SecretString --output text > ~/hoa-secret.json
   nano ~/hoa-secret.json
   ```
   Add a line `"SECRETS_ENCRYPTION_KEY": "...",` after the opening `{`, with the key from step 1, then save with Ctrl+O and Enter and quit with Ctrl+X.
3. Check it, store it and remove the file:
   ```
   python3 -m json.tool ~/hoa-secret.json > /dev/null && echo OK
   aws secretsmanager put-secret-value --region us-east-1 \
     --secret-id hoa-portal/production --secret-string file://$HOME/hoa-secret.json
   rm ~/hoa-secret.json
   ```
4. Run the **Deploy** workflow from the Actions tab, so the functions read the new secret.

Keep that key as it is from then on: everything sealed with it (calendar addresses, a community's own mail passwords) opens only with the same key.

A board member pastes the private address of the calendar the board's meetings are on. In Google Calendar on a computer it's under Settings, the calendar's own settings, **Integrate calendar**, **Secret address in iCal format**; Outlook calls it the ICS link under **Publish a calendar**. The portal reads it once to check it's a calendar, keeps it sealed with the association's other secrets (never shown again, never in the audit log) and reads it again once a week on the hourly pass: meetings it doesn't have are added as board-only meetings, moved ones move and called-off ones are dropped. A meeting that is already on the community calendar (the same day, about the same time) is linked, not listed twice, and the community calendar owners see is never changed from here. Board members' weekly emails list the meetings coming up in a section of their own; management's list the community calendar only.

What homeowners raise reaches the whole board in the weekly email. That email lists each person's todos in two parts: todos from the duty calendar, and inferred todos, which the assistant finds in minutes, documents and the board's email (step 10's inbox and step 19's address). For the board, the inferred todos include each question, request or concern a homeowner raised that still needs the board, linked to the email it came from and closed with the same Mark done and Not needed links. Management's email never includes them. Turn that off for an association with `WEEKLY_REVIEW_HOMEOWNER_ITEMS=false` (`python -m app.cli set-community SLUG WEEKLY_REVIEW_HOMEOWNER_ITEMS=false`).

Homeowners can also leave feedback on how management handled something of theirs, at `/feedback-on-management` (linked from Ask management). Management never sees it. It reaches the board only in the weekly email of a week with a board meeting, summarized by the assistant with abusive or off-topic notes left out and counted. It's on by default; turn it off for an association with `MANAGEMENT_FEEDBACK_ENABLED=false` (`python -m app.cli set-community SLUG MANAGEMENT_FEEDBACK_ENABLED=false`).

A separate note before each board meeting is also available, for an association whose meetings fall long after its weekly email: in the hour or two before each meeting, every active board member and admin gets the same note of what homeowners asked or raised since the last note. It's off unless turned on with `MEETING_BRIEF_ENABLED=true` (`python -m app.cli set-community SLUG MEETING_BRIEF_ENABLED=true`).

## Day to day

- **Deploys** happen on every merge to `main`, from GitHub Actions or CodeBuild (step 7). A failed test stops the deploy before anything changes. After the image is built, the tasks function moves to the new code and runs the migrations; only then does the web function move. So a failed migration leaves the web pages on the previous code and the workflow fails; fix it and merge again. Until then the tasks function runs the new code against the old schema, and on Lambda it does all the email and Dropbox work: if the release touches a table the migration was meant to change, password resets, invitations, notifications and syncs may fail until the fix deploys.
- **Migrations must work with the previous release**, because the web function runs the old code against the new schema for the minute between the migration and its own update. Add columns as nullable or with a default, and drop or rename one only in a later release, once no deployed code uses it.
- **Search.** If Voyage was down when a document was read, its passages are still searchable by words and the hourly pass embeds them later. The tasks log shows `search: embedded …` when it does.
- **Logs** are in CloudWatch under `/aws/lambda/hoa-portal-web` and `/aws/lambda/hoa-portal-tasks`, and in Grafana Cloud if you did step 11.
- **Background work.** Email goes out right after the action that caused it. Every hour the tasks function retries any email that failed and checks Dropbox. So a file moved in Dropbox shows its new place (and the chatbot its new text) within the hour, or straight away after **Check Dropbox now**. Change the schedule with `worker_schedule` in `infra/app/variables.tf`.
- **Large downloads.** Lambda can return at most 6 MB, so files over 4 MB are handed to Dropbox as a temporary download link (valid for four hours) after the portal checks the person may see them, in the folder the file is in now.
- **Rolling back.** Revert the change on `main`; the merge deploys the previous version. A rollback keeps the database as it is: if the reverted change added a migration, the older code finds the database at a revision it doesn't know, leaves the schema alone and says so in the deploy log. That's safe because of the rule above, which is why it matters: a migration the previous release can't run against has no way back. To bring a reverted change back, revert the revert, or build its new migration on top of the reverted one. A new migration built on the older revision would be skipped as "older than the database" (the deploy shows a warning), and the new code would run against the wrong schema.
- **If creating a function fails on the image** ("Lambda does not have permission to access the ECR image") on the first deploy, Lambda wanted to add its own statement to the repository policy. Give the deploy role `ecr:SetRepositoryPolicy` on that one repository (add it to the `EcrPush` statement in `infra/bootstrap/main.tf`, merge, and run step 1's command again), then re-run the deploy.
- **Use a dedicated AWS account if you can.** The deploy role is limited to this app's functions, roles, logs, schedule and secret, but its API Gateway permissions cover every HTTP API and custom domain in the region. In an account shared with other projects, it could change theirs.
- **Removing everything.** `terraform destroy` in `infra/app` (with the same `-backend-config` as the workflow). Then empty the `hoa-portal-tfstate-…` bucket in the S3 console (it keeps every version of the state, and AWS won't delete a bucket with anything in it) and run `cd ~/hunters-run && ./scripts/bootstrap.sh destroy` in CloudShell. Delete the Neon project and the Anthropic key separately.
