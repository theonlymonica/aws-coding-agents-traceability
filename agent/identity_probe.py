"""Questions about IAM agent and workload identity (preview), asked from inside a runtime session.

A runtime session of an agent runtime with a workload identity template has two sets of credentials of the
execution role: the credentials with the identity of the session (workload_identity.session) and the
credentials that the microVM gives, without the identity (workload_identity.base_session). The probe makes the
same requests with both, so the test (runtime/tests/run_identity.py) can compare the answers of IAM and the
events of CloudTrail:

  credentials  who the credentials are, and their access key ID (CloudTrail has it in every event)
  tokens       requests for a JWT: the JWT with the tags of the session, a JWT without tags (AWS STS writes
               the identity of the session in it), and a JWT-SVID (the identity is its subject)
  latency      the time of a request for a JWT, for each kind of JWT
  model        one request to the model
  workspace    one session of the Code Interpreter with one command
  chain        sts:AssumeRole of test roles, and what the new session is for IAM
  gateway      MCP requests to a gateway with each kind of JWT

An answer has the claims of a JWT, never the JWT, and never a secret key or a session token.
"""
import base64
import json
import os
import statistics
import time
import uuid

from botocore.config import Config
from botocore.exceptions import ClientError

import workload_identity
from gateway import Gateway

REGION = os.environ.get("AGENTFARM_REGION") or os.environ.get("AWS_REGION", "")
AGENT_ID = os.environ.get("AGENT_ID", "")
AUDIENCE = os.environ.get("AUDIENCE", "")
REPOSITORY = os.environ.get("REPOSITORY", "")
CODE_INTERPRETER_ID = os.environ.get("CODE_INTERPRETER_ID", "")
GATEWAY_URL = os.environ.get("GATEWAY_URL", "")
MODEL_ID = os.environ.get("MODEL_ID", "")
STS_ENDPOINT = f"https://sts.{REGION}.amazonaws.com"
CHAIN_ROLE_PREFIX = "agentfarm-idp-"            # the test roles of a session: <prefix><kind>-<session ID>
CHAIN_ROLES = ("open", "subject", "template", "other")
PARAMETER_PREFIX = "/agentfarm-identity-probe"  # SSM parameters that do not exist: IAM answers before SSM looks
PARAMETERS = ("control", "match", "other", "any")
WITH_IDENTITY, OF_THE_ROLE = "credentials with the identity", "credentials of the role"


def _outcome(call) -> dict:
    try:
        return {"outcome": "SUCCEEDED", **(call() or {})}
    except ClientError as error:
        code = error.response["Error"]["Code"]
        return {"outcome": "DENIED" if "AccessDenied" in code else "FAILED", "error_code": code,
                "message": error.response["Error"]["Message"][:500]}
    except Exception as error:
        return {"outcome": "FAILED", "error_code": type(error).__name__, "message": str(error)[:500]}


def _decoded(token: str) -> dict:
    """The header and the claims of a JWT, without its signature."""
    def part(index: int) -> dict:
        text = token.split(".")[index]
        return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    return {"header": part(0), "claims": part(1), "characters": len(token)}


def _sts(session):
    return session.client("sts", region_name=REGION, endpoint_url=STS_ENDPOINT,
                          config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 2}))


def _tags(session_id: str, repository: str) -> list[dict]:
    return [{"Key": "agent_id", "Value": AGENT_ID}, {"Key": "session_id", "Value": session_id},
            {"Key": "repository", "Value": repository}]


def _requests(session_id: str, repository: str) -> dict:
    """The requests for a JWT: {name: arguments of sts:GetWebIdentityToken}."""
    jwt = {"Audience": [AUDIENCE], "SigningAlgorithm": "ES384", "DurationSeconds": 300}
    svid = {**jwt, "TokenType": "JWT_SVID"}
    return {
        "JWT without tags": {**jwt, "TokenType": "AWSIdentity"},
        "JWT without tags, and no token type in the request": jwt,
        "JWT with the tags of this session": {**jwt, "Tags": _tags(session_id, repository)},
        "JWT with the tags of a different session": {**jwt, "Tags": _tags(str(uuid.uuid4()), repository)},
        "JWT with the tags of this session, and the identity as its subject": {
            **jwt, "Tags": _tags(session_id, repository), "SubjectMode": "OriginIdentity"},
        "JWT-SVID, ES384": svid,
        "JWT-SVID, RS256": {**svid, "SigningAlgorithm": "RS256"},
        "JWT-SVID for a different audience": {**svid, "Audience": ["agentfarm-other"]},
        "JWT-SVID for two audiences": {**svid, "Audience": [AUDIENCE, "agentfarm-other"]},
        "JWT-SVID with the tags of this session": {**svid, "Tags": _tags(session_id, repository)},
        "JWT-SVID with a lifetime of one hour": {**svid, "DurationSeconds": 3600},
    }


def _facts(session) -> dict:
    credentials = session.get_credentials()
    frozen = credentials.get_frozen_credentials() if credentials else None
    return {"access_key_id": frozen.access_key if frozen else None, "method": getattr(credentials, "method", None),
            "caller": _outcome(lambda: {"arn": _sts(session).get_caller_identity()["Arn"]})}


def _statistics(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {"requests": len(ordered), "median_ms": round(statistics.median(ordered), 1),
            "mean_ms": round(statistics.fmean(ordered), 1),
            "p90_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))], 1),
            "min_ms": round(ordered[0], 1), "max_ms": round(ordered[-1], 1)}


def _kinds(requests: dict) -> dict:
    """The kinds of JWT of the latency and gateway parts: {name: (set of credentials, arguments)}."""
    return {
        f"JWT with tags, {OF_THE_ROLE}": (OF_THE_ROLE, requests["JWT with the tags of this session"]),
        f"JWT with tags, {WITH_IDENTITY}": (WITH_IDENTITY, requests["JWT with the tags of this session"]),
        f"JWT without tags, {WITH_IDENTITY}": (WITH_IDENTITY, requests["JWT without tags"]),
        f"JWT-SVID ES384, {WITH_IDENTITY}": (WITH_IDENTITY, requests["JWT-SVID, ES384"]),
        f"JWT-SVID RS256, {WITH_IDENTITY}": (WITH_IDENTITY, requests["JWT-SVID, RS256"]),
    }


def _latency(rounds: int, session_id: str, repository: str, sessions: dict) -> dict:
    """The time of a request for a JWT. The kinds take turns in every round, so a slow minute of the network is
    in the samples of every kind. Two ways: one client for all requests (the connection stays open), and a new
    client for every request, as the agent makes its requests (a new connection for every JWT)."""
    requests = _requests(session_id, repository)
    kinds = _kinds(requests)
    clients = {name: _sts(session) for name, session in sessions.items()}
    result, usable = {"rounds": rounds, "one client": {}, "a new client for every request": {}}, []
    for kind, (credentials, arguments) in kinds.items():   # the first request opens the connection
        first = _outcome(lambda: clients[credentials].get_web_identity_token(**arguments) and {})
        if first["outcome"] == "SUCCEEDED":
            usable.append(kind)
        else:
            result["one client"][kind] = result["a new client for every request"][kind] = {"not measured": first}
    if not usable:
        return result
    samples = {way: {kind: [] for kind in usable} for way in ("one client", "a new client for every request")}
    for index in range(rounds):
        for kind in usable[index % len(usable):] + usable[:index % len(usable)]:
            credentials, arguments = kinds[kind]
            started = time.perf_counter()
            clients[credentials].get_web_identity_token(**arguments)
            samples["one client"][kind].append((time.perf_counter() - started) * 1000)
            if index < max(8, rounds // 2):
                started = time.perf_counter()
                _sts(sessions[credentials]).get_web_identity_token(**arguments)
                samples["a new client for every request"][kind].append((time.perf_counter() - started) * 1000)
    for way, by_kind in samples.items():
        for kind, values in by_kind.items():
            if values:
                result[way][kind] = _statistics(values)
    return result


def _model(session) -> dict:
    def call() -> dict:
        answer = session.client("bedrock-runtime", region_name=REGION, config=Config(read_timeout=60)).converse(
            modelId=MODEL_ID, messages=[{"role": "user", "content": [{"text": "Answer with the one word: ready"}]}],
            inferenceConfig={"maxTokens": 16})
        return {"request_id": answer["ResponseMetadata"]["RequestId"], "stop_reason": answer.get("stopReason")}
    return _outcome(call)


def _workspace(session) -> dict:
    def call() -> dict:
        client = session.client("bedrock-agentcore", region_name=REGION)
        started = client.start_code_interpreter_session(
            codeInterpreterIdentifier=CODE_INTERPRETER_ID, name="identity-probe", sessionTimeoutSeconds=300)
        try:
            answer = client.invoke_code_interpreter(
                codeInterpreterIdentifier=CODE_INTERPRETER_ID, sessionId=started["sessionId"],
                name="executeCommand", arguments={"command": "echo ready"})
            events = [event for event in answer["stream"]]
            result = next((event["result"] for event in events if "result" in event), {})
            return {"workspace_session": started["sessionId"],
                    "stdout": ((result.get("structuredContent") or {}).get("stdout") or "")[:80]}
        finally:
            client.stop_code_interpreter_session(codeInterpreterIdentifier=CODE_INTERPRETER_ID,
                                                 sessionId=started["sessionId"])
    return _outcome(call)


def _mcp(url: str, token: str) -> dict:
    """MCP requests to a gateway with one JWT: does the gateway accept the JWT, and does the broker."""
    gateway = Gateway(url, token)
    status, body = gateway.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                              "clientInfo": {"name": "agentfarm-identity-probe", "version": "1.0.0"}})
    answer = {"initialize": {"http_status": status, **({} if status == 200 else {"response": json.dumps(body)[:300]})}}
    if status == 200:
        gateway.rpc("notifications/initialized", notification=True)
        status, body = gateway.rpc("tools/list")
        tools = (body or {}).get("result", {}).get("tools", []) if isinstance(body, dict) else []
        answer["tools/list"] = {"http_status": status, "tools": len(tools)}
        called = json.dumps(gateway.call_tool("broker___describe_stack", {}), default=str)
        answer["tools/call describe_stack"] = json.loads(called) if len(called) <= 900 else {"shortened": called[:900]}
    return answer


def _chained(credentials: dict, session_id: str, gateways: list[str]) -> dict:
    """What a session of a test role is for IAM: who it is, which conditions on the identity are true for it
    (SSM parameters that do not exist: `ParameterNotFound` is an answer of SSM, so IAM allowed the request),
    whether it gets a JWT of the identity, and what a gateway and the broker answer to that JWT."""
    import boto3
    session = boto3.Session(aws_access_key_id=credentials["AccessKeyId"], aws_secret_access_key=credentials["SecretAccessKey"],
                            aws_session_token=credentials["SessionToken"])
    ssm = session.client("ssm", region_name=REGION)

    def parameter(name: str) -> dict:
        try:
            ssm.get_parameter(Name=f"{PARAMETER_PREFIX}/{session_id}/{name}")
            return {"iam": "ALLOWED", "answer": "the parameter exists"}
        except ClientError as error:
            code = error.response["Error"]["Code"]
            return {"iam": "ALLOWED" if code == "ParameterNotFound" else "DENIED" if "AccessDenied" in code else code,
                    "answer": code}
    result = {"access_key_id": credentials["AccessKeyId"],
              "caller": _outcome(lambda: {"arn": _sts(session).get_caller_identity()["Arn"]}),
              "conditions": {name: parameter(name) for name in PARAMETERS}}
    for title, kind in (("JWT-SVID, ES384", "JWT_SVID"), ("JWT without tags", "AWSIdentity")):
        token = {}

        def call(kind=kind, token=token) -> dict:
            token["value"] = _sts(session).get_web_identity_token(
                Audience=[AUDIENCE], SigningAlgorithm="ES384", DurationSeconds=300, TokenType=kind)["WebIdentityToken"]
            return _decoded(token["value"])
        result[title] = _outcome(call)
        if token.get("value") and gateways:
            result[title]["gateways"] = {url: _mcp(url, token["value"]) for url in gateways}
    return result


def _chain(session_id: str, sessions: dict, wait_seconds: int, gateways: list[str]) -> dict:
    """sts:AssumeRole of the test roles of a session, with each set of credentials. `session_id`: the session of
    the roles, which is this session or, for a negative case, a different session. The test makes the roles after
    the session starts, so the probe waits for them."""
    identity_sts = _sts(sessions[WITH_IDENTITY])
    account = identity_sts.get_caller_identity()["Account"]
    roles = {kind: f"arn:aws:iam::{account}:role/{CHAIN_ROLE_PREFIX}{kind}-{session_id}" for kind in CHAIN_ROLES}
    deadline, waited = time.time() + wait_seconds, 0
    while time.time() < deadline:   # the role without a condition on the identity: every session of the role gets it
        try:
            _sts(sessions[OF_THE_ROLE]).assume_role(RoleArn=roles["open"], RoleSessionName="idp-wait")
            break
        except ClientError:
            waited += 1
            time.sleep(4)
    time.sleep(15 if wait_seconds else 0)   # the roles with a condition are as new as the first
    result = {"roles": roles, "waited_requests": waited, "sessions": {}}
    for name, session in sessions.items():
        short = "identity" if name == WITH_IDENTITY else "role"
        result["sessions"][name] = {}
        for kind, role in roles.items():
            def call(role=role, kind=kind) -> dict:
                answer = _sts(session).assume_role(RoleArn=role, RoleSessionName=f"idp-{short}-{kind}")
                return {"assumed_role": answer["AssumedRoleUser"]["Arn"],
                        "session": _chained(answer["Credentials"], session_id, gateways if kind == "open" else [])}
            result["sessions"][name][kind] = _outcome(call)
    return result


def _gateway(urls: list[str], session_id: str, repository: str, sessions: dict) -> dict:
    """MCP requests to a gateway with each kind of JWT: does the gateway accept the JWT, and does the broker."""
    kinds, result = _kinds(_requests(session_id, repository)), {}
    for url in urls:
        result[url] = {}
        for kind, (credentials, arguments) in kinds.items():
            try:
                token = _sts(sessions[credentials]).get_web_identity_token(**arguments)["WebIdentityToken"]
            except ClientError as error:
                result[url][kind] = {"no JWT": error.response["Error"]["Code"]}
                continue
            result[url][kind] = _mcp(url, token)
    return result


def run(session_id: str | None, repository: str, parameters: dict, log=lambda *a, **k: None) -> dict:
    """The parts that `parameters` names: {"tokens": true, "latency_rounds": 30, "model": true, "workspace": true,
    "chain": {"wait_seconds": 120, "roles_of": <session ID>, "gateway": [...]}, "gateway": [<address of a gateway>, ...]}."""
    session_id, repository = session_id or "", repository or REPOSITORY
    sessions = {WITH_IDENTITY: workload_identity.session(), OF_THE_ROLE: workload_identity.base_session()}
    result = {"runtime_session_id": session_id, "agent_id": AGENT_ID, "identity": workload_identity.state(),
              "time": int(time.time()),
              "credentials": {name: _facts(session) for name, session in sessions.items()}}
    log("identity_probe", part="credentials", identity=result["identity"])
    if parameters.get("tokens"):
        result["tokens"] = {
            name: {title: _outcome(lambda arguments=arguments, session=session: _decoded(
                _sts(session).get_web_identity_token(**arguments)["WebIdentityToken"]))
                for title, arguments in _requests(session_id, repository).items()}
            for name, session in sessions.items()}
    if parameters.get("latency_rounds"):
        result["latency"] = _outcome(lambda: _latency(
            max(1, min(200, int(parameters["latency_rounds"]))), session_id, repository, sessions))
    if parameters.get("model") and MODEL_ID:
        result["model"] = {name: _model(session) for name, session in sessions.items()}
    if parameters.get("workspace") and CODE_INTERPRETER_ID:
        result["workspace"] = {name: _workspace(session) for name, session in sessions.items()}
    if parameters.get("gateway"):
        urls = parameters["gateway"] if isinstance(parameters["gateway"], list) else [GATEWAY_URL]
        result["gateway"] = _outcome(lambda: _gateway([str(url) for url in urls], session_id, repository, sessions))
    if isinstance(parameters.get("chain"), dict):
        result["chain"] = _outcome(lambda: _chain(
            str(parameters["chain"].get("roles_of") or session_id), sessions,
            max(0, min(300, int(parameters["chain"].get("wait_seconds", 0)))),
            [str(url) for url in parameters["chain"].get("gateway") or []]))
    log("identity_probe", part="end", parts=sorted(key for key in result if key not in ("identity", "credentials")))
    return result
