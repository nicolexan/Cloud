"""Cognito Pre sign-up trigger: only allowlisted emails may create an account.

ALLOWED_USERS is a JSON object of {email: slug}, injected by Terraform from a GitHub secret.
Raising an exception makes Cognito reject the sign-up; the app's callback receives
error_description="PreSignUp failed with error Not authorized."
"""
import json
import os


def _allowed_emails():
    users = json.loads(os.environ.get("ALLOWED_USERS", "{}"))
    return {email.strip().lower() for email in users}


def lambda_handler(event, context):
    attrs = event.get("request", {}).get("userAttributes", {})
    email = (attrs.get("email") or "").strip().lower()

    if not email or email not in _allowed_emails():
        # Don't echo the email back: the message is visible to the person signing in.
        raise Exception("Not authorized.")

    # Federated (Google) users: Google already verified the address.
    if event.get("triggerSource") == "PreSignUp_ExternalProvider":
        event["response"]["autoConfirmUser"] = True
        event["response"]["autoVerifyEmail"] = True

    return event
