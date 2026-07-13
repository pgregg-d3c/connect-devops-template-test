# GitHub Actions Deployment Role (OIDC)

This document is the **contract for the IAM role** the CI/CD workflows assume to deploy
this Amazon Connect template. Hand it to the person who owns the target AWS account so
they can create (or fix) the role.

There is **one deployment role per environment** (`dev`, `prod`). Each workflow assumes
its environment's role via GitHub OIDC — there are no long-lived AWS keys. The role ARN
is stored as the `AWS_ROLE_ARN` secret in the matching GitHub Environment.

Suggested role name (per D3Clarity naming): `d3c-{env}-connect-github-oidc-role`.

---

## 1. Prerequisite: the account needs a GitHub OIDC identity provider

One-time per AWS account. If it already exists, reuse it.

- Provider URL: `https://token.actions.githubusercontent.com`
- Audience: `sts.amazonaws.com`

Without this provider, every assume fails with
`Not authorized to perform sts:AssumeRoleWithWebIdentity`.

---

## 2. Trust policy (who may assume the role)

Because the deploy jobs run against a GitHub **Environment**, the OIDC token's `sub`
claim is `repo:<org>/<repo>:environment:<env>` — **not** `...:ref:refs/heads/main`. The
trust policy must match the environment subject. Create the `dev` role trusting the `dev`
environment and the `prod` role trusting the `prod` environment.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com"
        },
        "StringLike": {
          "token.actions.githubusercontent.com:sub": "repo:<ORG>/<REPO>:environment:dev"
        }
      }
    }
  ]
}
```

Replace `<ACCOUNT_ID>`, `<ORG>`, `<REPO>`, and `dev`/`prod` per environment. Using
`StringLike` lets you widen to `repo:<ORG>/<REPO>:*` if you prefer one role for all refs,
but a per-environment subject is the least-privilege default.

---

## 3. Permissions policy (what the role may do)

The role deploys three layers as a single identity:

| Layer | Mechanism | What it touches |
|-------|-----------|-----------------|
| CDK (`infrastructure/`) | CloudFormation | Connect instance, S3 storage bucket, KMS key, Customer Profiles domain, SSM params, service IAM roles |
| Serverless (`lambdas/`) | CloudFormation | Lambda functions + their IAM roles, log groups, deployment bucket |
| Artifacts (`artifacts/`) | Direct boto3 API calls | Bedrock Knowledge Base + OpenSearch Serverless, Amazon Q in Connect (Wisdom), Lex V2 bot, contact flows |

All resources follow the naming prefix `{CLIENT_CODE}-{STAGE}-{PROJECT_NAME}-*`
(e.g. `d3c-dev-connect-*`), so the policy below scopes to that prefix where AWS supports
resource-level permissions and falls back to `*` only for actions that don't (e.g.
`kms:CreateKey`, `connect:CreateInstance`).

> **Optional features:** the Knowledge Base, Wisdom, and Lex statements are only exercised
> when the matching `ENABLE_*` flag is `true`. They're included so any client configuration
> can deploy; drop the corresponding statements if a client will never enable that feature.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "CloudFormationForCdkAndServerless",
      "Effect": "Allow",
      "Action": [
        "cloudformation:CreateStack",
        "cloudformation:UpdateStack",
        "cloudformation:DeleteStack",
        "cloudformation:DescribeStacks",
        "cloudformation:DescribeStackEvents",
        "cloudformation:DescribeStackResources",
        "cloudformation:GetTemplate",
        "cloudformation:ListStacks",
        "cloudformation:CreateChangeSet",
        "cloudformation:DeleteChangeSet",
        "cloudformation:DescribeChangeSet",
        "cloudformation:ExecuteChangeSet",
        "cloudformation:GetTemplateSummary"
      ],
      "Resource": "arn:aws:cloudformation:*:<ACCOUNT_ID>:stack/*"
    },
    {
      "Sid": "AssumeCdkBootstrapRoles",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::<ACCOUNT_ID>:role/cdk-*"
    },
    {
      "Sid": "ConnectInstanceAndFlows",
      "Effect": "Allow",
      "Action": [
        "connect:CreateInstance",
        "connect:DeleteInstance",
        "connect:DescribeInstance",
        "connect:ListInstances",
        "connect:UpdateInstanceAttribute",
        "connect:AssociateInstanceStorageConfig",
        "connect:DisassociateInstanceStorageConfig",
        "connect:ListInstanceStorageConfigs",
        "connect:DescribeInstanceStorageConfig",
        "connect:CreateIntegrationAssociation",
        "connect:DeleteIntegrationAssociation",
        "connect:ListIntegrationAssociations",
        "connect:ListContactFlows",
        "connect:CreateContactFlow",
        "connect:UpdateContactFlowContent",
        "connect:DescribeContactFlow",
        "connect:TagResource",
        "connect:UntagResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CustomerProfilesDomain",
      "Effect": "Allow",
      "Action": [
        "profile:CreateDomain",
        "profile:DeleteDomain",
        "profile:GetDomain",
        "profile:ListDomains",
        "profile:TagResource",
        "profile:UntagResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "S3Buckets",
      "Effect": "Allow",
      "Action": [
        "s3:CreateBucket",
        "s3:ListBucket",
        "s3:GetBucketLocation",
        "s3:GetBucketPolicy",
        "s3:PutBucketPolicy",
        "s3:PutEncryptionConfiguration",
        "s3:GetEncryptionConfiguration",
        "s3:PutBucketVersioning",
        "s3:PutBucketPublicAccessBlock",
        "s3:GetBucketPublicAccessBlock",
        "s3:PutBucketTagging",
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject"
      ],
      "Resource": [
        "arn:aws:s3:::<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>-*",
        "arn:aws:s3:::<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>-*/*",
        "arn:aws:s3:::cdk-*",
        "arn:aws:s3:::cdk-*/*"
      ]
    },
    {
      "Sid": "KmsStorageKey",
      "Effect": "Allow",
      "Action": [
        "kms:CreateKey",
        "kms:CreateAlias",
        "kms:DeleteAlias",
        "kms:DescribeKey",
        "kms:GetKeyPolicy",
        "kms:PutKeyPolicy",
        "kms:EnableKeyRotation",
        "kms:GetKeyRotationStatus",
        "kms:ListAliases",
        "kms:ListResourceTags",
        "kms:TagResource",
        "kms:ScheduleKeyDeletion"
      ],
      "Resource": "*"
    },
    {
      "Sid": "SsmParameters",
      "Effect": "Allow",
      "Action": [
        "ssm:PutParameter",
        "ssm:GetParameter",
        "ssm:GetParameters",
        "ssm:DeleteParameter",
        "ssm:AddTagsToResource",
        "ssm:ListTagsForResource"
      ],
      "Resource": [
        "arn:aws:ssm:*:<ACCOUNT_ID>:parameter/<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>/*",
        "arn:aws:ssm:*:<ACCOUNT_ID>:parameter/cdk-bootstrap/*"
      ]
    },
    {
      "Sid": "ManageProjectIamRoles",
      "Effect": "Allow",
      "Action": [
        "iam:CreateRole",
        "iam:DeleteRole",
        "iam:GetRole",
        "iam:TagRole",
        "iam:UntagRole",
        "iam:PutRolePolicy",
        "iam:DeleteRolePolicy",
        "iam:GetRolePolicy",
        "iam:AttachRolePolicy",
        "iam:DetachRolePolicy",
        "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies",
        "iam:UpdateAssumeRolePolicy"
      ],
      "Resource": "arn:aws:iam::<ACCOUNT_ID>:role/<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>-*"
    },
    {
      "Sid": "PassServiceRoles",
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::<ACCOUNT_ID>:role/<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>-*",
      "Condition": {
        "StringEquals": {
          "iam:PassedToService": [
            "lambda.amazonaws.com",
            "lexv2.amazonaws.com",
            "bedrock.amazonaws.com",
            "connect.amazonaws.com",
            "profile.amazonaws.com"
          ]
        }
      }
    },
    {
      "Sid": "LambdaFunctions",
      "Effect": "Allow",
      "Action": [
        "lambda:CreateFunction",
        "lambda:UpdateFunctionCode",
        "lambda:UpdateFunctionConfiguration",
        "lambda:DeleteFunction",
        "lambda:GetFunction",
        "lambda:GetFunctionConfiguration",
        "lambda:AddPermission",
        "lambda:RemovePermission",
        "lambda:PublishVersion",
        "lambda:ListVersionsByFunction",
        "lambda:TagResource",
        "lambda:UntagResource"
      ],
      "Resource": "arn:aws:lambda:*:<ACCOUNT_ID>:function:<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>-*"
    },
    {
      "Sid": "LambdaLogGroups",
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup",
        "logs:DeleteLogGroup",
        "logs:PutRetentionPolicy",
        "logs:DescribeLogGroups",
        "logs:TagLogGroup",
        "logs:ListTagsLogGroup"
      ],
      "Resource": "arn:aws:logs:*:<ACCOUNT_ID>:log-group:/aws/lambda/<CLIENT_CODE>-<STAGE>-<PROJECT_NAME>-*"
    },
    {
      "Sid": "LexV2Bot",
      "Effect": "Allow",
      "Action": [
        "lex:CreateBot",
        "lex:DescribeBot",
        "lex:DeleteBot",
        "lex:ListBots",
        "lex:CreateBotLocale",
        "lex:DescribeBotLocale",
        "lex:CreateIntent",
        "lex:UpdateIntent",
        "lex:BuildBotLocale",
        "lex:CreateBotVersion",
        "lex:CreateBotAlias",
        "lex:DescribeBotAlias",
        "lex:TagResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "QInConnectWisdom",
      "Effect": "Allow",
      "Action": [
        "wisdom:CreateAssistant",
        "wisdom:GetAssistant",
        "wisdom:ListAssistants",
        "wisdom:DeleteAssistant",
        "wisdom:CreateAssistantAssociation",
        "wisdom:ListAssistantAssociations",
        "wisdom:ListModels",
        "wisdom:CreateAIPrompt",
        "wisdom:CreateAIPromptVersion",
        "wisdom:CreateAIAgent",
        "wisdom:CreateAIAgentVersion",
        "wisdom:UpdateAssistantAIAgent",
        "wisdom:TagResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "BedrockKnowledgeBase",
      "Effect": "Allow",
      "Action": [
        "bedrock:CreateKnowledgeBase",
        "bedrock:UpdateKnowledgeBase",
        "bedrock:GetKnowledgeBase",
        "bedrock:ListKnowledgeBases",
        "bedrock:DeleteKnowledgeBase",
        "bedrock:CreateDataSource",
        "bedrock:UpdateDataSource",
        "bedrock:ListDataSources",
        "bedrock:TagResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "OpenSearchServerlessVectorStore",
      "Effect": "Allow",
      "Action": [
        "aoss:CreateCollection",
        "aoss:DeleteCollection",
        "aoss:BatchGetCollection",
        "aoss:ListCollections",
        "aoss:CreateSecurityPolicy",
        "aoss:CreateAccessPolicy",
        "aoss:APIAccessAll"
      ],
      "Resource": "*"
    },
    {
      "Sid": "StsCallerIdentity",
      "Effect": "Allow",
      "Action": "sts:GetCallerIdentity",
      "Resource": "*"
    }
  ]
}
```

---

## 4. Notes for the role owner

- **CDK bootstrap.** The account/region must be bootstrapped (`cdk bootstrap`). `cdk deploy`
  assumes the bootstrap roles (`cdk-hnb659fds-*`), which is why the policy grants
  `sts:AssumeRole` on `arn:aws:iam::<ACCOUNT_ID>:role/cdk-*`. Those bootstrap roles hold
  much of the real provisioning power; if you'd rather the GitHub role provision directly,
  deploy with `--no-execute`/custom synthesizer instead — otherwise leave the AssumeRole in.
- **`iam:PassRole` is required.** CDK passes the Lex/KB service roles, Serverless passes the
  Lambda roles, and the artifact deployers pass the KB role to `bedrock:CreateKnowledgeBase`
  and the Lex bot role to `lex:CreateBot`. The condition restricts which services the roles
  can be passed to.
- **Region support.** Amazon Q in Connect (Wisdom) and Bedrock Knowledge Bases aren't in
  every region. `AWS_REGION` must be a region that supports the enabled features.
- **Serverless Framework v4** authenticates to the Serverless org with `SERVERLESS_ACCESS_KEY`
  (a GitHub secret) — that's separate from AWS IAM and not covered by this role.
- **Least privilege.** This is a broad full-stack deploy role. Tighten it by: using separate
  `dev`/`prod` roles (different accounts ideally), scoping `Resource` to the exact
  `{CLIENT_CODE}-{STAGE}-{PROJECT_NAME}` prefix, and removing statements for `ENABLE_*`
  features a given client won't use.

---

## 5. Quick validation

- [ ] IAM OIDC provider for `token.actions.githubusercontent.com` exists (audience `sts.amazonaws.com`)
- [ ] One role per environment, each trusting `repo:<ORG>/<REPO>:environment:<env>`
- [ ] `AWS_ROLE_ARN` secret set in each GitHub Environment to the matching role ARN
- [ ] Account/region bootstrapped for CDK
- [ ] `AWS_REGION` supports the enabled optional features
