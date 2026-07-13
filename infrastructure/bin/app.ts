#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { ConnectInstanceStack } from '../lib/stacks/connect-instance-stack';

const region = process.env.AWS_REGION ?? 'us-east-1';
const clientCode = process.env.CLIENT_CODE ?? 'd3c';
const projectName = process.env.PROJECT_NAME ?? 'connect';
const stage = process.env.STAGE ?? 'dev';
const account = process.env.CDK_DEFAULT_ACCOUNT ?? process.env.AWS_ACCOUNT_ID;

const prefix = `${clientCode}-${stage}-${projectName}`;

const app = new cdk.App();

new ConnectInstanceStack(app, `${prefix}-connect-instance`, {
  stackName: `${prefix}-connect-instance`,
  envName: stage,
  clientCode,
  projectName,
  env: {
    account,
    region,
  },
});
