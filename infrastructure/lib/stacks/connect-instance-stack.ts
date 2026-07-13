import { Construct } from 'constructs';
import * as cdk from 'aws-cdk-lib';
import {
  aws_connect as connect,
  aws_iam as iam,
  aws_kms as kms,
  aws_s3 as s3,
  aws_ssm as ssm,
} from 'aws-cdk-lib';

export interface ConnectInstanceStackProps extends cdk.StackProps {
  envName: string;
  clientCode: string;
  projectName: string;
  lambdaFunctionNames?: string[];
}

export class ConnectInstanceStack extends cdk.Stack {
  public readonly instance: connect.CfnInstance;
  public readonly storageKmsKey: kms.Key;
  public readonly storageBucket: s3.Bucket;

  constructor(scope: Construct, id: string, props: ConnectInstanceStackProps) {
    super(scope, id, props);

    const prefix = `${props.clientCode}-${props.envName}-${props.projectName}`;

    this.instance = new connect.CfnInstance(this, 'ConnectInstance', {
      identityManagementType: 'CONNECT_MANAGED',
      instanceAlias: prefix,
      attributes: {
        inboundCalls: true,
        outboundCalls: true,
        contactflowLogs: true,
        contactLens: false,
        autoResolveBestVoices: true,
        useCustomTtsVoices: false,
        earlyMedia: true,
      },
      tags: [
        { key: 'resource', value: prefix },
        { key: 'environment', value: props.envName },
      ],
    });

    this.storageKmsKey = new kms.Key(this, 'ConnectStorageKmsKey', {
      alias: `${prefix}-key`,
      description: `KMS key for ${prefix} Connect storage encryption`,
      enableKeyRotation: true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    this.storageKmsKey.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowConnectService',
        effect: iam.Effect.ALLOW,
        principals: [new iam.ServicePrincipal('connect.amazonaws.com')],
        actions: ['kms:Encrypt', 'kms:Decrypt', 'kms:GenerateDataKey*', 'kms:DescribeKey'],
        resources: ['*'],
        conditions: {
          StringEquals: {
            'aws:SourceAccount': this.account,
          },
        },
      })
    );

    this.storageKmsKey.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowCustomerProfilesService',
        effect: iam.Effect.ALLOW,
        principals: [new iam.ServicePrincipal('profile.amazonaws.com')],
        actions: [
          'kms:Encrypt',
          'kms:Decrypt',
          'kms:GenerateDataKey*',
          'kms:DescribeKey',
          'kms:CreateGrant',
        ],
        resources: ['*'],
        conditions: {
          StringEquals: {
            'aws:SourceAccount': this.account,
          },
        },
      })
    );

    const storagePrefix = `connect/${prefix}`;

    this.storageBucket = new s3.Bucket(this, 'ConnectStorageBucket', {
      bucketName: `${prefix}-storage`,
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: this.storageKmsKey,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    this.storageBucket.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowConnectServiceObjectAccess',
        effect: iam.Effect.ALLOW,
        principals: [new iam.ServicePrincipal('connect.amazonaws.com')],
        actions: ['s3:GetObject', 's3:PutObject', 's3:GetObjectAcl', 's3:PutObjectAcl'],
        resources: [`${this.storageBucket.bucketArn}/*`],
        conditions: {
          StringEquals: {
            'aws:SourceAccount': this.account,
          },
        },
      })
    );

    this.storageBucket.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowConnectServiceListBucket',
        effect: iam.Effect.ALLOW,
        principals: [new iam.ServicePrincipal('connect.amazonaws.com')],
        actions: ['s3:ListBucket'],
        resources: [this.storageBucket.bucketArn],
        conditions: {
          StringEquals: {
            'aws:SourceAccount': this.account,
          },
        },
      })
    );

    const callRecordingsStorage = new connect.CfnInstanceStorageConfig(this, 'CallRecordingsStorage', {
      instanceArn: this.instance.attrArn,
      resourceType: 'CALL_RECORDINGS',
      storageType: 'S3',
      s3Config: {
        bucketName: this.storageBucket.bucketName,
        bucketPrefix: `${storagePrefix}/CallRecordings`,
        encryptionConfig: {
          encryptionType: 'KMS',
          keyId: this.storageKmsKey.keyArn,
        },
      },
    });
    callRecordingsStorage.node.addDependency(this.storageBucket);

    const chatTranscriptsStorage = new connect.CfnInstanceStorageConfig(this, 'ChatTranscriptsStorage', {
      instanceArn: this.instance.attrArn,
      resourceType: 'CHAT_TRANSCRIPTS',
      storageType: 'S3',
      s3Config: {
        bucketName: this.storageBucket.bucketName,
        bucketPrefix: `${storagePrefix}/ChatTranscripts`,
        encryptionConfig: {
          encryptionType: 'KMS',
          keyId: this.storageKmsKey.keyArn,
        },
      },
    });
    chatTranscriptsStorage.node.addDependency(this.storageBucket);

    const customerProfilesDomain = new cdk.CfnResource(this, 'CustomerProfilesDomain', {
      type: 'AWS::CustomerProfiles::Domain',
      properties: {
        DomainName: prefix,
        DefaultEncryptionKey: this.storageKmsKey.keyArn,
        DefaultExpirationDays: 365,
        Tags: [
          { Key: 'environment', Value: props.envName },
          { Key: 'resource', Value: prefix },
        ],
      },
    });
    customerProfilesDomain.node.addDependency(this.storageKmsKey);

    const instanceIdParam = new ssm.StringParameter(this, 'ConnectInstanceIdParam', {
      parameterName: `/${prefix}/connect/instance-id`,
      stringValue: this.instance.attrId,
    });
    instanceIdParam.node.addDependency(this.instance);

    const kmsKeyArnParam = new ssm.StringParameter(this, 'ConnectKmsKeyArnParam', {
      parameterName: `/${prefix}/connect/kms-key-arn`,
      stringValue: this.storageKmsKey.keyArn,
    });
    kmsKeyArnParam.node.addDependency(this.storageKmsKey);

    const customerProfilesDomainParam = new ssm.StringParameter(this, 'CustomerProfilesDomainParam', {
      parameterName: `/${prefix}/connect/customer-profiles-domain`,
      stringValue: prefix,
    });
    customerProfilesDomainParam.node.addDependency(customerProfilesDomain);

    const lexBotRole = new iam.Role(this, 'LexBotRole', {
      roleName: `${prefix}-lex-bot-role`,
      description: `Service role for the ${prefix} Lex V2 QnA bot`,
      assumedBy: new iam.ServicePrincipal('lexv2.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': this.account },
        },
      }),
    });

    lexBotRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'LexSpeechSynthesis',
        effect: iam.Effect.ALLOW,
        actions: ['polly:SynthesizeSpeech'],
        resources: ['*'],
      })
    );

    lexBotRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'LexQnAModelInvocation',
        effect: iam.Effect.ALLOW,
        actions: ['bedrock:InvokeModel'],
        resources: ['*'],
      })
    );

    lexBotRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'LexQInConnectAccess',
        effect: iam.Effect.ALLOW,
        actions: [
          'wisdom:GetAssistant',
          'wisdom:QueryAssistant',
          'wisdom:GetRecommendations',
          'wisdom:CreateSession',
          'wisdom:GetSession',
        ],
        resources: [`arn:aws:wisdom:${this.region}:${this.account}:*`],
      })
    );

    const lexServiceRoleArnParam = new ssm.StringParameter(this, 'LexServiceRoleArnParam', {
      parameterName: `/${prefix}/lex/service-role-arn`,
      stringValue: lexBotRole.roleArn,
    });
    lexServiceRoleArnParam.node.addDependency(lexBotRole);

    // Bedrock Knowledge Base service role. The artifact-layer KB deployer resolves this
    // role's ARN from SSM at `/{prefix}/kb/service-role-arn` (see
    // artifacts/knowledge_base/templates/bedrock-kb.json) and passes it to
    // bedrock-agent CreateKnowledgeBase. The KB source bucket (`{prefix}-kb-source`) is
    // created by that same deployer, so it is referenced here by its well-known name.
    const knowledgeBaseSourceBucketArn = `arn:aws:s3:::${prefix}-kb-source`;

    const knowledgeBaseRole = new iam.Role(this, 'KnowledgeBaseRole', {
      roleName: `${prefix}-kb-role`,
      description: `Service role for the ${prefix} Bedrock Knowledge Base`,
      assumedBy: new iam.ServicePrincipal('bedrock.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': this.account },
          ArnLike: {
            'aws:SourceArn': `arn:aws:bedrock:${this.region}:${this.account}:knowledge-base/*`,
          },
        },
      }),
    });

    knowledgeBaseRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'KnowledgeBaseListModels',
        effect: iam.Effect.ALLOW,
        actions: ['bedrock:ListFoundationModels', 'bedrock:ListCustomModels'],
        resources: ['*'],
      })
    );

    knowledgeBaseRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'KnowledgeBaseInvokeEmbeddingModel',
        effect: iam.Effect.ALLOW,
        actions: ['bedrock:InvokeModel'],
        resources: [`arn:aws:bedrock:${this.region}::foundation-model/*`],
      })
    );

    knowledgeBaseRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'KnowledgeBaseS3ListBucket',
        effect: iam.Effect.ALLOW,
        actions: ['s3:ListBucket'],
        resources: [knowledgeBaseSourceBucketArn],
        conditions: { StringEquals: { 'aws:ResourceAccount': this.account } },
      })
    );

    knowledgeBaseRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'KnowledgeBaseS3GetObject',
        effect: iam.Effect.ALLOW,
        actions: ['s3:GetObject'],
        resources: [`${knowledgeBaseSourceBucketArn}/*`],
        conditions: { StringEquals: { 'aws:ResourceAccount': this.account } },
      })
    );

    knowledgeBaseRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'KnowledgeBaseOpenSearchServerlessAccess',
        effect: iam.Effect.ALLOW,
        actions: ['aoss:APIAccessAll'],
        resources: [`arn:aws:aoss:${this.region}:${this.account}:collection/*`],
        conditions: { StringEquals: { 'aws:ResourceAccount': this.account } },
      })
    );

    // The KB source bucket is encrypted with the Connect storage KMS key (the deployer
    // reads `/{prefix}/connect/kms-key-arn`), so the KB role must decrypt to read objects.
    knowledgeBaseRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'KnowledgeBaseKmsDecrypt',
        effect: iam.Effect.ALLOW,
        actions: ['kms:Decrypt', 'kms:GenerateDataKey'],
        resources: [this.storageKmsKey.keyArn],
        conditions: {
          StringLike: { 'kms:ViaService': `s3.${this.region}.amazonaws.com` },
        },
      })
    );

    const kbServiceRoleArnParam = new ssm.StringParameter(this, 'KnowledgeBaseServiceRoleArnParam', {
      parameterName: `/${prefix}/kb/service-role-arn`,
      stringValue: knowledgeBaseRole.roleArn,
    });
    kbServiceRoleArnParam.node.addDependency(knowledgeBaseRole);

    const lambdaFunctionNames = props.lambdaFunctionNames ?? [];

    lambdaFunctionNames.forEach((functionName, index) => {
      const integrationArn = `arn:aws:lambda:${this.region}:${this.account}:function:${functionName}`;

      new connect.CfnIntegrationAssociation(this, `LambdaIntegration${index}`, {
        instanceId: this.instance.attrArn,
        integrationType: 'LAMBDA_FUNCTION',
        integrationArn,
      });
    });

    new cdk.CfnOutput(this, 'ConnectInstanceIdOutput', {
      value: this.instance.attrId,
      exportName: `${prefix}-connect-instance-id`,
    });

    new cdk.CfnOutput(this, 'ConnectStorageKmsKeyArnOutput', {
      value: this.storageKmsKey.keyArn,
      exportName: `${prefix}-connect-kms-key-arn`,
    });

    new cdk.CfnOutput(this, 'CustomerProfilesDomainNameOutput', {
      value: prefix,
      exportName: `${prefix}-customer-profiles-domain`,
    });
  }
}
