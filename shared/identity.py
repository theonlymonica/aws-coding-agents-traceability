"""Verification of the JWT of a session. The broker has a copy of this module in its package.

The settings are in `config.json`, a file of the signed package (infra/config.py writes it before the
signature). The module reads no setting from an environment variable: a change of the function
configuration cannot change the issuer, the audience or the roles that the code accepts.
"""
import base64
import json
import re
from pathlib import Path

import jwt
from botocore.config import Config

CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())
ISSUER = CONFIG["issuer"]
AUDIENCE = CONFIG["audience"]
# The role that requests the JWT of an agent has the name <prefix><agent_id>: the execution role of the agent
# runtime of the agent (Amazon Bedrock AgentCore Runtime).
TOKEN_ROLE_PREFIX = CONFIG["token_role_prefix"]
ACCOUNT = CONFIG["account"]
REGION = CONFIG["region"]
REPOSITORIES = set(CONFIG["repositories"].values())   # {use case: repository}

STS_NAMESPACE = "https://sts.amazonaws.com/"
# IAM agent and workload identity: the agents whose agent runtime has an identity. The identity of a session:
#   spiffe://<trust domain>/<Region>/bedrock-agentcore/runtime/<runtime name>/<runtime ID>/<runtime session ID>
# {"issuer", "provider_arn", "trust_domain", "runtimes": {runtime name: agent ID}}, or no setting.
# AWS STS writes the identity in a JWT that the credentials with the identity request: the claim
# `origin_identity` of its namespace. That JWT has the role as its subject, and the identity of the session.
# With the setting `jwt_svid` (the trial of the JWT-SVID only) the function also accepts a JWT-SVID: a JWT of the
# provider whose subject is the identity. A JWT-SVID has no role and no template: a different template of the
# provider can give the same subject to a different agent runtime, and the function cannot see it.
WORKLOAD_IDENTITY = CONFIG.get("workload_identity") or {}
JWT_SVID = bool(WORKLOAD_IDENTITY.get("jwt_svid"))
SESSION_IDENTITY = re.compile(
    r"spiffe://(?P<trust_domain>[^/]+)/(?P<region>[a-z0-9-]+)/bedrock-agentcore/runtime/"
    r"(?P<runtime_name>[A-Za-z0-9_]+)/(?P<runtime_id>[A-Za-z0-9_-]+)/(?P<session_id>[^/]+)")
# Agent ID: the characters that sts:AssumeRole allows in SourceIdentity, without the characters "+=,".
AGENT_ID_PATTERN = re.compile(r"[A-Za-z0-9_.@-]{2,40}")
# Session ID: the UUID that the session starter makes. Also part of a stack name, of a branch name and of ARNs.
SESSION_ID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# Settings for every AWS client of the function: the Region of the package, and no endpoint from the
# environment (AWS_ENDPOINT_URL, AWS_ENDPOINT_URL_<SERVICE>).
AWS = {"region_name": REGION, "config": Config(ignore_configured_endpoint_urls=True)}

_jwks = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks.json")
_identity_jwks = jwt.PyJWKClient(f"{WORKLOAD_IDENTITY['issuer']}/.well-known/jwks.json") if JWT_SVID else None


class Rejected(Exception):
    pass


def _unverified_claims(token: str) -> dict:
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims if isinstance(claims, dict) else {}


def unverified_ids(token: str) -> dict:
    """IDs that a rejected token claims. For the log only, never for a decision."""
    try:
        claims = _unverified_claims(token)
        if STS_NAMESPACE not in claims:   # a JWT-SVID: the subject says the agent runtime and the session
            return {"unverified_subject": str(claims.get("sub"))[:256]}
        if "origin_identity" in claims[STS_NAMESPACE]:
            return {"unverified_subject": str(claims.get("sub"))[:256],
                    "unverified_identity": str(claims[STS_NAMESPACE]["origin_identity"].get("subject"))[:256]}
        tags = claims[STS_NAMESPACE]["request_tags"]
        return {"unverified_agent_id": str(tags.get("agent_id"))[:64],
                "unverified_session_id": str(tags.get("session_id"))[:64]}
    except Exception:
        return {}


def _session_of(subject, runtime_role: str | None = None) -> dict:
    """The agent and the session of the identity of a runtime session. `runtime_role`: the role that requested
    the JWT, which must be the execution role of the agent runtime of that agent."""
    found = SESSION_IDENTITY.fullmatch(subject) if isinstance(subject, str) else None
    if not found or found["trust_domain"] != WORKLOAD_IDENTITY["trust_domain"] or found["region"] != REGION:
        raise Rejected("the identity is not the identity of a runtime session of this system")
    agent_id = WORKLOAD_IDENTITY["runtimes"].get(found["runtime_name"])
    if not agent_id or not AGENT_ID_PATTERN.fullmatch(agent_id):
        raise Rejected("the identity is not the identity of the agent runtime of an agent")
    if not SESSION_ID_PATTERN.fullmatch(found["session_id"]):
        raise Rejected("missing or invalid session ID in the identity")
    if runtime_role is not None and runtime_role != f"arn:aws:iam::{ACCOUNT}:role/{TOKEN_ROLE_PREFIX}{agent_id}":
        raise Rejected("the sub claim is not the role of the agent")
    return {"agent_id": agent_id, "session_id": found["session_id"], "repository": None,
            "agent_runtime_id": found["runtime_id"]}


def _verified_session_identity(token: str) -> dict:
    """The agent and the session of a valid JWT-SVID of a runtime session. AWS STS takes the subject from the
    session of the role, and AgentCore attested its parts: the token has no value that the agent selected. The
    JWT-SVID has no repository: the session table has the repository of the session."""
    try:
        key = _identity_jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token, key, algorithms=["ES384"], issuer=WORKLOAD_IDENTITY["issuer"], audience=AUDIENCE,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]})
    except jwt.PyJWTError as error:
        raise Rejected(f"invalid token: {error}") from error
    return {**_session_of(claims["sub"]), "token": "JWT-SVID", "jti": str(claims["jti"]), "exp": int(claims["exp"])}


def verified_identity(token: str) -> dict:
    """Return {"agent_id", "session_id", "repository", "jti", "exp"} from a valid JWT of the role of an agent, or
    from a valid JWT-SVID of a runtime session (then with "agent_runtime_id", and without a repository)."""
    try:
        issuer = _unverified_claims(token).get("iss")
    except Exception as error:
        raise Rejected("invalid token: not a JWT") from error
    if JWT_SVID and issuer == WORKLOAD_IDENTITY["issuer"]:   # which keys verify the token; no decision
        return _verified_session_identity(token)
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token, key,
            algorithms=["ES384"],
            issuer=ISSUER,
            audience=AUDIENCE,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]},
        )
    except jwt.PyJWTError as error:
        raise Rejected(f"invalid token: {error}") from error
    namespace = claims.get(STS_NAMESPACE)
    origin = namespace.get("origin_identity") if isinstance(namespace, dict) else None
    if WORKLOAD_IDENTITY and origin is not None:
        # The credentials with the identity of a runtime session requested the JWT. AWS STS wrote the identity, and
        # AgentCore attested its parts: the agent and the session come from it, and the tags of the request have
        # no part. The subject is the role that requested the JWT: the execution role of the agent of the identity.
        if (not isinstance(origin, dict) or origin.get("issuer") != WORKLOAD_IDENTITY["provider_arn"]
                or origin.get("subject_type") != "workload"):
            raise Rejected("the identity of the token is not an identity of the provider of this system")
        return {**_session_of(origin.get("subject"), claims["sub"]), "token": "JWT with the identity of the session",
                "jti": str(claims["jti"]), "exp": int(claims["exp"])}
    tags = namespace.get("request_tags") if isinstance(namespace, dict) else None
    tags = tags if isinstance(tags, dict) else {}
    agent_id, session_id, repository = tags.get("agent_id"), tags.get("session_id"), tags.get("repository")
    if not isinstance(agent_id, str) or not AGENT_ID_PATTERN.fullmatch(agent_id):
        raise Rejected("missing or invalid agent_id claim")
    if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
        raise Rejected("missing or invalid session_id claim")
    if not isinstance(repository, str) or repository not in REPOSITORIES:
        raise Rejected("missing or invalid repository claim")
    # Every agent has its own role. The role of a different agent cannot speak for this agent.
    if claims["sub"] != f"arn:aws:iam::{ACCOUNT}:role/{TOKEN_ROLE_PREFIX}{agent_id}":
        raise Rejected("the sub claim is not the role of the agent")
    # The agent runtime of this agent has an identity: its sessions say who they are with the identity, not with tags.
    if agent_id in (WORKLOAD_IDENTITY.get("runtimes") or {}).values():
        raise Rejected("a session of this agent needs a token with the identity of the session")
    return {"agent_id": agent_id, "session_id": session_id, "repository": repository,
            "jti": str(claims["jti"]), "exp": int(claims["exp"])}


def session_key(identity: dict) -> str:
    """The key of the session of a verified JWT in the session table: <agent_id>/<session_id>. The session
    starter writes the session with this key."""
    return f"{identity['agent_id']}/{identity['session_id']}"
