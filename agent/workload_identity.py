"""IAM agent and workload identity (preview) in the agent: the credentials that have the identity of the session.

An agent runtime with a workload identity template receives, in a header of every request, an encrypted
context that AgentCore made after it attested the runtime name, the runtime ID and the runtime session ID.
The AgentCore SDK exchanges the context for credentials of the execution role that have the identity of the
session (`GetIAMWorkloadIdentityCredentials`, signed with the credentials of the execution role), and it puts
them in the default credential chain of the AWS SDK: every `boto3.Session()` of this process then has them.

The SDK does this by itself only for an agent that is a `BedrockAgentCoreApp`. This agent has its own HTTP
server, so the server gives the header of a request to the SDK (`capture`). The two functions of the SDK that
it calls have no public name: the image has one exact version of the SDK (requirements.txt).

The microVM also has the credentials of the execution role without the identity. `base_session` gives them.

Only an agent runtime with the setting WORKLOAD_IDENTITY (the stack sets it together with the template) loads
the SDK. The module never returns and never logs the context or a credential.
"""
import os
import time

ENABLED = os.environ.get("WORKLOAD_IDENTITY", "none") != "none"
_sdk, _sdk_error = None, ""
if ENABLED:
    try:   # before a client of the AWS SDK exists: the import puts the credential provider in the credential chain
        from bedrock_agentcore.runtime import workload_identity_credentials as _sdk
    except Exception as error:   # the agent works without the identity, and the answers `status` and `probe` say why
        _sdk_error = f"{type(error).__name__}: {str(error)[:200]}"

import boto3   # noqa: E402
import botocore.session   # noqa: E402

CONTEXT_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Encrypted-Workload-Identity-Context"
PROVIDER = "agentcore-workload-identity"   # the name of the credential provider of the SDK
# What the requests of this microVM said about the identity: for the answers `status`, `probe` and `identity`.
_state = {"setting": os.environ.get("WORKLOAD_IDENTITY", "none"),
          "sdk": "loaded" if _sdk else (f"not loaded: {_sdk_error}" if ENABLED else "not loaded: no setting"),
          "execution_environment": os.environ.get("AWS_EXECUTION_ENV", ""),
          "context_header": "no request yet", "credentials": "not requested"}


def capture(headers, session_id: str | None) -> dict:
    """Give the context of a request to the SDK, and get the credentials with the identity before the request
    does its work. `headers`: the headers of the request. Return the state of the identity of this microVM."""
    context = headers.get(CONTEXT_HEADER)
    _state["context_header"] = "present" if context else "absent"
    if not _sdk or not context:
        return state()
    started = time.perf_counter()
    try:
        needed = _sdk._manager.needs_exchange() or not _sdk._manager.has_context
        _sdk._capture_workload_identity_context(context, session_id)
        _sdk._prepare_workload_identity_credentials()
        _state["credentials"] = "with the identity of the session"
        _state["hook"] = "in the credential chain" if _sdk._hook_installed.is_set() else "not in the credential chain"
        _state["operation"] = ("not available: the credentials of the execution role"
                               if _sdk._manager.unavailable else "available")
        if needed:   # the first request of a session, or credentials near their end: the time of the exchange
            _state["exchange_milliseconds"] = round((time.perf_counter() - started) * 1000, 1)
    except Exception as error:   # the request goes on with the credentials without the identity
        _state["credentials"] = f"not received: {type(error).__name__}: {str(error)[:200]}"
    return state()


def state() -> dict:
    return dict(_state)


def session() -> boto3.Session:
    """A session of the AWS SDK with the default credential chain: the credentials with the identity of the
    session, after a request with a context. Before that, and without a template, the credentials of the role."""
    return boto3.Session()


def base_session() -> boto3.Session:
    """A session of the AWS SDK with the credentials of the execution role that the microVM gives, without the
    identity: the credential chain without the two ways of the AgentCore SDK. The SDK puts its provider in the
    chain, and after the first context it also serves the credentials with the identity to other processes on a
    local address that it writes in the variables of the container credentials."""
    core = botocore.session.Session()
    if _sdk:
        resolver = core.get_component("credential_provider")
        for method in (PROVIDER, "container-role"):
            try:
                resolver.remove(method)
            except Exception:   # not in the chain
                pass
    return boto3.Session(botocore_session=core)
