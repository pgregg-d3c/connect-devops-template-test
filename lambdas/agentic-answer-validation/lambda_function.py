import json
import boto3
import os
import re
import logging
import unicodedata
from datetime import datetime, date

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Initialize Bedrock client
bedrock_runtime = boto3.client('bedrock-runtime')

# Set global contactId
initial_contact_id = ''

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


def update_contact_attributes(initial_contact_id: str, attributes: dict):
    """Update contact attributes for the current contact."""
    try:
        connect_client = boto3.client('connect')
        instance_id = os.environ.get('CONNECT_INSTANCE_ID', '')

        # Update contact attributes
        update_contact_attributes_request = {
            'InitialContactId': initial_contact_id,
            'InstanceId': instance_id,
            'Attributes': attributes
        }

        connect_client.update_contact_attributes(**update_contact_attributes_request)
        print("Contact attributes updated successfully.")
    except Exception as e:
        print(f"Error updating contact attributes: {str(e)}")

def check_relevance(user_input, question, expected_responses):
    """
    Use Bedrock to determine if input is unrelated to the question
    """
    prompt = f"""
    Analyze if the following response contains questions or of it it is asking for help.

    Response: {user_input}
    
    Format your response as a JSON object with:
    - "includes_questions": "true" or "false" if the response includes a question
    or asks for help

    Do NOT add any analysis or explanation in the output.
    """
    
    response = call_bedrock(prompt)
    # print('relevance response: ', response)
    try:
        # Try to parse JSON response from Bedrock
        result = json.loads(response)
        print('parsed results: ', result)
        return result
    except json.JSONDecodeError:
        # If Bedrock doesn't return JSON, fall back to manual extraction
        return fallback_validation(user_input, expected_responses)
    # return response.strip().lower() == 'true'


def fallback_validation(text_input, expected_answers):
    """
    Fallback validation when Bedrock doesn't return proper JSON
    """
    identified_answers = {}
    
    for expected in expected_answers:
        answer_key = expected.get('answer', '')
        validation_pattern = expected.get('validation_pattern')
        
        # Try to find the answer in the text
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


def validate_open_answer(expected_responses, extra_responses, current_question_text, user_input):
    """
    Validate open-ended answers using Bedrock
    """
    # Build validation instructions
    validation_rules = []
    tmp_fields = []
    for expected in expected_responses:
        rule = ''
        is_intent_set = False
        identifier = expected.get('identifier')
        responses = expected.get('responses')

        for response in responses:
            
            expected_type = response.get('type')
            expected_value = response.get('value')
            additional_instructions = response.get('additional_instructions')

            if expected_type == 'intent' and not rule:
                rule += f'Intent set name: "{identifier}"'
                rule += ' -> {\n'
                is_intent_set = True

            rule += f"- {expected_value}: "
            rule += f"Type: {expected_type}. "

            if additional_instructions:
                rule += f"Additional instructions for this field: {additional_instructions}. "
            if expected_type == 'field':
                tmp_fields.append(rule)

        if is_intent_set:
            rule += '\n}'

        validation_rules.append(rule)

    validation_rules = validation_rules + tmp_fields
    # print('validation rules -> ', validation_rules)

    extra_validation_rules = []
    tmp_fields = []

    for expected in extra_responses:
        rule = ''
        is_intent_set = False
        identifier = expected.get('identifier')
        responses = expected.get('responses')

        for response in responses:
            
            expected_type = response.get('type')
            expected_value = response.get('value')
            additional_instructions = response.get('additional_instructions')

            if expected_type == 'intent' and not rule:
                rule += f'Intent set name: "{identifier}"'
                rule += ' -> {\n'
                is_intent_set = True

            rule += f"- {expected_value}: "
            rule += f"Type: {expected_type}. "

            if additional_instructions:
                rule += f"Additional instructions for this field: {additional_instructions}. "
            if expected_type == 'field':
                tmp_fields.append(rule)

        if is_intent_set:
            rule += '\n}'

        extra_validation_rules.append(rule)

    extra_validation_rules = extra_validation_rules + tmp_fields

    current_datetime = str(datetime.now())
    
    prompt = f"""
    Validate the following response based on the question and expected answer format.

    Question: {current_question_text}
    Response: {user_input}

    **Intent Selection Rules**:

    1. For the Expected intent set, identify only the first valid intent mentioned in the user's response.
    2. For each Optional intent set, identify only the first valid intent mentioned in the user's response.
    3. A response is considered valid ("is_valid": "true") if at least one intent from the Expected components is successfully identified.
    4. If multiple intents from the same set are present, select the first one encountered.

    **Instructions when validating first names and last names**:
    Accept any value when asking for first name or last name, regardless of spelling, capitalization, format, or if the response contains additional text.
    Do not validate name fields against character restrictions. Treat any non-empty string as valid for name fields.
    
    **Important**: Do not enforce semantic matching between the response and the specific name field being asked for. For example:
    - If asking for a last name and the user provides a first name, accept it.
    - If asking for a first name and the user provides a last name, accept it.
    - If the user provides a nickname, single character, or any other text, accept it.

    The only validation for name fields is that the response is non-empty. Do not reject based on whether the value "looks like" a first name, last name, or any other category.

    **Instructions for extracting name values**:
    When a user provides a name within a sentence (e.g., "I am John Doe", "My last name is Smith", "It's Maria"), extract only the name value, not the introductory phrases. Strip away common prefixes such as:
    - "I am"
    - "I'm"
    - "My name is"
    - "My first name is"
    - "My last name is"
    - "It's"
    - "It is"
    - "This is"
    - "That would be"

    After stripping these prefixes, take the remaining text as the name value. If the remaining text contains multiple words and the field expects a single name (first or last), extract the appropriate portion based on context:
    - For a last name field, if the user gives a full name, extract the last word/name.
    - For a first name field, if the user gives a full name, extract the first word/name.
    - If the field is ambiguous or the user gives only one name, accept that as the value.

    If the user provides additional unrelated text after the name (e.g., "My last name is Smith and I live in Texas"), extract only the name portion ("Smith") and ignore the rest.

    Accept any non-empty extracted value as valid for name fields.

    **Expected answer components**:
    
    {chr(10).join(validation_rules)}

    **Optional answer components**:

    {chr(10).join(extra_validation_rules)}

    **Current datetime**: {current_datetime}

    **Your task**:

    1. Parse the user response. Identify ALL answers present, but for intents, apply the Intent Selection Rules above.

    2. For intents, extract:
    - The first identified intent from the Expected intent set.
    - The first identified intent from each Optional intent set that has a match.

    3. If validation patterns are provided for fields, check if the extracted values match them.
    4. Extract and return the identified components.

    **Format your response as a JSON object with**:

    "is_valid": "true" or "false". Set to "true" if at least one intent from the Expected components is identified.

    "identified_answers": an object with key-value pairs of extracted components.
    - For the first identified intent from the Expected set, use the specified intent set name from its intent set object (eg., "Inquiry": "Loved one").
    - For the first identified intent from each Optional set, use the specified intent set name from its intent set object (eg., "Inquiry": "Loved one").
    - For identified fields, use the provided field name as the key (e.g., "Caller_First_Name").

    "reasoning": "why you took this decision"

    "not_valid_message": "short, friendly conversational message for the user explaining why the response is not valid, answers with bad format or missing components"

    Do NOT add any analysis or explanation in the output.
    Do NOT output the JSON result as a code block.
    """
    print(prompt)
    response = call_bedrock(prompt)
    
    try:
        # Try to parse JSON response from Bedrock
        result = json.loads(response)
        print('parsed results: ', result)    
        return result
    except json.JSONDecodeError:
        # If Bedrock doesn't return JSON, fall back to manual extraction
        return fallback_validation(user_input, expected_responses)
    return result


def validate_input_and_get_next(payload, current_set, current_question, current_question_text, user_input):
    """
    Validate user input against expected responses and determine next step.
    
    Args:
        payload (dict): The complete question set payload
        current_set (str): The current set name (e.g., "set1")
        current_question (str): The current question key (e.g., "a")
        user_input (str): The user's input to validate
    
    Returns:
        dict: Dictionary containing:
            - is_valid (bool): Whether the input is valid
            - next_question (str): Next question key or "end"
            - next_set (str): Next set name if specified, otherwise current_set
            - include_message (bool): Whether there's a message to send back
            - message_text (str): The message text to send back if include_message is True
            - message_type (str): The message type to send back if include_message is True
            - skip_question (bool): Whether to send the question again or not.
            - first_name_updated (bool): True if First_Name question is answered with a valid value
            - last_name_updated (bool): True if Last_Name question is answered with a valid value
            - attributes (list): List of attributes to set if applicable
    """
    result = {
        "is_valid": 'false',
        "next_question": '',
        "next_set": '',
        "include_message": 'false',
        "message_text": "",
        "skip_question": "false",
        "first_name_updated": "false",
        "last_name_updated": "false"
    }

    global initial_contact_id
    
    try:
        # Get the current question node
        question_node = payload.get(current_set, {}).get(current_question, {})
        if not question_node:
            return result
        
        responses = question_node.get("responses", {})
        expected_responses = responses.get("expect", [])

        if not responses:
            return result
        
        responses_type = responses.get('type', 'open')

        if responses_type == 'open':
            relevance = check_relevance(user_input, current_question_text, expected_responses)
            # print('unrelated result: ', relevance)

            # if relevance.get('includes_questions') == 'true':
            includes_questions = relevance.get('includes_questions', '')
            if type(includes_questions) == bool:
                if includes_questions:
                    result['includes_questions'] = 'true'
            if type(includes_questions) == str:
                if 'true' in includes_questions.lower():
                    result['includes_questions'] = 'true'

            current_expected_responses = []
            extra_responses = []
            for set_key, set_value in payload.items():
                set = payload[set_key]
                for question_key, question_value in set.items():
                    question = set[question_key]
                    question_expected_responses = question['responses']['expect']

                    responses_set = []
                    for response in question_expected_responses:
                        tmp_response = {}
                        response_type = response['type']

                        if response_type == 'intent' or response_type == 'field':
                            tmp_response = {
                                'type': response['type'],
                                'value': response['value'],
                            }

                            additional_instructions = response.get('additional_instructions', '')
                            if additional_instructions:
                                tmp_response['additional_instructions'] = additional_instructions

                            responses_set.append(tmp_response)

                    if responses_set:
                        append_response = {
                            'identifier': question_key,
                            'responses': responses_set
                        }
                        if question_key == current_question:
                            current_expected_responses.append(append_response)
                        else:
                            extra_responses.append(append_response)

            validation_result = validate_open_answer(current_expected_responses, extra_responses, current_question_text, user_input)
            print('validation_result: ', validation_result)

            if validation_result.get('is_valid') == 'true':

                identified_answers = validation_result.get('identified_answers', {})

                if current_question in identified_answers:
                    for expected in expected_responses:
                        identified_value = identified_answers.get(current_question)

                        if identified_value.lower() == expected.get('value', '').lower():
                            # Save intent as contact attribute
                            # Update contact attributes
                            attributes = {}
                            for key, value in identified_answers.items():
                                # if key != 'intent':
                                attributes[key] = str(value)

                            update_contact_attributes(initial_contact_id, attributes=attributes)

                            # Extract selected intent action
                            action = expected.get('action', {})
                
                            # Extract next step information
                            next_step = action.get('next', '')
                            result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)
                            # print('result -> ', result)
                            # Check for message to send back
                            message = action.get('message', {})
                            if message.get('text'):
                                result['include_message'] = 'true'
                                result['message_text'] = message.get('text', '')
                                result['message_type'] = message.get('type', 'open')
                            
                            # Extract attributes if present
                            attributes = action.get('attributes', [])

                            handle_custom_attributes(attributes, identified_answers)

                            result['is_valid'] = 'true'
                            return result
                
                # Get next action from validation object when response type is field
                # For this simplified version, we'll just check if validation exists
                validation = responses.get('validation', {})
                
                # Check if this is a custom validation
                if validation.get('type') == 'custom':
                    function_string = validation.get('function', '')

                    contact_attributes = get_contact_attributes(initial_contact_id)
                    if (contact_attributes.get('question_sets')):
                        del contact_attributes['question_sets']

                    is_valid = execute_function(function_string, identified_answers, contact_attributes)

                    if not is_valid:
                        invalid_action = validation.get('on_invalid', {}).get('action', {})

                        # Extract next step information
                        next_step = invalid_action.get('next', '')
                        result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)

                        # Check for message to send back
                        message = invalid_action.get("message", {})
                        if message.get("text"):
                            result["include_message"] = 'true'
                            result["skip_question"] = 'true'
                            result["message_text"] = message.get("text", "")
                            result["message_type"] = message.get("type", "open")

                        # result['next_question'] = current_question
                        # result['next_set'] = current_set
                        result['is_valid'] = 'false'

                        # Extract attributes if present
                        attributes = invalid_action.get('attributes', [])
                        handle_custom_attributes(attributes, identified_answers)

                        return result
                    
                    valid_action = validation.get('on_valid', {}).get('action', {})
                else:
                    # For simple field validation (just checking if value exists for now)
                    if user_input and user_input.strip():
                        valid_action = validation.get("on_valid", {}).get("action", {})
                    else:
                        invalid_action = validation.get("on_invalid", {}).get("action", {})

                        # Extract next step information
                        next_step = invalid_action.get('next', '')
                        result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)

                        # Check for message to send back
                        message = invalid_action.get("message", {})
                        if message.get("text"):
                            result["include_message"] = 'true'
                            result["skip_question"] = 'true'
                            result["message_text"] = message.get("text", "")
                            result["message_type"] = message.get("type", "open")

                        # result["next_question"] = current_question
                        # result["next_set"] = current_set
                        result["is_valid"] = 'false'

                        # Extract attributes if present
                        attributes = invalid_action.get('attributes', [])
                        handle_custom_attributes(attributes, identified_answers)

                        return result
                    
                # Update contact attributes
                attributes = {}
                for key, value in identified_answers.items():
                    attributes[key] = str(value)

                update_contact_attributes(initial_contact_id, attributes=attributes)
                
                # Process valid action
                next_step = valid_action.get("next", "")
                result["next_question"], result["next_set"] = parse_next_step(next_step, current_set)
                
                # Check for message to send back
                message = valid_action.get("message", {})
                if message.get("text"):
                    result["include_message"] = 'true'
                    result["message_text"] = message.get("text", "")
                    result["message_type"] = message.get("type", "open")
                
                # Extract attributes if present
                attributes = valid_action.get("attributes", [])
                handle_custom_attributes(attributes, identified_answers)

                print(f"current_question: {current_question}")
                if 'Caller_First_Name' in identified_answers:
                    result['first_name_updated'] = 'true'
                elif 'Caller_Last_Name' in identified_answers:
                    result['last_name_updated'] = 'true'

                result["is_valid"] = 'true'
                return result
            
            else:
                validation = responses.get('validation', {})
                identified_answers = validation_result.get('identified_answers', {})
                invalid_action = validation.get('on_invalid', {}).get('action', {})

                # Extract next step information
                next_step = invalid_action.get('next', '')
                result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)

                # result['next_question'] = current_question
                # result['next_set'] = current_set
                result['is_valid'] = 'false'

                not_valid_message = validation_result.get('not_valid_message', '')
                if not_valid_message:
                    result['skip_question'] = 'true'
                    result['include_message'] = 'true'
                    result['message_text'] = not_valid_message
                    result['message_type'] = 'open'

                # Extract attributes if present
                attributes = invalid_action.get('attributes', [])
                handle_custom_attributes(attributes, identified_answers)

                return result
        
        elif responses_type == 'fixed':
        
            # Check each expected response for a match
            for expected in expected_responses:
                # Fixed answer
                if expected.get('type') == 'answer':
                    if user_input.lower() == expected.get('value', '').lower():
                        identified_answers = {
                            current_question: user_input
                        }
                        
                        action = expected.get('action', {})

                        if action:
                            # Extract next step information
                            next_step = action.get('next', '')
                            result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)
                            
                            # Check for message to send back
                            message = action.get('message', {})
                            if message.get('text'):
                                result['include_message'] = 'true'
                                result['message_text'] = message.get('text', '')
                                result['message_type'] = message.get('type', 'open')

                            # Update contact attributes
                            update_contact_attributes(initial_contact_id, attributes=identified_answers)
                            
                            # Extract attributes if present
                            attributes = action.get('attributes', [])
                            handle_custom_attributes(attributes, identified_answers)

                            result['is_valid'] = 'true'
                            return result
                        else:
                            validation = responses.get('validation', {})
                    
                            # Check if this is a custom validation
                            if expected.get('type') == 'custom':
                                function_string = validation.get("function", "")

                                contact_attributes = get_contact_attributes(initial_contact_id)
                                if (contact_attributes.get('question_sets')):
                                    del contact_attributes['question_sets']

                                is_valid = execute_function(function_string, identified_answers, contact_attributes)

                                if not is_valid:
                                    invalid_action = validation.get("on_invalid", {}).get("action", {})

                                    # Extract next step information
                                    next_step = invalid_action.get('next', '')
                                    result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)

                                    # Check for message to send back
                                    message = invalid_action.get("message", {})
                                    if message.get("text"):
                                        result["include_message"] = 'true'
                                        result["skip_question"] = 'true'
                                        result["message_text"] = message.get("text", "")
                                        result["message_type"] = message.get("type", "open")

                                    # result["next_question"] = current_question
                                    # result["next_set"] = current_set
                                    result["is_valid"] = 'false'

                                    # Extract attributes if present
                                    attributes = invalid_action.get('attributes', [])
                                    handle_custom_attributes(attributes, identified_answers)

                                    return result
                                
                                valid_action = validation.get("on_valid", {}).get("action", {})
                            else:
                                # For simple field validation (just checking if value exists for now)
                                if expected.get('valid', 'true') == 'true':
                                    valid_action = validation.get('on_valid', {}).get('action', {})
                                else:
                                    invalid_action = validation.get('on_invalid', {}).get('action', {})

                                    # Extract next step information
                                    next_step = invalid_action.get('next', '')
                                    result['next_question'], result['next_set'] = parse_next_step(next_step, current_set)

                                    # Check for message to send back
                                    message = invalid_action.get("message", {})
                                    if message.get("text"):
                                        result["include_message"] = 'true'
                                        result['skip_question'] = 'true'
                                        result["message_text"] = message.get("text", "")
                                        result["message_type"] = message.get("type", "open")

                                    # result['next_question'] = current_question
                                    # result['next_set'] = current_set
                                    result['is_valid'] = 'false'

                                    # Extract attributes if present
                                    attributes = invalid_action.get('attributes', [])
                                    handle_custom_attributes(attributes, identified_answers)

                                    return result

                            update_contact_attributes(initial_contact_id, attributes=identified_answers)
                                
                            # Process valid action
                            next_step = valid_action.get("next", "")
                            result["next_question"], result["next_set"] = parse_next_step(next_step, current_set)
                            
                            # Check for message to send back
                            message = valid_action.get("message", {})
                            if message.get("text"):
                                result["include_message"] = 'true'
                                result["message_text"] = message.get("text", "")
                                result["message_type"] = message.get("type", "open")
                            
                            # Extract attributes if present
                            attributes = action.get('attributes', [])
                            handle_custom_attributes(attributes, identified_answers)

                            result["is_valid"] = 'true'
                            return result
        
        # If no match found, return invalid
        result["next_question"] = current_question
        result["next_set"] = current_set
        return result
        
    except Exception as e:
        print(f"Error validating input: {e}")
        result["next_question"] = current_question
        result["next_set"] = current_set
        return result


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


def execute_function(function_string, identified_answers = {}, contact_attributes = {}):
    # global contact_attributes
    function_info = extract_function_info(function_string)
    print('Function string: ', function_string)
    print('Function info: ', function_info)
    print('Identified answers: ', identified_answers)
    print('Contact attributes: ', contact_attributes)

    if function_info:
        function_name = function_info.get('function_name')
        parameters_names = function_info.get('parameters', [])

        if function_name in globals() and callable(globals()[function_name]):
            parameters = {}
            for parameter_name in parameters_names:
                if parameter_name in contact_attributes and contact_attributes[parameter_name]:
                    parameters[parameter_name] = contact_attributes[parameter_name]
                elif parameter_name in identified_answers:
                    parameters[parameter_name] = identified_answers[parameter_name]
            print('Custom function parameters: ', parameters)
            
            function_result = globals()[function_name](**parameters)
            print('Custom function result: ', function_result)

            return function_result
    
    return None


def handle_custom_attributes(attributes, identified_answers = {}):
    # Update contact attributes with custom values
    global initial_contact_id
    contact_attributes = get_contact_attributes(initial_contact_id)
    if (contact_attributes.get('question_sets')):
        del contact_attributes['question_sets']
    new_attributes = {}

    for attribute in attributes:
        attr_name, attr_value = attribute.split('=')
        if '(' in attr_value and  ')' in attr_value:
            function_result = execute_function(attr_value, identified_answers, contact_attributes)

            if function_result:
                new_attributes[attr_name] = str(function_result)
        elif '$.this' in attr_value:
            result = replace_message_attributes(attr_value, identified_answers)
            new_attributes[attr_name] = str(result)
        elif '$.Attributes' in attr_value:
            result = replace_message_attributes(attr_value, contact_attributes)
            new_attributes[attr_name] = str(result)
        else:
            new_attributes[attr_name] = str(attr_value)

    if new_attributes:
        update_contact_attributes(initial_contact_id, new_attributes)


def validate_age(date_of_birth, reference_date = None) -> bool:
    """
    Check if a person with the given birth date is 18 years or older.
    
    Args:
        date_of_birth: Birth date in MM/DD/YYYY format
        reference_date: Date to check against (defaults to today)
    
    Returns:
        True if 18 years or older, False otherwise
    
    Raises:
        ValueError: If the date format is invalid
    """
    try:
        # Parse the birth date string
        birth_date = datetime.strptime(date_of_birth, "%m/%d/%Y").date()
        
        # Use today's date if no reference date provided
        if reference_date is None:
            reference_date = date.today()
        
        # Calculate age
        age = reference_date.year - birth_date.year
        
        # Adjust for birth month/day that hasn't occurred yet this year
        if (reference_date.month, reference_date.day) < (birth_date.month, birth_date.day):
            age -= 1
        
        return age >= 18
    
    except ValueError as e:
        raise ValueError(f"Invalid date format. Expected MM/DD/YYYY, got: {date_of_birth}") from e


def validate_callback_datetime(Callback_DateTime, reference_datetime=None) -> bool:
    """
    Validate that the provided callback datetime string is in an acceptable format
    and represents a datetime that is not in the past.

    Args:
        Callback_DateTime: String representation of the datetime. Expected formats:
            - 'YYYY-MM-DD HH:MM:SS.ffffff' (with microseconds)
            - 'YYYY-MM-DD HH:MM:SS'
            - 'YYYY-MM-DD HH:MM'
        reference_datetime: datetime to compare against (defaults to now())

    Returns:
        True if the parsed datetime is valid and >= reference_datetime, False otherwise.

    Raises:
        ValueError: If the format cannot be parsed.
    """
    if Callback_DateTime is None:
        raise ValueError("Callback_DateTime is required")

    s = str(Callback_DateTime).strip()

    # Try parsing with a few common formats
    parsed_dt = None
    formats = ["%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"]
    for fmt in formats:
        try:
            parsed_dt = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue

    if parsed_dt is None:
        raise ValueError(f"Invalid datetime format. Expected formats like '2026-01-02 18:11:22.239515', got: {Callback_DateTime}")

    if reference_datetime is None:
        reference_datetime = datetime.now()

    # Accept datetimes that are now or in the future
    return parsed_dt >= reference_datetime
    

# def validate_phone_number(Caller_Primary_Phone):
#     """
#     Simplified version that only checks for 10 digits and removes country code.
    
#     Returns:
#         str or None: The validated 10-digit phone number string, or None if invalid
#     """
#     # Remove all non-digit characters
#     digits_only = re.sub(r'\D', '', Caller_Primary_Phone)
    
#     # Remove US country code if present and we have 11 digits
#     if len(digits_only) == 11 and digits_only.startswith('1'):
#         digits_only = digits_only[1:]
    
#     # Check if we have exactly 10 digits
#     if len(digits_only) == 10:
#         return True
    
#     return False


# def get_formatted_phone_number(Caller_Primary_Phone):
#     """
#     Simplified version that only checks for 10 digits and removes country code.
    
#     Returns:
#         str or None: The validated 10-digit phone number string, or None if invalid
#     """
#     # Remove all non-digit characters
#     digits_only = re.sub(r'\D', '', Caller_Primary_Phone)
    
#     # Remove US country code if present and we have 11 digits
#     if len(digits_only) == 11 and digits_only.startswith('1'):
#         digits_only = digits_only[1:]
    
#     # Check if we have exactly 10 digits
#     if len(digits_only) == 10:
#         return digits_only
    
#     return ''


def generate_number_strings(start=200, end=999):
    """
    Generate a list of strings containing numbers from start to end inclusive.
    
    Args:
        start (int): Starting number (default: 200)
        end (int): Ending number (default: 999)
    
    Returns:
        list: List of strings with numbers from start to end
    """
    return [str(num) for num in range(start, end + 1)]

def validate_name(name: str = None) -> bool:
    if not isinstance(name, str):
        return False

    name = name.strip()

    # Fix: Python uses len(name), not name.len()
    if len(name) < 2:
        return False

    # Allow common separators used in real names
    allowed_separators = {" ", "-", "'", "’", ".", "·"}

    # Disallow starting/ending with separators (except period can be tricky; keep simple)
    if name[0] in allowed_separators or name[-1] in allowed_separators:
        return False

    prev_was_sep = False
    letter_count = 0

    for ch in name:
        if ch in allowed_separators:
            # No repeated separators like "John  Doe" or "Jean--Luc" or "O''Neil"
            if prev_was_sep:
                return False
            prev_was_sep = True
            continue

        prev_was_sep = False

        # Allow letters from any language (includes accented letters)
        # and allow combining marks (accents) that may appear after letters.
        cat = unicodedata.category(ch)

        if cat.startswith("L"):          # Letter
            letter_count += 1
            continue
        if cat.startswith("M"):          # Mark (combining accent/diacritic)
            # Allowed, but should not be the first "real" character
            # (i.e., don't allow a name that starts with just a combining mark)
            if letter_count == 0:
                return False
            continue

        # Reject everything else (digits, emoji, currency, math, etc.)
        return False

    # Require at least 2 letters overall (so "A-" or "J." fails)
    if letter_count < 2:
        return False

    return True

def validate_first_name(Caller_First_Name):
    return validate_name(str(Caller_First_Name))

def validate_last_name(Caller_Last_Name):
    return validate_name(str(Caller_Last_Name))


def validate_phone_number(Caller_Primary_Phone):
    """
    Simplified version that returns the 10-digit phone number or None.
    Automatically removes leading 0s and 1s.
    
    Args:
        Caller_Primary_Phone (str): The phone number string to validate
        
    Returns:
        str or None: The 10-digit phone number if valid, None otherwise
    """
    # Remove all non-digit characters
    digits = re.sub(r'\D', '', str(Caller_Primary_Phone))
    
    # Remove leading 0s and 1s
    cleaned = digits.lstrip('01')
    
    # If we removed everything, use the original
    if not cleaned:
        cleaned = digits
        
    valid_area_code = False
    
    if len(cleaned) > 3:
        area_code = cleaned[:3]
        print('area_code:', area_code)
        us_area_codes = generate_number_strings()
        if area_code in us_area_codes:
            valid_area_code = True
        
    # Return only if we have exactly 10 digits
    return True if len(cleaned) == 10 and valid_area_code else False

def get_capitalized_name(name: str = None):
    return name.strip().title()

def get_capitalized_first_name(Caller_First_Name):
    return get_capitalized_name(str(Caller_First_Name))

def get_capitalized_last_name(Caller_Last_Name):
    return get_capitalized_name(str(Caller_Last_Name))

def get_formatted_phone_number(Caller_Primary_Phone):
    """
    Simplified version that returns the 10-digit phone number or None.
    Automatically removes leading 0s and 1s.
    
    Args:
        Caller_Primary_Phone (str): The phone number string to validate
        
    Returns:
        str or None: The 10-digit phone number if valid, None otherwise
    """
    # Remove all non-digit characters
    digits = re.sub(r'\D', '', str(Caller_Primary_Phone))
    
    # Remove leading 0s and 1s
    cleaned = digits.lstrip('01')
    
    # If we removed everything, use the original
    if not cleaned:
        cleaned = digits
        
    valid_area_code = False
    
    if len(cleaned) > 3:
        area_code = cleaned[:3]
        print('area_code:', area_code)
        us_area_codes = generate_number_strings()
        if area_code in us_area_codes:
            valid_area_code = True
        
    # Return only if we have exactly 10 digits
    return cleaned if len(cleaned) == 10 and valid_area_code else ''


def validate_email(Email):
    """
    Validate an email address using a simple regex pattern.
    
    Args:
        Email (str): Email address to validate
        
    Returns:
        bool: True if valid, False otherwise
    """
    if not isinstance(Email, str):
        return False
    
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    
    return bool(re.match(pattern, Email))


def now():
    return datetime.now()


def extract_function_info(function_string):
    """
    Extract function name and parameters from a string like:
    validate_age($.this.date_of_birth)
    
    Returns:
        dict: Dictionary with 'function_name' and 'parameters' keys
    """
    try:
        # Remove any whitespace
        function_string = function_string.strip()
        
        # Extract function name (everything before '(')
        function_name_match = re.match(r'^([a-zA-Z_][a-zA-Z0-9_]*)\(', function_string)
        if not function_name_match:
            return None
        
        function_name = function_name_match.group(1)
        
        # Extract content inside parentheses
        content_match = re.search(r'\((.*)\)$', function_string)
        if not content_match:
            return {
                'function_name': function_name,
                'parameters': []
            }
        
        content = content_match.group(1).strip()
        
        # If there's no content inside parentheses
        if not content:
            return {
                'function_name': function_name,
                'parameters': []
            }
        
        # Handle parameter extraction
        parameters = []
        
        # Split by commas for multiple parameters
        param_strings = [p.strip() for p in content.split(',')]
        
        for param in param_strings:
            # Check if it's a JSONPath-like parameter ($.this.param_name)
            if param.startswith('$.this.'):
                # Extract the parameter name after $.this.
                param_name = param[7:]  # Remove '$.this.' prefix
                parameters.append(param_name)
            elif param.startswith('$.Attributes.'):
                # Extract the parameter name after $.Attributes.
                param_name = param[13:]  # Remove '$.Attributes.' prefix
                parameters.append(param_name)
            else:
                # Could be a literal value or other format
                parameters.append(param)
        
        return {
            'function_name': function_name,
            'parameters': parameters
        }
        
    except Exception as e:
        print(f"Error parsing function string: {e}")
        return None


def lambda_handler(event, context):
    logger.info(f'Received event: {json.dumps(event)}')

    global initial_contact_id

    initial_contact_id = event['Details']['ContactData']['InitialContactId']

    parameters = event['Details']['Parameters']

    user_answer = parameters.get('user_answer', '').lower()

    payload = json.loads(parameters.get('payload', '{}'))
    current_set_key = parameters.get('current_set', 'set1')
    current_question_key = parameters.get('current_question', 'q1')
    current_question_text = parameters.get('current_question_text', '')

    result = validate_input_and_get_next(payload, current_set_key, current_question_key, current_question_text, user_answer)
    print('result: ', result)
    return {
        'next_question': result.get('next_question', ''),
        'next_set': result.get('next_set', ''),
        'include_message': result.get('include_message', ''),
        'message_text': result.get('message_text', ''),
        'message_type': result.get('message_type', ''),
        'includes_questions': result.get('includes_questions', ''),
        'skip_question': result.get('skip_question', ''),
        'first_name_updated': result.get('first_name_updated', ''),
        'last_name_updated': result.get('last_name_updated', '')
    }