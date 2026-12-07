"""The workload identity provider of the account and the templates of the agent runtimes and of the gateway.

IAM agent and workload identity (preview) gives an agent runtime an identity that AgentCore attests: the
runtime name, the runtime ID and the runtime session ID. AWS CloudFormation has no resource type for a
provider or for a template, so this module makes them with the AWS SDK:

  provider   `default`, account scope, scheme SPIFFE, trust domain <account>.aws.internal. A resource of the
             account. Its scheme, name and trust domain cannot change, and a deleted provider cannot be restored:
             the module makes it only with `--create`.
  templates  `agentfarm-runtime-sessions`, from the definition `runtime/account-provider-session:1` of
             AgentCore: one identity for each runtime session. `agentfarm-runtime-gateways`, from the definition
             `gateway/account-provider-default:1`: one identity for a gateway, for the trial of the JWT-SVID.
             A definition writes an attestation policy for every agent runtime, or gateway, of the account. The
             module writes its own: AgentCore requests an identity from a template of the system only for an agent
             runtime, or a gateway, with a name of the system. A different agent runtime of the account with the
             template gets no identity.

The result is in .build/workload-identity.json, which app.py and infra/config.py read: the ARN and the OIDC
issuer of the provider, and the ARNs of the templates.

Usage: python -m infra.workload_identity [--create]
"""
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

from infra import names
from infra.registry import WORKLOAD_IDENTITY_AGENTS

ROOT = Path(__file__).resolve().parent.parent
REGION = os.environ.get("AWS_REGION", "eu-central-1")
RESULT = ROOT / ".build" / "workload-identity.json"
ATTESTATION = "aws:WorkloadAttestation/aws/bedrock-agentcore/"


def missing(error: ClientError) -> bool:
    return error.response["Error"]["Code"] in ("NoSuchEntity", "NoSuchEntityException")


def attestation_policy(account: str, key: str, values: list[str]) -> dict:
    """AgentCore requests an identity for a resource of this account whose attested fact `key` (`RuntimeName`,
    `GatewayName`) is one of `values`."""
    return {"Version": "2012-10-17", "Statement": [{
        "Sid": "OnlyAgentCoreForTheResourcesOfTheSystem",
        "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
        "Action": "sts:IssueWorkloadIdentityContext",
        "Condition": {"StringEquals": {"aws:SourceAccount": account, f"{ATTESTATION}{key}": sorted(values)}}}]}


def main() -> None:
    create = "--create" in sys.argv
    iam = boto3.client("iam", region_name=REGION)
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    provider_arn = f"arn:aws:iam::{account}:workload-identity-provider/{names.WORKLOAD_IDENTITY_PROVIDER}"
    domain = names.workload_identity_domain(account)

    try:
        provider = iam.get_workload_identity_provider(WorkloadIdentityProviderArn=provider_arn)
        print(f"provider {provider_arn}: exists")
    except ClientError as error:
        if not missing(error):
            raise
        if not create:
            raise SystemExit(f"The account has no workload identity provider {names.WORKLOAD_IDENTITY_PROVIDER}. "
                             "Its scheme, name and trust domain cannot change: make it with `make runtime-identity`.")
        provider = iam.create_workload_identity_provider(
            ResourceScope="ACCOUNT", ProviderName=names.WORKLOAD_IDENTITY_PROVIDER, Scheme="SPIFFE",
            WorkloadIdentityDomain=domain,
            Description="Identities of the agents and of the workloads of this account")
        print(f"provider {provider_arn}: created")
    if provider["Scheme"] != "SPIFFE" or provider.get("WorkloadIdentityDomain") != domain:
        raise SystemExit(f"The provider {provider_arn} has the scheme {provider['Scheme']} and the trust domain "
                         f"{provider.get('WorkloadIdentityDomain')}: the system needs SPIFFE and {domain}.")

    # The names of the system: the agent runtimes with an identity, and the gateway of the trial of the JWT-SVID.
    resources = {"RuntimeName": [names.runtime_name(agent, True) for agent in WORKLOAD_IDENTITY_AGENTS],
                 "GatewayName": [names.WORKLOAD_IDENTITY_GATEWAY]}

    templates = {}
    for kind, name, definition, key in (
            ("runtime", names.WORKLOAD_IDENTITY_TEMPLATE, names.WORKLOAD_IDENTITY_DEFINITION, "RuntimeName"),
            ("gateway", names.WORKLOAD_IDENTITY_GATEWAY_TEMPLATE, names.WORKLOAD_IDENTITY_GATEWAY_DEFINITION, "GatewayName")):
        arn = f"arn:aws:iam::{account}:workload-identity-template/{name}"
        try:
            template = iam.get_workload_identity_template(WorkloadIdentityTemplateArn=arn)
            print(f"template {arn}: exists")
        except ClientError as error:
            if not missing(error):
                raise
            if not create:
                raise SystemExit(f"The account has no workload identity template {name}: make it with `make runtime-identity`.")
            template = iam.create_workload_identity_template(TemplateDefinition={
                "TemplateDefinitionArn": definition,
                "ReplacementValues": {"Name": {"Values": [name]}, "WorkloadIdentityProviderArn": {"Values": [provider_arn]}}})
            print(f"template {arn}: created")
        attestation = iam.get_workload_identity_template_attestation_policy(WorkloadIdentityTemplateArn=arn)["AttestationPolicy"]
        attestation = json.loads(attestation) if isinstance(attestation, str) else attestation
        wanted = attestation_policy(account, key, resources[key])
        if attestation != wanted:
            iam.put_workload_identity_template_attestation_policy(
                WorkloadIdentityTemplateArn=arn, AttestationPolicy=json.dumps(wanted))
            attestation = wanted
            print(f"template {arn}: the attestation policy names {resources[key]}")
        templates[kind] = {"arn": arn, "definition": definition, "path_pattern": template["PathPattern"],
                           "attestation_policy": attestation}

    signers = provider.get("OutboundSigners") or {}
    result = {
        "provider_arn": provider_arn, "provider_id": provider["ProviderId"], "scheme": provider["Scheme"],
        "trust_domain": domain, "issuer": signers.get("OidcIssuerUri"),
        "jwt_signing_algorithms": sorted(signer["SigningAlgorithm"] for signer in signers.get("Jwt", [])),
        "x509_signers": len(signers.get("X509", [])),
        "template_arn": templates["runtime"]["arn"], "gateway_template_arn": templates["gateway"]["arn"],
        "templates": templates}
    RESULT.parent.mkdir(exist_ok=True)
    RESULT.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
