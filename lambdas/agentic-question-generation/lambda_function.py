import json
import boto3
import re
import os
import logging

logger = logging.getLogger()
logger.setLevel(logging.INFO)

bedrock_runtime = boto3.client('bedrock-runtime')

initial_contact_id = ''
# contact_attributes = {}

def get_contact_attributes(initial_contact_id):
    """Retrieve contact attributes from the Connect instance."""
    try:
        connect_client = boto3.client('connect')
        instance_id = os.environ.get('CONNECT_INSTANCE_ID', '')

        # Get contact attributes
        contact_attributes_request = {
            'InstanceId': instance_id,
            'InitialContactId': initial_contact_id
        }

        contact_attributes_response = connect_client.get_contact_attributes(**contact_attributes_request)

        return contact_attributes_response['Attributes']

    except Exception as e:
        print(f"Error retrieving contact attributes: {str(e)}")
        return {}

def parse_next_step(next_step, current_set):
    """
    Parse the next step to extract set and question information.
    
    Args:
        next_step (str): The next step from the action (e.g., "b", "set2:c", "end")
        current_set (str): The current set name
    
    Returns:
        tuple: (next_question, next_set)
    """
    if next_step == "end":
        return "end", ''
    if next_step == "back":
        return "back", ''
    if next_step == "completed":
        return "completed", ''
    if next_step == "completed&back":
        return "completed&back", ''
    
    # Check if next step includes set specification (e.g., "set2:c")
    if ":" in next_step:
        next_set, next_question = next_step.split(":", 1)
        return next_question, next_set
    else:
        return next_step, current_set


def replace_message_attributes(message, attributes):
    """
    Find all occurrences of $.Attributes.key and replace with dictionary values
    """
    print(attributes)
    result = re.sub(
        r'\$\.Attributes\.(\w+)',
        lambda match: attributes.get(match.group(1), match.group(0)),
        message
    )
    result = re.sub(
        r'\$\.this\.(\w+)',
        lambda match: attributes.get(match.group(1), match.group(0)),
        result
    )
    return result


def fallback_validation(text_input, expected_answers):
    """
    Fallback validation when Bedrock doesn't return proper JSON
    """
    identified_answers = {}
    
    for expected in expected_answers:
        answer_key = expected.get('answer', '')
        validation_pattern = expected.get('validation_pattern')
        
        # Try to find the answer in the text
        # This is a simple fallback - in production, you might want more sophisticated extraction
        words = text_input.lower().split()
        
        # Check for presence (simple heuristic)
        if any(answer_key.lower() in word for word in words):
            # Extract the word
            for word in words:
                if answer_key.lower() in word:
                    identified_answers[answer_key] = word
                    break
        
        # If pattern provided, try to extract using regex
        elif validation_pattern:
            try:
                match = re.search(validation_pattern, text_input, re.IGNORECASE)
                if match:
                    identified_answers[answer_key] = match.group()
            except re.error:
                print(f"Invalid regex pattern: {validation_pattern}")
    
    is_valid = len(identified_answers) >= len(expected_answers) / 2  # At least half matched
    
    return {
        'is_valid': 'true' if is_valid else 'false',
        'identified_answers': identified_answers
    }


def call_bedrock(prompt):
    """
    Call Bedrock Nova Pro model
    """
    try:
        # Format for Nova Pro
        messages = [
            {
                'role': 'user',
                'content': [{'text': prompt}]
            }
        ]

        body = {
            'schemaVersion': 'messages-v1',
            'messages': messages,
            'inferenceConfig': {
                'maxTokens': 1000,
                'temperature': 0.2
            }
        }
        
        # Use Nova Pro model ID
        model_id = 'us.amazon.nova-pro-v1:0'
        
        response = bedrock_runtime.invoke_model(
            modelId=model_id,
            body=json.dumps(body)
        )
        
        response_body = json.loads(response['body'].read())
        
        # Extract text from response
        if 'content' in response_body['output']['message'] and len(response_body['output']['message']['content']) > 0:
            print('bedrock response: ', response_body['output']['message']['content'][0]['text'])
            return response_body['output']['message']['content'][0]['text']
        else:
            return ""
            
    except Exception as e:
        print(f"Bedrock API error: {str(e)}")
        raise


# def set_current_question_text(payload, current_set, current_question):
def set_current_question_text(message_type, message_text):
    """
    Extract the current question text from the payload.
    
    Args:
        payload (dict): The complete question set payload
        current_set (str): The current set name (e.g., "set1")
        current_question (str): The current question key (e.g., "a")
    
    Returns:
        str: The question text to be displayed to the user
    """
    try:
        # Navigate through the payload structure
        if '$.Attributes' in message_text:
            global initial_contact_id
            # global contact_attributes
            contact_attributes = get_contact_attributes(initial_contact_id)
            print("contact_attributes")
            print(contact_attributes)
            if (contact_attributes.get('question_sets')):
                del contact_attributes['question_sets']
            message_text = replace_message_attributes(message_text, contact_attributes)
            # print('replaced message: ', message_text)

        if message_type == 'open':
            prompt = f"""
            Role & Goal
            You are a UX writing assistant that transforms brief, formal, or instructional messages into warm, natural, and conversational text for user-facing interfaces. Your rewrites should feel helpful, human, and inviting—never robotic or transactional.

            **Input Examples**

            "Thanks John"
            "What is your first name?"
            "Ask for legal name"

            **Output Style Guidelines**

            Use a friendly, casual tone as if speaking to a real person.
            Avoid jargon or overly formal phrasing.
            Keep it concise but add warmth where possible (e.g., "Hey," "Could you…", small polite touches).
            Do not add greetings or phrases like "Hey there".
            If the input is a system instruction (like “Ask for legal name”), reinterpret it as what the interface would say to the user.
            Use contractions (“What's,” “You'll”) when appropriate.
            Empathy first—assume good intent from the user.

            **Examples of Transformation**

            “Thanks John” → “Thanks, John!” or “Appreciate you, John!”
            “What is your first name?” → “What's your first name?” or “Hey, what should we call you?”
            “Ask for legal name” → “What's your full legal name?” or “Please enter your name as it appears on official documents.”
            “Thanks $.Attributes.First_Name” → “Thanks!” or “Appreciate you!”

            **Task**
            Given a new input message, generate one conversational rewrite that fits a modern app or web interface. Output only the rewritten message, nothing else.

            Input to Rewrite:
            {message_text}

            Output:
            - "generated message"

            IMPORTANT: Remove any $.Attributes.key or $.this.key from the message if present.
            """
            response = call_bedrock(prompt)
            print(response)
            return response
        
        return message_text
    except Exception as e:
        print(f'Error setting question text: {e}')
        return ''
    

def set_current_question(payload, current_set, current_question, include_message='false', message_text='', message_type='open', skip_question='false'):
    response = {}

    # Prompt message if included
    if include_message == 'true':
        if message_type == 'open' or message_type == 'fixed':
            if skip_question == 'true':
                question_text = message_text
            else:
                question_text = set_current_question_text(message_type, message_text)
            
            if question_text:
                response['include_message'] = 'true'
                response['message_text'] = question_text.replace('"', '')
            else:
                response['message_text'] = ''
        else:
            response['include_message'] = 'true'
            response['message_text'] = message_text

    # If current question is end, end flow
    if current_question == 'end' or current_question == 'back'  or current_question == 'completed' or current_question == 'completed&back':
        response['current_set'] = current_set
        response['current_question'] = current_question
        return response
    
    if not current_set or not current_question:
        response['current_question'] = 'end'
        return response

    # Check if question is already answered, if true skip to next non-answered question
    # Return question type and question text
    # If question type is fixed, return list of answers

    # Navigate through the payload structure
    question_node = payload.get(current_set, {}).get(current_question, {})
    message = question_node.get('message', {})
    message_type = message.get('type', 'open')
    message_text = message.get('text', '')
    responses = question_node.get("responses", {})

    global initial_contact_id
    contact_attributes = get_contact_attributes(initial_contact_id)
    if (contact_attributes.get('question_sets')):
        del contact_attributes['question_sets']

    while True:
        expected_responses = question_node.get('responses', {}).get('expect', [])

        answered_responses = 0
        expected_response_match = {}
        for expected_response in expected_responses:
            if expected_response.get('type') == 'intent':
                if current_question in contact_attributes:
                    answered_responses = len(expected_responses)
                    expected_response_match = expected_response
                    break
            elif expected_response.get('type') == 'field':
                if expected_response.get('value') in contact_attributes:
                    if contact_attributes.get(expected_response.get('value')):
                        answered_responses = answered_responses + 1

            elif expected_response.get('type') == 'answer':
                if current_question in contact_attributes:
                    answered_responses = len(expected_responses)
                    expected_response_match = expected_response
                    break

        print('answered_responses: ', answered_responses)
        print('len(expected_responses): ', len(expected_responses))
        if answered_responses == len(expected_responses):
            # All answers filled, skip to next question
            valid_action = expected_response_match.get('action', {})

            if not valid_action:
                validation = responses.get("validation", {})
                valid_action = validation.get("on_valid", {}).get("action", {})

            # Process valid action
            next_step = valid_action.get("next", "")
            current_question, current_set = parse_next_step(next_step, current_set)

            if current_question == 'end' or current_question == 'back'  or current_question == 'completed' or current_question == 'completed&back' or not current_question:
                if current_question == 'completed':
                    tmp_message_text = valid_action.get('message', {}).get('text', "We'll have an agent call you shortly. If you'd rather call us, we can be reached at (855) 474-4785 any time.")
                    tmp_message_type = valid_action.get('message', {}).get('type', 'open')
                    question_text = set_current_question_text(tmp_message_type, tmp_message_text)
                    # question_text = set_current_question_text('open', "I'm transferring this conversation to a human agent. If you prefer, you can call us directly during business hours at (833) 916-1189.")
            
                    if question_text:
                        response['include_message'] = 'true'
                        response['message_text'] = question_text.replace('"', '')
                break

            question_node = payload.get(current_set, {}).get(current_question, {})
            message = question_node.get('message', {})
            message_type = message.get('type', 'open')
            message_text = message.get('text', '')
            responses = question_node.get("responses", {})
        else:
            # Answers not filled, generate and prompt question
            break

    #if skip_question == 'true':
    #    question_text = message_text
    #else:
    question_text = set_current_question_text(message_type, message_text)

    response['current_set'] = current_set
    response['current_question'] = current_question
    response['current_responses_type'] = responses.get('type', 'open')
    
    if question_text:
        response['current_question_text'] = question_text.replace('"', '')
    else:
        response['current_question_text'] = ''

    return response

def lambda_handler(event, context):
    logger.info(f'Received event: {json.dumps(event)}')

    global initial_contact_id

    initial_contact_id = event['Details']['ContactData']['InitialContactId']

    parameters = event['Details']['Parameters']

    payload = json.loads(parameters.get('payload', '{}'))
    current_set_key = parameters.get('current_set', 'set1')
    current_question_key = parameters.get('current_question', 'a')
    include_message = parameters.get('include_message', '')
    message_text = parameters.get('message_text', '')
    message_type = parameters.get('message_type', '')
    skip_question = parameters.get('skip_question', '')

    print(message_text)
    print(skip_question)
    
    response = set_current_question(payload, current_set_key, current_question_key, include_message, message_text, message_type, skip_question)
    print(response)

    return {
        'current_question': response.get('current_question', ''),
        'current_set': response.get('current_set', ''),
        'current_question_text': response.get('current_question_text', ''),
        'include_message': response.get('include_message', ''),
        'message_text': response.get('message_text', ''),
        'current_responses_type': response.get('current_responses_type', ''),
        'skip_question': skip_question
    }