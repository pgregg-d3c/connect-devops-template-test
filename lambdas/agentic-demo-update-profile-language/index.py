"""
D3Clarity Update Customer Profile Language Lambda Function
Copyright (c) 2025 D3Clarity, LLC. All rights reserved.

Updates customer profile language preference in Amazon Connect Customer Profiles.
"""
import json
import os
import boto3
from botocore.exceptions import ClientError

# Initialize Customer Profiles client
customer_profiles = boto3.client('customer-profiles')

# Cache environment variables
DOMAIN_NAME = os.environ.get('CUSTOMER_PROFILES_DOMAIN')

def log(level, message, data=None):
    """Structured logging to CloudWatch."""
    entry = {'level': level, 'message': message}
    if data:
        entry['params'] = data
    print(json.dumps(entry))

def lambda_handler(event, context):
    """
    Lambda handler to update customer profile language.
    
    Expected event format (from Connect):
    {
      "Details": {
        "ContactData": {
          "ContactId": "...",
          "CustomerEndpoint": {
            "Address": "+1234567890"
          }
        },
        "Parameters": {
          "ProfileId": "...",
          "PreferredLanguage": "en-US"
        }
      }
    }
    
    Returns STRING_MAP format for Connect compatibility.
    """
    log('INFO', 'Lambda invoked', {'event': event})
    
    try:
        # Extract parameters
        parameters = event.get('Details', {}).get('Parameters', {})
        profile_id = parameters.get('ProfileId')
        language = parameters.get('PreferredLanguage')  # FIXED: Changed from 'Language' to 'PreferredLanguage'
        
        if not profile_id:
            return {
                'status': 'error',
                'errorType': 'ValidationError',
                'errorMessage': 'ProfileId is required'
            }
        
        if not language:
            return {
                'status': 'error',
                'errorType': 'ValidationError',
                'errorMessage': 'PreferredLanguage is required'
            }
        
        if not DOMAIN_NAME:
            return {
                'status': 'error',
                'errorType': 'ConfigurationError',
                'errorMessage': 'CUSTOMER_PROFILES_DOMAIN not configured'
            }
        
        log('INFO', 'Updating profile language', {
            'profileId': profile_id,
            'language': language,
            'domain': DOMAIN_NAME
        })
        
        # Update customer profile with preferred_language attribute
        response = customer_profiles.update_profile(
            DomainName=DOMAIN_NAME,
            ProfileId=profile_id,
            PartyType='INDIVIDUAL',
            Attributes={
                'preferred_language': language
            }
        )
        
        log('INFO', 'Profile updated successfully', {
            'profileId': response.get('ProfileId')
        })
        
        return {
            'status': 'success',
            'message': 'Profile language updated',
            'profileId': response.get('ProfileId'),
            'language': language
        }
        
    except ClientError as e:
        error_code = e.response.get('Error', {}).get('Code', 'Unknown')
        error_message = e.response.get('Error', {}).get('Message', str(e))
        
        log('ERROR', 'AWS API error', {
            'errorCode': error_code,
            'errorMessage': error_message
        })
        
        return {
            'status': 'error',
            'errorType': 'AWSAPIError',
            'errorCode': error_code,
            'errorMessage': error_message
        }
        
    except Exception as e:
        log('ERROR', 'Unexpected error', {'error': str(e)})
        return {
            'status': 'error',
            'errorType': 'UnexpectedError',
            'errorMessage': str(e)
        }
