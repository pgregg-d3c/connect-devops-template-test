"""
D3Clarity Connect Assistant - Update Session Data Lambda Function
Copyright (c) 2025 D3Clarity, LLC. All rights reserved.

Optimized for low-latency session data updates with sessionArn pass-through.
"""
import json
import os
import boto3
from botocore.exceptions import ClientError

# Initialize clients outside handler for connection reuse
qconnect = boto3.client('qconnect')
connect = boto3.client('connect')

# Cache environment variables at module load
AI_ASSISTANT_ID = os.environ.get('AI_ASSISTANT_ID')
CONNECT_INSTANCE_ID = os.environ.get('CONNECT_INSTANCE_ID')

# Reserved keys that should not be added to session data
RESERVED_KEYS = frozenset(['AI_ASSISTANT_ID', 'CONNECT_INSTANCE_ID', 'contactId', 'sessionArn'])

def log(level, message, data=None):
    """Structured logging to CloudWatch."""
    entry = {'level': level, 'message': message}
    if data:
        entry['params'] = data
    print(json.dumps(entry))

def handler(event, context):
    """
    Lambda handler optimized for low latency.
    
    Supports sessionArn pass-through to avoid describe_contact API call.
    Returns STRING_MAP format for Connect compatibility.
    """
    try:
        # Extract required data (workshop format)
        contact_id = event['Details']['ContactData']['ContactId']
        parameters = event['Details']['Parameters']
        
        # Get assistant ID (parameter override or env var)
        assistant_id = parameters.get('AI_ASSISTANT_ID') or AI_ASSISTANT_ID
        if not assistant_id:
            return {
                'status': 'error',
                'errorType': 'ValidationError',
                'errorMessage': 'AI_ASSISTANT_ID not found'
            }
        
        # Build key-value pairs (single pass, filtered)
        kvps = [
            {'key': k, 'value': {'stringValue': str(v)}}
            for k, v in parameters.items()
            if k not in RESERVED_KEYS and v
        ]
        
        if not kvps:
            log('WARN', 'No key-value pairs to update')
            return {
                'status': 'success',
                'message': 'No data to update'
            }
        
        log('INFO', 'Updating session data', {
            'assistantId': assistant_id,
            'kvpCount': len(kvps),
            'keys': [kvp['key'] for kvp in kvps]
        })
        
        # Optimized path: use sessionArn if provided, else call API
        session_arn = parameters.get('sessionArn')
        if session_arn:
            log('INFO', 'Using sessionArn from parameter (optimized path)')
        else:
            log('INFO', 'SessionArn not provided, calling describe_contact')
            contact = connect.describe_contact(
                ContactId=contact_id,
                InstanceId=CONNECT_INSTANCE_ID
            )
            session_arn = contact['Contact']['WisdomInfo']['SessionArn']
        
        # Extract session ID from ARN
        session_id = session_arn.split('/')[-1]
        
        # Update session data
        qconnect.update_session_data(
            assistantId=assistant_id,
            sessionId=session_id,
            data=kvps
        )
        
        log('INFO', 'Session data updated successfully')
        return {
            'status': 'success',
            'message': 'Session data updated',
            'updatedCount': str(len(kvps))
        }
        
    except KeyError as e:
        log('ERROR', 'Missing required field', {'error': str(e)})
        return {
            'status': 'error',
            'errorType': 'ValidationError',
            'errorMessage': f'Missing required field: {e}'
        }
    except ClientError as e:
        log('ERROR', 'AWS API error', {'error': str(e)})
        return {
            'status': 'error',
            'errorType': 'AWSAPIError',
            'errorMessage': str(e)
        }
    except Exception as e:
        log('ERROR', 'Unexpected error', {'error': str(e)})
        return {
            'status': 'error',
            'errorType': 'UnexpectedError',
            'errorMessage': str(e)
        }
