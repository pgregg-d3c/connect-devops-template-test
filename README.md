# Amazon Connect Template

This repository is a **GitHub Template** for standing up an Amazon Connect contact-center foundation for a client engagement. It deploys a consistent, secure baseline and lets you toggle optional AI features per client with a few environment variables.

---

## What gets deployed

| Layer                   | Tool         | deployed?  | What it creates                                       |
|-------------------------|--------------|------------|-------------------------------------------------------|
| Connect instance        | AWS CDK      | **Yes**    | Connect instance, S3 bucket, Customer Profiles domain |
| Lambda functions        | Serverless F | **Yes**    | Example Lambda + least-privilege IAM role             |
| Lex V2 QnA bot          | Python/boto3 | Optional   | A bot backed by Amazon Q in Connect                   |
| Bedrock Knowledge Base  | Python/boto3 | Optional   | A Knowledge Base + S3 source bucket                   |
| Wisdom Assistant        | Python/boto3 | Optional   | Amazon Q in Connect assistant + AI agent              |
| Contact flows           | Python/boto3 | Optional   | Imported as `SAVED`                                   |

The optional layers are controlled entirely by the `ENABLE_*` flags described below.

---

## Step 1 — Create the client repository from this template

1. On GitHub, open this template repository.
2. Click **Use this template ▸ Create a new repository**.
3. Name it following the D3Clarity convention: `d3c-connect-{client}`. Keep it **Private**.
4. Clone your new repo locally:
   ```bash
   git clone https://github.com/D3Clarity/d3c-connect-acme.git
   cd d3c-connect-acme
   ```
> From here on, all edits happen in the **client repo you just created**, not in the template.

---

## Step 2 — Decide the client's configuration

All configuration flows through environment variables. The contract lives in
[`.env.template`](.env.template). Copy it to a local `.env` for reference and local work:

```bash
cp .env.template .env
```

`.env` is **git-ignored** — never commit it. In CI, these same values come from GitHub
Environment variables (Step 4), not from this file.

| Variable                      | Required | Default      | Notes                                               |
|-------------------------------|----------|--------------|-----------------------------------------------------|
| `CLIENT_CODE`                 | Yes      | `d3c`        | Short client/org code. Used in every resource name. |
| `PROJECT_NAME`                | Yes      | `connect`    | Project identifier.                                 |
| `STAGE`                       | Yes      | `dev`        | `dev` or `prod`. CI sets this per environment.      |
| `AWS_REGION`                  | Yes      | `us-east-1`  | **Single region** used by every layer.              |
| `AWS_ACCOUNT_ID`              | Yes      | —            | Target AWS account.                                 |
| `ENABLE_LEX_BOT`              | Yes      | `false`      | Toggle the Lex QnA bot.                             |
| `ENABLE_KNOWLEDGE_BASE`       | Yes      | `false`      | Toggle the Bedrock Knowledge Base.                  |
| `ENABLE_WISDOM_AGENT`         | Yes      | `false`      | Toggle the Amazon Q in Connect assistant + agent.   |
| `ENABLE_CONTACT_FLOWS`        | No       | `false`      | Toggle importing contact flows (as `SAVED`).        |
| `LEX_LOCALE_ID`               | No       | `en_US`      | Locale for the bot.                                 |
| `BEDROCK_EMBEDDING_MODEL_ARN` | No       | —            | Required when `ENABLE_KNOWLEDGE_BASE=true`.         |

**Resource naming:** everything is named `{CLIENT_CODE}-{STAGE}-{PROJECT_NAME}-...`
(e.g. `d3c-dev-connect-...`).

### Flag rules to remember

- `ENABLE_LEX_BOT=true` **requires** `ENABLE_WISDOM_AGENT=true` (the bot's only content is a
  QnA intent backed by the assistant). The deploy fails fast if you break this.
- `ENABLE_KNOWLEDGE_BASE=true` without `ENABLE_WISDOM_AGENT=true` is allowed — the KB is built
  but nothing consumes it.
- All flags `false` is valid: you get just the Connect instance and the Lambda functions.
- Amazon Q in Connect and Bedrock are **not available in every region**. If you enable those
  features, `AWS_REGION` must be a supported region or the deploy halts before any change.

---

## Step 3 — Set up AWS access (OIDC)

Deployments authenticate to AWS by **assuming an IAM role via GitHub OIDC** — there are no long-lived AWS keys anywhere in this repo.

You need, from the client's AWS account:

- The **deployment role ARN** (trusts GitHub OIDC, has permissions to create the resources above).
- The **AWS account ID**.

The full role contract — trust policy, the OIDC provider prerequisite, and the exact IAM
permissions the role needs for all three deploy layers — is documented in
[`project_docs/DEPLOYMENT_ROLE.md`](project_docs/DEPLOYMENT_ROLE.md). Hand that to whoever
owns the target AWS account.

> **Trust-policy gotcha:** because the deploy jobs run against a GitHub **Environment**
> (`dev` / `prod`), the OIDC token's `sub` claim is
> `repo:<org>/<repo>:environment:<env>` — **not** `...:ref:refs/heads/main`. The role's
> trust policy must allow the environment subject, e.g.:
>
> ```json
> "Condition": {
>   "StringEquals": { "token.actions.githubusercontent.com:aud": "sts.amazonaws.com" },
>   "StringLike":   { "token.actions.githubusercontent.com:sub": "repo:<org>/<repo>:environment:dev" }
> }
> ```
>
> Add a matching `:environment:prod` entry for prod. A missing/incorrect subject is the
> usual cause of `Not authorized to perform sts:AssumeRoleWithWebIdentity`. This also
> requires an IAM OIDC identity provider for `token.actions.githubusercontent.com` in the account.

---

## Step 4 — Configure GitHub Environments

The workflows read configuration from **GitHub Environments** so dev and prod stay separated.

In your client repo: **Settings ▸ Environments**, create two environments: **`dev`** and **`prod`**.

For **each** environment, add the following.

### Environment variables (Settings ▸ Environments ▸ {env} ▸ Variables)

| Variable                      | Example      |
|-------------------------------|--------------|
| `CLIENT_CODE`                 | `acme`       |
| `PROJECT_NAME`                | `connect`    |
| `AWS_REGION`                  | `us-east-1`  |
| `ENABLE_LEX_BOT`              | `false`      |
| `ENABLE_KNOWLEDGE_BASE`       | `false`      |
| `ENABLE_WISDOM_AGENT`         | `false`      |
| `ENABLE_CONTACT_FLOWS`        | `false`      |
| `LEX_LOCALE_ID`               | `en_US`      |
| `BEDROCK_EMBEDDING_MODEL_ARN` | —            |

### Environment secrets (Settings ▸ Environments ▸ {env} ▸ Secrets)

| Secret                  | Purpose                             |
|-------------------------|-------------------------------------|
| `AWS_ROLE_ARN`          | The OIDC role the workflow assumes. |
| `AWS_ACCOUNT_ID`        | The target AWS account ID.          |
| `SERVERLESS_ACCESS_KEY` | Serverless Framework v4 access key  |

---

## Step 5 — Deploy to dev

The dev pipeline ([`.github/workflows/deploy-dev.yml`](.github/workflows/deploy-dev.yml)) runs the three layers in order: **CDK ▸ Serverless ▸ Artifacts**. The artifact step only deploys the optional features whose flags are `true`.

Trigger it either way:

- **Push to `main`** — merge your changes and the workflow runs automatically, or
- **Manual** — GitHub ▸ **Actions ▸ Deploy to Dev ▸ Run workflow**.

Watch the run under the **Actions** tab. If any layer fails, the run stops before the next one.

---

## Step 6 — Deploy to prod

The prod pipeline ([`.github/workflows/deploy-prod.yml`](.github/workflows/deploy-prod.yml)) adds release-tag validation and an automatic rollback tag.

1. Make sure the `prod` environment variables/secrets are set (Step 4).
2. Create a versioned release tag in the form `vX.Y.Z` (e.g. `v1.0.0`) and **publish a GitHub Release** for it.
3. The workflow:
   - **Validates** the tag matches `vX.Y.Z` — an invalid tag stops everything before any deploy.
   - Runs **CDK ▸ Serverless ▸ Artifacts** against the prod environment.
   - On success, creates and pushes a **rollback tag** (`rollback-vX.Y.Z-<UTC timestamp>`) so the deployed version is recoverable.

If any deployment layer fails, no rollback tag is created and the run is marked failed.

---

## Tearing down an environment

Cleanup runs the layers in the **reverse** of deployment. There is no single button for
this — the optional artifacts are created by direct AWS API calls (not CloudFormation),
so they have a dedicated teardown script. Run all three steps from your local machine with
an active AWS session for the target account.

> **Order matters.** Always run the artifact teardown **before** `cdk destroy`. The artifact
> layer resolves the Connect instance ID, KMS key, and service-role ARNs from SSM parameters
> that the CDK layer owns. If you destroy CDK first, those resources are orphaned with no
> reliable way to discover them. Serverless can be removed at any point before CDK.

### 1 — Remove the Lambda functions (Serverless)

```bash
cd lambdas
serverless remove --stage dev --region <region>
```

Use the same `--region` the stack was deployed to (it must match `AWS_REGION` in `.env`).
Serverless loads `.env` from the service directory; since the project's `.env` lives at the
repo root, export the values first (or set `CLIENT_CODE`/`PROJECT_NAME` inline) so the
`service:` name resolves.

### 2 — Tear down the optional artifacts (Python)

```bash
cd artifacts
python destroy_artifacts.py --dry-run   # preview only — no changes
python destroy_artifacts.py             # execute
```

[`destroy_artifacts.py`](artifacts/destroy_artifacts.py) removes every artifact-layer
resource in reverse dependency order — **Contact flows ▸ Lex bot ▸ Wisdom Assistant ▸
Knowledge Base** — rediscovering each by its prefix-based name. Notes:

- It reads `STAGE`/`AWS_REGION` from the root `.env` directly (no shell sourcing needed).
- It is **not** gated by the `ENABLE_*` flags: it always attempts all four layers, so
  resources left behind by a since-disabled flag are still cleaned up.
- Deletion is idempotent and best-effort: already-deleted resources are skipped, and a
  failure in one layer is reported without blocking the others. Safe to re-run.
- Without `--dry-run` it prompts you to type the stage name to confirm. Pass `--yes` to
  skip the prompt in scripted runs.
- It never touches CDK- or Serverless-owned resources (Connect instance, KMS key, service
  IAM roles, Lambdas).

### 3 — Destroy the foundation (CDK)

```bash
cd infrastructure
npx cdk destroy --all
```

This removes the Connect instance and its storage. Any contact flows still inside the
instance are deleted with it.

> **This is irreversible.** Double-check `STAGE`/`AWS_REGION` and your AWS profile before
> running, and be especially careful targeting `prod`.

---

## Repository structure

```
.
├── .github/workflows/        # deploy-dev.yml, deploy-prod.yml
├── infrastructure/           # CDK (TypeScript) — Connect instance + storage
├── lambdas/                  # Serverless Framework (Python 3.12) — Lambda functions
├── artifacts/                # Python conditional deployers
│   ├── deploy_artifacts.py   # Orchestrator (reads the ENABLE_* flags)
│   ├── destroy_artifacts.py  # Teardown orchestrator (local cleanup)
│   ├── common/               # config, naming, aws, state helpers
│   ├── knowledge_base/
│   ├── lex/
│   ├── wisdom/
│   ├── flows/
│   └── tests/                # pytest + Hypothesis suites
├── .env.template             # The configuration contract (copy to .env locally)
└── requirements*.txt
```

---

## Troubleshooting

Run fails immediately on AWS auth 
  `AWS_ROLE_ARN` secret missing/wrong, or the OIDC role doesn't trust this repo. 

"ENABLE_LEX_BOT requires ENABLE_WISDOM_AGENT" 
  Set `ENABLE_WISDOM_AGENT=true` or turn off the Lex bot. 

Region-support error 
  The region isn't supported for Bedrock KB / Amazon Q in Connect — pick a supported `AWS_REGION`. 

"Connect instance id ... was not found" in the artifact step 
  The CDK layer hasn't run yet, or ran in a different region/account. Re-run the dev workflow from the top. 

KB enabled but deploy stops on config error 
  `BEDROCK_EMBEDDING_MODEL_ARN` is empty — set it for environments where the KB is enabled. 

Prod workflow does nothing 
  The release tag isn't in `vX.Y.Z` format. 
 
For anything else, check the failing job's logs in the **Actions** tab.
