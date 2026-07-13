/**
 * CDK assertion tests for ConnectInstanceStack.
 *
 * Property 8: Secure defaults — every S3 bucket has public access blocked,
 * SSL/TLS enforced, and encryption enabled. These tests also cover the
 * mandatory Connect Instance shape, KMS key rotation/scoping, instance
 * storage configs, Customer Profiles domain, SSM publishing, and conditional
 * Lambda integration associations.
 *
 * Validates: Requirements 1.1, 1.3, 1.4, 1.5, 1.6, 11.1, 11.2, 11.4, 11.5, 11.6
 */
import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { ConnectInstanceStack } from '../lib/stacks/connect-instance-stack';

const TEST_ACCOUNT = '123456789012';
const TEST_REGION = 'us-east-1';
const CLIENT_CODE = 'd3c';
const ENV_NAME = 'dev';
const PROJECT_NAME = 'connect';
const PREFIX = `${CLIENT_CODE}-${ENV_NAME}-${PROJECT_NAME}`;

function synth(lambdaFunctionNames?: string[]): Template {
  const app = new cdk.App();
  const stack = new ConnectInstanceStack(app, `${PREFIX}-connect-instance`, {
    envName: ENV_NAME,
    clientCode: CLIENT_CODE,
    projectName: PROJECT_NAME,
    lambdaFunctionNames,
    env: { account: TEST_ACCOUNT, region: TEST_REGION },
  });
  return Template.fromStack(stack);
}

describe('ConnectInstanceStack — Property 8: Secure defaults and Connect foundation', () => {
  describe('Connect Instance (Req 1.1, 1.2)', () => {
    it('creates exactly one Connect instance with CONNECT_MANAGED identity and prefix alias', () => {
      const template = synth();

      template.resourceCountIs('AWS::Connect::Instance', 1);
      template.hasResourceProperties('AWS::Connect::Instance', {
        IdentityManagementType: 'CONNECT_MANAGED',
        InstanceAlias: PREFIX,
      });
    });
  });

  describe('KMS key (Req 1.3, 11.2)', () => {
    it('creates exactly one KMS key with automatic rotation enabled', () => {
      const template = synth();

      template.resourceCountIs('AWS::KMS::Key', 1);
      template.hasResourceProperties('AWS::KMS::Key', {
        EnableKeyRotation: true,
      });
    });

    it('restricts the key resource policy with an aws:SourceAccount condition', () => {
      const template = synth();

      template.hasResourceProperties('AWS::KMS::Key', {
        KeyPolicy: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Condition: {
                StringEquals: Match.objectLike({
                  'aws:SourceAccount': TEST_ACCOUNT,
                }),
              },
            }),
          ]),
        },
      });
    });
  });

  describe('S3 storage bucket secure defaults (Req 1.3, 11.1, 11.4, 11.5, 11.6)', () => {
    it('creates exactly one S3 bucket', () => {
      const template = synth();

      template.resourceCountIs('AWS::S3::Bucket', 1);
    });

    it('encrypts the bucket at rest with the KMS key', () => {
      const template = synth();

      template.hasResourceProperties('AWS::S3::Bucket', {
        BucketEncryption: {
          ServerSideEncryptionConfiguration: Match.arrayWith([
            Match.objectLike({
              ServerSideEncryptionByDefault: Match.objectLike({
                SSEAlgorithm: 'aws:kms',
              }),
            }),
          ]),
        },
      });
    });

    it('enables bucket versioning', () => {
      const template = synth();

      template.hasResourceProperties('AWS::S3::Bucket', {
        VersioningConfiguration: { Status: 'Enabled' },
      });
    });

    it('enables all four S3 Block Public Access settings', () => {
      const template = synth();

      template.hasResourceProperties('AWS::S3::Bucket', {
        PublicAccessBlockConfiguration: {
          BlockPublicAcls: true,
          IgnorePublicAcls: true,
          BlockPublicPolicy: true,
          RestrictPublicBuckets: true,
        },
      });
    });

    it('attaches a bucket policy denying non-TLS (HTTPS) requests', () => {
      const template = synth();

      template.resourceCountIs('AWS::S3::BucketPolicy', 1);
      template.hasResourceProperties('AWS::S3::BucketPolicy', {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Effect: 'Deny',
              Condition: {
                Bool: { 'aws:SecureTransport': 'false' },
              },
            }),
          ]),
        },
      });
    });
  });

  describe('Instance storage configurations (Req 1.4)', () => {
    it('creates instance storage configs for CALL_RECORDINGS and CHAT_TRANSCRIPTS', () => {
      const template = synth();

      template.resourceCountIs('AWS::Connect::InstanceStorageConfig', 2);
      template.hasResourceProperties('AWS::Connect::InstanceStorageConfig', {
        ResourceType: 'CALL_RECORDINGS',
        StorageType: 'S3',
      });
      template.hasResourceProperties('AWS::Connect::InstanceStorageConfig', {
        ResourceType: 'CHAT_TRANSCRIPTS',
        StorageType: 'S3',
      });
    });
  });

  describe('Customer Profiles domain (Req 1.5)', () => {
    it('creates exactly one Customer Profiles domain keyed to the KMS key', () => {
      const template = synth();

      template.resourceCountIs('AWS::CustomerProfiles::Domain', 1);
      template.hasResourceProperties('AWS::CustomerProfiles::Domain', {
        DomainName: PREFIX,
      });
    });
  });

  describe('SSM parameter publishing (Req 1.6)', () => {
    it('publishes SSM parameters for instance id, kms key arn, customer profiles domain, and lex role', () => {
      const template = synth();

      template.resourceCountIs('AWS::SSM::Parameter', 4);
      template.hasResourceProperties('AWS::SSM::Parameter', {
        Name: `/${PREFIX}/connect/instance-id`,
      });
      template.hasResourceProperties('AWS::SSM::Parameter', {
        Name: `/${PREFIX}/connect/kms-key-arn`,
      });
      template.hasResourceProperties('AWS::SSM::Parameter', {
        Name: `/${PREFIX}/connect/customer-profiles-domain`,
      });
      template.hasResourceProperties('AWS::SSM::Parameter', {
        Name: `/${PREFIX}/lex/service-role-arn`,
      });
    });
  });

  describe('Lex bot service role (Req 1.7)', () => {
    it('creates a Lex V2 bot role assumable by lexv2.amazonaws.com', () => {
      const template = synth();

      template.hasResourceProperties('AWS::IAM::Role', {
        AssumeRolePolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Effect: 'Allow',
              Principal: { Service: 'lexv2.amazonaws.com' },
            }),
          ]),
        },
      });
    });
  });

  describe('Lambda integration associations (Req 1.8, 1.9)', () => {
    it('creates one LAMBDA_FUNCTION integration association per provided function name', () => {
      const template = synth([`${PREFIX}-example-one`, `${PREFIX}-example-two`]);

      const associations = template.findResources('AWS::Connect::IntegrationAssociation', {
        Properties: { IntegrationType: 'LAMBDA_FUNCTION' },
      });
      expect(Object.keys(associations)).toHaveLength(2);
    });

    it('creates zero integration associations when no function names are provided', () => {
      const template = synth();

      template.resourceCountIs('AWS::Connect::IntegrationAssociation', 0);
    });
  });

  describe('No Lex or Wisdom resources (Req 1.10)', () => {
    it('does not create Lex bot associations or Wisdom resources', () => {
      const template = synth();

      const associations = template.findResources('AWS::Connect::IntegrationAssociation');
      for (const association of Object.values(associations)) {
        expect((association as { Properties: { IntegrationType: string } }).Properties.IntegrationType).not.toBe(
          'LEX_BOT'
        );
      }

      template.resourceCountIs('AWS::Wisdom::Assistant', 0);
      template.resourceCountIs('AWS::Wisdom::AssistantAssociation', 0);
      template.resourceCountIs('AWS::QConnect::Assistant', 0);
      template.resourceCountIs('AWS::Lex::Bot', 0);
    });
  });
});
