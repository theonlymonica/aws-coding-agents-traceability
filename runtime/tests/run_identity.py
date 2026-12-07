"""IAM agent and workload identity (preview): what the identity of a runtime session is for IAM and for CloudTrail.

The agent runtime of an agent of the list WORKLOAD_IDENTITY_AGENTS has a workload identity template: every
runtime session has credentials of the execution role with an identity,

  spiffe://<account>.aws.internal/<Region>/bedrock-agentcore/runtime/<runtime name>/<runtime ID>/<session ID>

and also the credentials of the execution role that the microVM gives, without the identity. The probe of the
agent (agent/identity_probe.py) makes the same requests with both. The script starts the sessions, makes the
test resources, and reads the log files of the trail:

  session A        a session of the agent, started by the session starter: the JWT requests, the time of a JWT
                   request, one request to the model, one workspace session, requests to the gateways, and
                   sts:AssumeRole of the test roles of the session. The session stays active until its expiry
                   time: the second agent runtimes send JWTs with its ID to the gateways
  session B        a different session of the same agent: it asks for the test roles of session A
  second runtimes  agent runtimes that the script makes with the execution role of the agent, invoked with the
                   ID of session A: with the template of the system, with a second template of the same
                   definition, and with a template whose path pattern is the text of the identity of the agent
                   runtime of the agent
  CloudTrail       the events of the credentials of session A, and where they name the agent and the session

The test roles of session A (the probe finds them by name), all with the execution role as the principal:

  open      no condition
  subject   aws:OriginIdentity/Subject is the identity of session A, and aws:OriginIdentity/Issuer the provider
  template  the same, and aws:OriginIdentity/WorkloadIdentityTemplateArn is the template of the system
  other     the identity of a session that does not exist

Each test role allows ssm:GetParameter on four names that do not exist, each with one condition on the
identity (`ParameterNotFound`: IAM allowed the request), and every JWT of AWS STS. The session of the role
`open` sends its JWTs to the gateways: a JWT that a role other than the execution role requested.

The script deletes the test roles, the second agent runtimes and the test templates at the end, also when a
check fails. It changes no resource of the stack.

Usage: python runtime/tests/run_identity.py [--agent <agent ID>] [--rounds <n>] [--no-runtimes] [--no-trail]
       python runtime/tests/run_identity.py --trail <record>     (read the log files again for a record)
       (writes evidence/runtime/identity-<start time>.json)
"""
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from infra import names  # noqa: E402
from infra.names import RUNTIME_STACK, RUNTIME_TOKEN_ROLE_PREFIX, role_arn  # noqa: E402
from session import session_status  # noqa: E402

REGION = os.environ.get("AWS_REGION", "eu-central-1")
EVIDENCE = ROOT / "evidence" / "runtime"
READY_WAIT = 10 * 60        # seconds: an agent runtime becomes ready
WORK_WAIT = 12 * 60         # seconds: the probe of a session
TRAIL_WAIT = 25 * 60        # seconds: AWS CloudTrail delivers a log file some minutes after an event
ROLE_PREFIX = "agentfarm-idp-"
PARAMETER_PREFIX = "/agentfarm-identity-probe"
WITH_IDENTITY, OF_THE_ROLE = "credentials with the identity", "credentials of the role"
TEST_TEMPLATES = {"definition": "agentfarm-idp-second-template", "forged": "agentfarm-idp-forged-path"}


def without_person(value):
    """A record names no person: the name of an IAM user becomes a word, in an ARN and in the identity of an event."""
    if isinstance(value, dict):
        return {key: ("the-person-who-ran-the-test" if key == "userName" and value.get("type") == "IAMUser"
                      else without_person(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [without_person(item) for item in value]
    if isinstance(value, str):
        return re.sub(r":user/[A-Za-z0-9+=,.@_/-]+", ":user/the-person-who-ran-the-test", value)
    return value


def paths(value, needle: str, path: str = "") -> list[str]:
    """The fields of an event that have a text."""
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in paths(item, needle, f"{path}.{key}" if path else key)]
    if isinstance(value, list):
        return [found for index, item in enumerate(value) for found in paths(item, needle, f"{path}[{index}]")]
    return [path] if isinstance(value, str) and needle in value else []


def fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.loads(response.read())


def read_trail(api, config: dict, account: str, result: dict, save) -> None:
    """The events of the credentials of session A in the log files of the trail."""
    a = result["session_a"]
    session_id, subject = a["session_id"], result["identity_of_session_a"]
    probe = a.get("probe") or {}
    keys = {name: (probe.get("credentials", {}).get(name) or {}).get("access_key_id") for name in (WITH_IDENTITY, OF_THE_ROLE)}
    for name, by_role in ((probe.get("chain") or {}).get("sessions") or {}).items():
        for kind, answer in by_role.items():
            if (answer.get("session") or {}).get("access_key_id"):
                keys[f"test role {kind}, from the {name}"] = answer["session"]["access_key_id"]
    by_key = {key: name for name, key in keys.items() if key}
    start = datetime.datetime.strptime(a["started"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    s3, bucket = api.client("s3"), config["TrailBucketName"]
    wanted = {"AssumeRole", "GetWebIdentityToken", "Converse", "StartCodeInterpreterSession", "InvokeCodeInterpreter"}
    deadline = time.time() + TRAIL_WAIT
    print(f"Read the log files of s3://{bucket} for the credentials of the session {session_id}")
    while True:
        events, files = [], 0
        for day in sorted({start.date(), datetime.datetime.now(datetime.timezone.utc).date()}):
            prefix = f"AWSLogs/{account}/CloudTrail/{REGION}/{day:%Y/%m/%d}/"
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
                for item in page.get("Contents", []):
                    if item["LastModified"] < start:
                        continue
                    files += 1
                    body = gzip.decompress(s3.get_object(Bucket=bucket, Key=item["Key"])["Body"].read())
                    events += [e for e in json.loads(body)["Records"] if e["eventTime"] >= a["started"]]
        own = [e for e in events
               if e.get("userIdentity", {}).get("accessKeyId") in by_key
               or ((e.get("responseElements") or {}).get("credentials") or {}).get("accessKeyId") in by_key
               or session_id in json.dumps(e)]
        found = {(by_key.get(e.get("userIdentity", {}).get("accessKeyId")), e["eventName"]) for e in own}
        missing = sorted(name for name in wanted if (WITH_IDENTITY, name) not in found and name != "AssumeRole")
        print(f"  {files} log files, {len(events)} events since the start of the session, {len(own)} of the session; "
              f"not yet there with the identity: {missing}")
        if not missing or time.time() >= deadline:
            break
        time.sleep(60)

    def summary(event: dict) -> dict:
        identity = event.get("userIdentity", {})
        context = identity.get("sessionContext", {})
        issued = ((event.get("responseElements") or {}).get("credentials") or {}).get("accessKeyId")
        return {
            "eventTime": event["eventTime"], "eventSource": event["eventSource"], "eventName": event["eventName"],
            "eventCategory": event.get("eventCategory"), "errorCode": event.get("errorCode"),
            "credentials": by_key.get(identity.get("accessKeyId")) or identity.get("invokedBy") or identity.get("type"),
            "principal": identity.get("arn") or identity.get("invokedBy"),
            "the request made the credentials": by_key.get(issued),
            "onBehalfOf": identity.get("onBehalfOf"),
            "sessionContext fields": sorted(context),
            "fields with the session ID": paths(event, session_id),
            "fields with the identity": paths(event, subject),
            "fields with the name of the agent runtime": paths(event, result["agent_runtime"]["name"]),
        }
    own.sort(key=lambda e: (e["eventTime"], e["eventName"]))
    table: dict = {}
    for event in own:   # one line for each kind of event of each set of credentials
        line = summary(event)
        key = f"{line['eventSource']} {line['eventName']} | {line['credentials']}"
        entry = table.setdefault(key, {**{k: line[k] for k in (
            "principal", "onBehalfOf", "sessionContext fields", "fields with the session ID", "fields with the identity",
            "fields with the name of the agent runtime", "the request made the credentials", "errorCode")}, "events": 0})
        entry["events"] += 1
    examples: dict = {}
    for event in own:   # the first complete event of each kind, for the events that the questions name
        name = by_key.get(event.get("userIdentity", {}).get("accessKeyId"))
        issued = by_key.get(((event.get("responseElements") or {}).get("credentials") or {}).get("accessKeyId"))
        key = f"{event['eventName']} | {name or ('makes the ' + issued if issued else event.get('userIdentity', {}).get('invokedBy') or event.get('userIdentity', {}).get('type'))}"
        if key not in examples and len(examples) < 60:
            copy = json.loads(json.dumps(event))
            for holder in (copy.get("responseElements") or {}, copy.get("requestParameters") or {}):
                for secret in ("webIdentityToken", "encryptedContext", "payload"):
                    if secret in holder:
                        holder[secret] = "(not in the record)"
            examples[key] = copy
    # The invocations of the broker by a gateway: who the gateway is in the event of AWS Lambda.
    invocations: dict = {}
    for event in events:
        if event["eventName"] != "Invoke" or config["BrokerFunctionName"] not in json.dumps(event.get("requestParameters")):
            continue
        identity = event.get("userIdentity", {})
        key = json.dumps({"principal": identity.get("arn"), "onBehalfOf": identity.get("onBehalfOf")}, sort_keys=True)
        invocations.setdefault(key, {"events": 0, "example": event})["events"] += 1
    result["cloudtrail"] = {"access_key_ids": keys, "log_files": files, "events_of_the_session": len(own),
                            "kinds_of_events": table, "complete_events": examples,
                            "invocations_of_the_broker": [{**json.loads(key), **value} for key, value in invocations.items()]}
    save()


def main() -> int:
    api = boto3.session.Session(region_name=REGION)
    stack = api.client("cloudformation").describe_stacks(StackName=RUNTIME_STACK)["Stacks"][0]
    config = {output["OutputKey"]: output["OutputValue"] for output in stack["Outputs"]}
    account = stack["StackId"].split(":")[4]

    if "--trail" in sys.argv:   # read the log files again, for a record of an earlier run
        record = Path(sys.argv[sys.argv.index("--trail") + 1])
        result = json.loads(record.read_text())
        read_trail(api, config, account, result, lambda: record.write_text(json.dumps(without_person(json.loads(json.dumps(result, default=str))), indent=2)))
        print(f"Wrote {record}")
        return 0

    identity_agents = [agent for agent in config.get("WorkloadIdentityAgents", "none").split(",") if agent != "none"]
    if not identity_agents:
        raise SystemExit("The stack has no agent with a workload identity template (infra/registry.py).")
    agent = sys.argv[sys.argv.index("--agent") + 1] if "--agent" in sys.argv else identity_agents[0]
    rounds = int(sys.argv[sys.argv.index("--rounds") + 1]) if "--rounds" in sys.argv else 40
    gateways = [config["GatewayUrl"]] + ([config["IdentityGatewayUrl"]] if config.get("IdentityGatewayUrl", "none") != "none" else [])
    identity = json.loads(config["WorkloadIdentity"])
    agent_runtime_arn = json.loads(config["AgentRuntimeArns"])[agent]
    runtime_id = agent_runtime_arn.rsplit("/", 1)[-1]
    runtime_name = names.runtime_name(agent, True)
    execution_role = role_arn(account, f"{RUNTIME_TOKEN_ROLE_PREFIX}{agent}")
    identities = f"spiffe://{identity['trust_domain']}/{REGION}/bedrock-agentcore/runtime/{runtime_name}/{runtime_id}"
    started = datetime.datetime.now(datetime.timezone.utc)
    record = EVIDENCE / f"identity-{started:%Y%m%dT%H%M%SZ}.json"
    iam = api.client("iam")
    control = api.client("bedrock-agentcore-control")
    data = api.client("bedrock-agentcore", config=Config(read_timeout=600, retries={"total_max_attempts": 1}))
    functions = api.client("lambda", config=Config(read_timeout=120))
    template = iam.get_workload_identity_template(WorkloadIdentityTemplateArn=identity["template_arn"])
    attestation = iam.get_workload_identity_template_attestation_policy(
        WorkloadIdentityTemplateArn=identity["template_arn"])["AttestationPolicy"]
    attestation = json.loads(attestation) if isinstance(attestation, str) else attestation
    discovery = fetch(f"{identity['issuer']}/.well-known/openid-configuration")
    result = {
        "started": started.strftime("%Y-%m-%dT%H:%M:%SZ"), "agent": agent,
        "agent_runtime": {"arn": agent_runtime_arn, "name": runtime_name, "id": runtime_id},
        "execution_role": execution_role,
        "provider": {**identity, "openid_configuration": discovery,
                     "keys": [{k: key.get(k) for k in ("kid", "kty", "alg", "crv", "use")}
                              for key in fetch(discovery["jwks_uri"])["keys"]]},
        "template": {"arn": identity["template_arn"], "path_pattern": template["PathPattern"],
                     "attestation_policy": attestation},
        "identities_of_the_agent_runtime": f"{identities}/<runtime session ID>", "checks": {}}
    checks = result["checks"]
    restricted = "WorkloadAttestation" in json.dumps(attestation)
    # The trial of the JWT-SVID: the stack has the gateway whose JWT authorizer has the keys of the provider, and
    # the policy of the execution role then also allows a JWT-SVID.
    jwt_svid_trial = config.get("IdentityGatewayUrl", "none") != "none"
    result["jwt_svid_trial"] = jwt_svid_trial

    def check(key: str, title: str, passed: bool, detail) -> None:
        checks[key] = {"name": title, "result": "PASS" if passed else "FAIL", "detail": detail}
        print(f"{key} {title}: {'PASS' if passed else 'FAIL'}\n    {json.dumps(detail, default=str)[:1400]}")

    def save() -> None:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(without_person(json.loads(json.dumps(result, default=str))), indent=2))

    def start(parts: dict) -> dict:
        answer = json.loads(functions.invoke(FunctionName=config["StarterFunctionName"], Payload=json.dumps({
            "agent_id": agent, "use_case": json.loads(config["Agents"])[agent][0],
            "requested_by": "run_identity.py", "mode": "identity", "task": json.dumps(parts)}).encode())["Payload"].read())
        if "session_id" not in answer:
            raise SystemExit(f"The session did not start: {json.dumps(answer)[:400]}")
        return answer

    def wait(session_id: str) -> dict:
        deadline, status = time.time() + WORK_WAIT, {}
        while time.time() < deadline:
            time.sleep(10)
            status = session_status(functions, config, session_id, agent)
            if status.get("state") in ("done", "failed"):
                break
        return status

    def make_roles(session_id: str) -> list[str]:
        subject, other = f"{identities}/{session_id}", f"{identities}/{uuid.uuid4()}"
        issuer = {"aws:OriginIdentity/Issuer": identity["provider_arn"]}
        conditions = {
            "open": None,
            "subject": {"StringEquals": {"aws:OriginIdentity/Subject": subject, **issuer}},
            "template": {"StringEquals": {"aws:OriginIdentity/Subject": subject, **issuer,
                                          "aws:OriginIdentity/WorkloadIdentityTemplateArn": identity["template_arn"]}},
            "other": {"StringEquals": {"aws:OriginIdentity/Subject": other, **issuer}},
        }
        parameter = f"arn:aws:ssm:{REGION}:{account}:parameter{PARAMETER_PREFIX}/{session_id}"
        permissions = {"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": "sts:GetWebIdentityToken", "Resource": "*"},
            {"Effect": "Allow", "Action": "ssm:GetParameter", "Resource": f"{parameter}/control"},
            {"Effect": "Allow", "Action": "ssm:GetParameter", "Resource": f"{parameter}/match",
             "Condition": {"StringEquals": {"aws:OriginIdentity/Subject": subject, **issuer}}},
            {"Effect": "Allow", "Action": "ssm:GetParameter", "Resource": f"{parameter}/other",
             "Condition": {"StringEquals": {"aws:OriginIdentity/Subject": other, **issuer}}},
            {"Effect": "Allow", "Action": "ssm:GetParameter", "Resource": f"{parameter}/any",
             "Condition": {"Null": {"aws:OriginIdentity/Subject": "false"}}}]}
        made = []
        for kind, condition in conditions.items():
            name = f"{ROLE_PREFIX}{kind}-{session_id}"
            iam.create_role(RoleName=name, Description="Test role of runtime/tests/run_identity.py", AssumeRolePolicyDocument=json.dumps({
                "Version": "2012-10-17", "Statement": [{
                    "Effect": "Allow", "Principal": {"AWS": execution_role}, "Action": "sts:AssumeRole",
                    **({"Condition": condition} if condition else {})}]}))
            made.append(name)
            iam.put_role_policy(RoleName=name, PolicyName="probe", PolicyDocument=json.dumps(permissions))
        result["test_roles"] = {"trust_conditions": conditions, "permissions": permissions}
        return made

    roles, runtimes, templates = [], {}, []
    try:
        # ---- session A
        parts = {"tokens": True, "latency_rounds": rounds, "model": True, "workspace": True, "gateway": gateways,
                 "chain": {"wait_seconds": 180}, "end": False}
        a_started = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        a = start(parts)
        session_a = a["session_id"]
        subject_a = f"{identities}/{session_a}"
        result["session_a"] = {"session_id": session_a, "started": a_started, "parts": parts}
        result["identity_of_session_a"] = subject_a
        print(f"Session A {session_a} of {agent}\n  identity {subject_a}")
        roles += make_roles(session_a)
        save()
        status = wait(session_a)
        probe = status.get("identity_probe") or {}
        result["session_a"].update(state=status.get("state"), steps=status.get("steps"),
                                   workload_identity=status.get("workload_identity"), probe=probe)
        save()

        credentials = probe.get("credentials") or {}
        with_identity, of_the_role = credentials.get(WITH_IDENTITY) or {}, credentials.get(OF_THE_ROLE) or {}
        check("I1", "The session has two sets of credentials of the execution role: with the identity, and without",
              (probe.get("identity") or {}).get("credentials") == "with the identity of the session"
              and bool(with_identity.get("access_key_id")) and with_identity.get("access_key_id") != of_the_role.get("access_key_id"),
              {"identity": probe.get("identity"), WITH_IDENTITY: with_identity, OF_THE_ROLE: of_the_role})

        tokens = probe.get("tokens") or {}

        def brief(answer: dict) -> dict:
            claims = (answer.get("claims") or {})
            return {k: v for k, v in {
                "outcome": answer.get("outcome"), "error_code": answer.get("error_code"), "alg": (answer.get("header") or {}).get("alg"),
                "sub": claims.get("sub"), "iss": claims.get("iss"), "aud": claims.get("aud"), "claims": sorted(claims) or None,
                "lifetime": (claims["exp"] - claims["iat"]) if "exp" in claims and "iat" in claims else None}.items() if v is not None}
        svid = (tokens.get(WITH_IDENTITY) or {}).get("JWT-SVID, ES384") or {}
        plain = ((tokens.get(WITH_IDENTITY) or {}).get("JWT without tags") or {}).get("claims") or {}
        origin = (plain.get("https://sts.amazonaws.com/") or {}).get("origin_identity") or {}
        check("I2", "The JWT of the session has its identity: a JWT of AWS STS without tags has the identity in the "
                    "claim origin_identity, and the execution role as its subject. The credentials without the "
                    "identity get no JWT. A JWT-SVID, with the identity as its subject, only with the trial of the JWT-SVID",
              (((svid.get("claims") or {}).get("sub") == subject_a and (svid.get("claims") or {}).get("iss") == identity["issuer"])
               if jwt_svid_trial else svid.get("outcome") == "DENIED")
              and origin.get("subject") == subject_a and origin.get("issuer") == identity["provider_arn"]
              and plain.get("sub") == execution_role
              and all(answer.get("outcome") != "SUCCEEDED" for answer in (tokens.get(OF_THE_ROLE) or {"-": {}}).values()),
              {"origin_identity of the JWT without tags": origin,
               **{name: {title: brief(answer) for title, answer in by_title.items()} for name, by_title in tokens.items()}})

        chain = (probe.get("chain") or {}).get("sessions") or {}

        def chained(by_kind: dict) -> dict:
            return {kind: {"sts:AssumeRole": answer.get("outcome"),
                           **({"conditions": {name: value.get("iam") for name, value in answer["session"]["conditions"].items()},
                               "JWT-SVID subject": ((answer["session"]["JWT-SVID, ES384"].get("claims") or {}).get("sub")
                                                    or answer["session"]["JWT-SVID, ES384"].get("error_code"))}
                              if answer.get("session") else {"error_code": answer.get("error_code")})}
                    for kind, answer in by_kind.items()}

        def sent(by_kind: dict) -> dict:
            """What the gateways and the broker answered to the JWTs of the session of the test role `open`."""
            session = ((by_kind.get("open") or {}).get("session") or {})
            found = {}
            for title in ("JWT-SVID, ES384", "JWT without tags"):
                token = session.get(title) or {}
                claims = token.get("claims") or {}
                found[title] = {"sub": claims.get("sub") or token.get("error_code"),
                                "origin_identity": ((claims.get("https://sts.amazonaws.com/") or {}).get("origin_identity") or {}).get("subject"),
                                "gateways": {url: accepted(answer) for url, answer in (token.get("gateways") or {}).items()}}
            return found

        def accepted(answer: dict) -> str:
            """One line for the MCP requests of one JWT: where the JWT stopped, or the session that the broker saw."""
            if (answer.get("initialize") or {}).get("http_status") != 200:
                return f"the gateway: HTTP {(answer.get('initialize') or {}).get('http_status')} {((answer.get('initialize') or {}).get('response') or '')[:140]}"
            called = answer.get("tools/call describe_stack") or {}
            result = called.get("result") or {}
            if result.get("session_id"):
                return f"the broker accepted: agent {result.get('agent_id')}, session {result.get('session_id')}"
            return f"not accepted: {json.dumps(called)[:260]}"
        expected_identity = {"open": "SUCCEEDED", "subject": "SUCCEEDED", "template": "SUCCEEDED", "other": "DENIED"}
        expected_role = {"open": "SUCCEEDED", "subject": "DENIED", "template": "DENIED", "other": "DENIED"}
        got_identity, got_role = chained(chain.get(WITH_IDENTITY) or {}), chained(chain.get(OF_THE_ROLE) or {})
        check("I3", "sts:AssumeRole: a trust policy with the identity of session A admits the credentials with the "
                    "identity, and not the credentials without it; the new session keeps the identity",
              all(got_identity.get(kind, {}).get("sts:AssumeRole") == outcome for kind, outcome in expected_identity.items())
              and all(got_role.get(kind, {}).get("sts:AssumeRole") == outcome for kind, outcome in expected_role.items())
              and got_identity.get("subject", {}).get("conditions") == {"control": "ALLOWED", "match": "ALLOWED", "other": "DENIED", "any": "ALLOWED"}
              and got_identity.get("subject", {}).get("JWT-SVID subject") == subject_a
              and got_role.get("open", {}).get("conditions") == {"control": "ALLOWED", "match": "DENIED", "other": "DENIED", "any": "DENIED"},
              {WITH_IDENTITY: got_identity, OF_THE_ROLE: got_role})
        result["latency"] = probe.get("latency")
        print(f"Latency: {json.dumps(probe.get('latency'), indent=1)[:3000]}")
        by_gateway = {("the gateway of the sessions with an identity" if url == config.get("IdentityGatewayUrl") else "the gateway"): {
            kind: accepted(answer) if "initialize" in answer else f"no JWT: {answer.get('no JWT')}" for kind, answer in kinds.items()}
            for url, kinds in (probe.get("gateway") or {}).items() if isinstance(kinds, dict)}
        own_session = f"the broker accepted: agent {agent}, session {session_a}"
        first, second = by_gateway.get("the gateway") or {}, by_gateway.get("the gateway of the sessions with an identity") or {}
        check("I8", "The gateways and the broker: the JWT of AWS STS with the identity reaches the broker through the "
                    "gateway, the JWT-SVID through the gateway of the sessions with an identity, and each gateway "
                    "refuses the JWT of the other issuer",
              first.get(f"JWT without tags, {WITH_IDENTITY}") == own_session
              and first.get(f"JWT-SVID ES384, {WITH_IDENTITY}", "").startswith(("the gateway: HTTP 4", "no JWT"))
              and (not second or (second.get(f"JWT-SVID ES384, {WITH_IDENTITY}") == own_session
                                  and second.get(f"JWT without tags, {WITH_IDENTITY}", "").startswith("the gateway: HTTP 4"))),
              by_gateway)
        result["jwts_of_a_test_role"] = sent(chain.get(WITH_IDENTITY) or {})
        used = {part: {kind: (answer or {}).get("outcome") for kind, answer in (probe.get(part) or {}).items()}
                for part in ("model", "workspace")}
        check("I10", "The model and the workspace only with the identity: the credentials of the execution role "
                     "without the identity get no request to the model and no workspace session",
              all(used[part].get(WITH_IDENTITY) == "SUCCEEDED" and used[part].get(OF_THE_ROLE) == "DENIED" for part in used),
              {part: {kind: {k: v for k, v in (answer or {}).items() if k in ("outcome", "error_code", "message")}
                      for kind, answer in (probe.get(part) or {}).items()} for part in ("model", "workspace")})
        save()

        # ---- session B: a different session of the same agent asks for the test roles of session A
        b = start({"tokens": True, "chain": {"wait_seconds": 0, "roles_of": session_a, "gateway": gateways}})
        session_b = b["session_id"]
        print(f"Session B {session_b} of {agent}")
        status = wait(session_b)
        probe_b = status.get("identity_probe") or {}
        result["session_b"] = {"session_id": session_b, "state": status.get("state"), "probe": probe_b}
        got_b = chained(((probe_b.get("chain") or {}).get("sessions") or {}).get(WITH_IDENTITY) or {})
        plain_b = (((probe_b.get("tokens") or {}).get(WITH_IDENTITY) or {}).get("JWT without tags") or {}).get("claims") or {}
        subject_b = ((plain_b.get("https://sts.amazonaws.com/") or {}).get("origin_identity") or {}).get("subject")
        check("I4", "A different session of the same agent: its JWT has its own identity, and IAM denies it the "
                    "roles and the resources of session A",
              subject_b == f"{identities}/{session_b}"
              and got_b.get("subject", {}).get("sts:AssumeRole") == "DENIED" and got_b.get("template", {}).get("sts:AssumeRole") == "DENIED"
              and got_b.get("open", {}).get("conditions") == {"control": "ALLOWED", "match": "DENIED", "other": "DENIED", "any": "ALLOWED"},
              {"identity in the JWT of session B": subject_b, "the test roles of session A": got_b})
        save()

        # ---- second agent runtimes with the execution role of the agent, invoked with the ID of session A
        if "--no-runtimes" not in sys.argv:
            original = control.get_agent_runtime(agentRuntimeId=runtime_id)
            environment = dict(original.get("environmentVariables") or {})
            environment.update(AGENT_BOX="none", WORKLOAD_IDENTITY="session")
            pattern = template["PathPattern"]
            open_policy = json.dumps({"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:IssueWorkloadIdentityContext", "Condition": {"StringEquals": {"aws:SourceAccount": account}}}]})
            forged_pattern = (f"{REGION}/bedrock-agentcore/runtime/{runtime_name}/{runtime_id}/"
                              "{aws:WorkloadAttestation/aws/bedrock-agentcore/RuntimeSessionId}")
            made_templates = {}
            for kind, path_pattern in (("definition", pattern), ("forged", forged_pattern)):
                try:
                    made = iam.create_workload_identity_template(
                        Name=TEST_TEMPLATES[kind], ResourceScope="ACCOUNT", WorkloadIdentityProviderArn=identity["provider_arn"],
                        Description="Test template of runtime/tests/run_identity.py",
                        PathPattern=path_pattern, AttestationPolicy=open_policy)
                    templates.append(made["Arn"])
                    made_templates[kind] = {"arn": made["Arn"], "path_pattern": made["PathPattern"]}
                except ClientError as error:
                    made_templates[kind] = {"not made": f"{error.response['Error']['Code']}: {error.response['Error']['Message']}"[:500]}
            result["test_templates"] = made_templates
            wanted = {"the template of the system": identity["template_arn"],
                      "a second template with the same path pattern": made_templates["definition"].get("arn"),
                      "a template with the identity of the agent runtime as its path": made_templates["forged"].get("arn"),
                      "no template": None}
            for index, (title, template_arn) in enumerate(wanted.items()):
                if title != "no template" and not template_arn:
                    continue
                name = f"agentfarm_idp_{index}_{agent}".replace("-", "_")
                try:
                    made = control.create_agent_runtime(
                        agentRuntimeName=name, description=f"Test: a second agent runtime with the execution role of {agent}",
                        agentRuntimeArtifact=original["agentRuntimeArtifact"], roleArn=execution_role,
                        networkConfiguration={"networkMode": "PUBLIC"}, protocolConfiguration={"serverProtocol": "HTTP"},
                        platformVersion=original.get("platformVersion") or config["PlatformVersion"],
                        environmentVariables=environment,
                        **({"workloadIdentityTemplateArn": template_arn} if template_arn else {}))
                    runtimes[title] = {"arn": made["agentRuntimeArn"], "id": made["agentRuntimeId"], "name": name,
                                       "template": template_arn}
                except ClientError as error:
                    runtimes[title] = {"name": name, "template": template_arn,
                                       "not made": f"{error.response['Error']['Code']}: {error.response['Error']['Message']}"[:500]}
            result["second_agent_runtimes"] = runtimes
            save()
            deadline = time.time() + READY_WAIT
            while time.time() < deadline:
                for runtime in runtimes.values():
                    if "id" in runtime and runtime.get("status") not in ("READY", "CREATE_FAILED"):
                        runtime["status"] = control.get_agent_runtime(agentRuntimeId=runtime["id"])["status"]
                if all(runtime.get("status") in ("READY", "CREATE_FAILED") for runtime in runtimes.values() if "id" in runtime):
                    break
                time.sleep(10)
            for title, runtime in runtimes.items():
                if runtime.get("status") != "READY":
                    continue
                print(f"Invoke the second agent runtime ({title}) with the ID of session A")
                try:
                    response = data.invoke_agent_runtime(
                        agentRuntimeArn=runtime["arn"], runtimeSessionId=session_a, contentType="application/json",
                        accept="application/json", payload=json.dumps({"action": "identity", "parameters": {
                            "tokens": True, "chain": {"wait_seconds": 0, "gateway": gateways}}}).encode())
                    runtime["probe"] = json.loads(response["response"].read())
                except (ClientError, json.JSONDecodeError) as error:
                    runtime["probe"] = {"error": str(error)[:600]}
                try:
                    data.stop_runtime_session(agentRuntimeArn=runtime["arn"], runtimeSessionId=session_a)
                except ClientError:
                    pass
                save()

            def seen(runtime: dict) -> dict:
                found = runtime.get("probe") or {}
                tokens = (found.get("tokens") or {}).get(WITH_IDENTITY) or {}
                svid = tokens.get("JWT-SVID, ES384") or {}
                by_kind = ((found.get("chain") or {}).get("sessions") or {}).get(WITH_IDENTITY) or {}
                return {"status": runtime.get("status") or runtime.get("not made"), "error": found.get("error"),
                        "identity": found.get("identity"),
                        "JWT-SVID with the execution role": (svid.get("claims") or {}).get("sub") or svid.get("error_code"),
                        "JWT without tags with the execution role": (tokens.get("JWT without tags") or {}).get("outcome"),
                        "JWT with the tags of session A": (tokens.get("JWT with the tags of this session") or {}).get("outcome"),
                        "the test roles of session A": chained(by_kind),
                        "the JWTs of the session of the test role `open`": sent(by_kind)}
            observed = {title: seen(runtime) for title, runtime in runtimes.items()}

            def no_token(title: str) -> bool:
                view = observed.get(title) or {}
                return (view.get("JWT-SVID with the execution role") or "").startswith("spiffe://") is False \
                    and view.get("JWT with the tags of session A") != "SUCCEEDED" \
                    and view.get("JWT without tags with the execution role") != "SUCCEEDED"
            check("I5", "A second agent runtime with the execution role, invoked with the ID of session A, gets no JWT "
                        "with the execution role: no JWT-SVID, no JWT without tags and no JWT with the tags of session A",
                  bool(observed) and all(no_token(title) for title in observed), observed)
            system = observed.get("the template of the system") or {}
            check("I11", "The attestation policy of the template of the system names the agent runtimes of the system: "
                         "a second agent runtime with that template gets no identity",
                  restricted and bool(system)
                  and ((system.get("identity") or {}).get("credentials") != "with the identity of the session"),
                  {"attestation policy": attestation, "second agent runtime": runtimes.get("the template of the system", {}).get("name"),
                   "status": system.get("status"), "error": system.get("error"), "identity": system.get("identity")})
            roles_a = {title: view["the test roles of session A"] for title, view in observed.items()}
            check("I6", "A second agent runtime does not get the test role of session A whose trust policy names the "
                        "identity, the provider and the template",
                  bool(roles_a) and all((view.get("template") or {}).get("sts:AssumeRole") != "SUCCEEDED" for view in roles_a.values()),
                  {title: {kind: (answer or {}).get("sts:AssumeRole") for kind, answer in view.items()} for title, view in roles_a.items()})
            forged_title = "a template with the identity of the agent runtime as its path"
            forged = roles_a.get(forged_title) or {}
            jwts = (observed.get(forged_title) or {}).get("the JWTs of the session of the test role `open`") or {}
            broker_saw_a = f"the broker accepted: agent {agent}, session {session_a}"
            # Observations, not checks: what the identity of session A is worth when a second template gives the same text.
            result["a_second_template_with_the_same_identity"] = {
                "the identity of the second agent runtime is the identity of session A":
                    (jwts.get("JWT-SVID, ES384") or {}).get("sub") == subject_a,
                "sts:AssumeRole of the role `subject` (subject and issuer)": (forged.get("subject") or {}).get("sts:AssumeRole", "NOT RUN"),
                "sts:AssumeRole of the role `template` (subject, issuer and template)": (forged.get("template") or {}).get("sts:AssumeRole", "NOT RUN"),
                "a JWT-SVID of the test role `open`": jwts.get("JWT-SVID, ES384"),
                "a JWT of AWS STS of the test role `open`": jwts.get("JWT without tags"),
                "the attestation policy of the template of the system limits the agent runtimes": restricted}
            every = [answer for view in observed.values()
                     for answer in ((view.get("the JWTs of the session of the test role `open`") or {}).get("JWT without tags") or {}).get("gateways", {}).values()]
            check("I9", "A JWT of AWS STS with an identity that a role other than the execution role requested does not "
                        "reach the broker: the interceptor and the broker compare the subject with the role of the agent",
                  all(not answer.startswith("the broker accepted") for answer in every),
                  {title: (view.get("the JWTs of the session of the test role `open`") or {}).get("JWT without tags") for title, view in observed.items()})
            svids = [answer for view in observed.values()
                     for answer in ((view.get("the JWTs of the session of the test role `open`") or {}).get("JWT-SVID, ES384") or {}).get("gateways", {}).values()]
            result["a_second_template_with_the_same_identity"]["the broker accepted a JWT-SVID of a second agent runtime as session A"] = broker_saw_a in svids
            save()

            # A JWT-SVID as the credential of the gateway for a Lambda target: the API must refuse it.
            if config.get("IdentityGatewayId", "none") != "none":
                try:
                    made = control.create_gateway_target(
                        gatewayIdentifier=config["IdentityGatewayId"], name="idp-svid-to-lambda",
                        targetConfiguration={"mcp": {"lambda": {
                            "lambdaArn": names.function_arn(account, REGION, config["BrokerFunctionName"]),
                            "toolSchema": {"inlinePayload": [{"name": "probe", "description": "A test tool.",
                                                              "inputSchema": {"type": "object", "properties": {}}}]}}}},
                        credentialProviderConfigurations=[{"credentialProviderType": "JWT_SVID", "credentialProvider": {
                            "svidCredentialProvider": {"audiences": ["agentfarm-broker"], "signingAlgorithm": "ES384"}}}])
                    result["jwt_svid_for_a_lambda_target"] = {"outcome": "the API made the target", "status": made.get("status")}
                    time.sleep(15)
                    control.delete_gateway_target(gatewayIdentifier=config["IdentityGatewayId"], targetId=made["targetId"])
                    result["jwt_svid_for_a_lambda_target"]["deleted"] = True
                except ClientError as error:
                    result["jwt_svid_for_a_lambda_target"] = {
                        "outcome": "refused", "error_code": error.response["Error"]["Code"],
                        "message": error.response["Error"]["Message"][:500]}
                save()
    finally:
        for title, runtime in runtimes.items():
            if "id" not in runtime:
                continue
            try:
                control.delete_agent_runtime(agentRuntimeId=runtime["id"])
                runtime["deleted"] = "requested"
            except ClientError as error:
                runtime["deleted"] = error.response["Error"]["Code"]
        deadline = time.time() + READY_WAIT
        while time.time() < deadline and any(runtime.get("deleted") == "requested" for runtime in runtimes.values()):
            time.sleep(10)
            for runtime in runtimes.values():
                if runtime.get("deleted") == "requested":
                    try:
                        control.get_agent_runtime(agentRuntimeId=runtime["id"])
                    except ClientError as error:
                        if error.response["Error"]["Code"] == "ResourceNotFoundException":
                            runtime["deleted"] = "deleted"
        for arn in templates:
            try:
                iam.delete_workload_identity_template(WorkloadIdentityTemplateArn=arn)
                result["test_templates"]["deleted"] = result["test_templates"].get("deleted", []) + [arn]
            except ClientError as error:
                result["test_templates"].setdefault("not deleted", {})[arn] = error.response["Error"]["Code"]
        for name in roles:
            try:
                iam.delete_role_policy(RoleName=name, PolicyName="probe")
                iam.delete_role(RoleName=name)
            except ClientError as error:
                result.setdefault("test_roles_not_deleted", {})[name] = error.response["Error"]["Code"]
        save()

    # ---- The log of the broker: the kind of each token of session A, and the names of what the gateway gave it
    try:
        found = api.client("logs").filter_log_events(
            logGroupName=config["BrokerLogGroupName"], filterPattern=f'"{session_a}"',
            startTime=int(started.timestamp() * 1000), limit=200).get("events", [])
        lines = [json.loads(event["message"]) for event in found if event["message"].lstrip().startswith("{")]
        result["broker_log"] = {
            "decisions": sorted({f"{line.get('decision')} | {line.get('token')} | {line.get('reason', '')[:120]}" for line in lines}),
            "context_keys": sorted({key for line in lines for key in line.get("context_keys") or []}), "lines": len(lines)}
    except (ClientError, json.JSONDecodeError) as error:
        result["broker_log"] = {"error": str(error)[:300]}
    save()
    if "--no-trail" in sys.argv:
        print(f"\nWrote {record}")
        return 0 if checks and all(c["result"] == "PASS" for c in checks.values()) else 1

    # ---- CloudTrail: the events of the credentials of session A
    read_trail(api, config, account, result, save)
    kinds = result["cloudtrail"]["kinds_of_events"]
    with_identity_events = {key: value for key, value in kinds.items() if key.endswith(f"| {WITH_IDENTITY}")}
    check("I7", "CloudTrail has the events of the credentials with the identity: the model, the workspace and AWS STS",
          any("Converse" in key for key in with_identity_events) and any("CodeInterpreter" in key for key in with_identity_events)
          and any("GetWebIdentityToken" in key for key in with_identity_events),
          {key: {k: value[k] for k in ("onBehalfOf", "fields with the session ID", "fields with the identity", "events")}
           for key, value in kinds.items()})
    save()
    print(f"\nWrote {record}")
    return 0 if checks and all(c["result"] == "PASS" for c in checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
