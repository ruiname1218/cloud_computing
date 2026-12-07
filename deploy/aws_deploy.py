# /// script
# requires-python = ">=3.12"
# dependencies = ["boto3==1.44.19"]
# ///
"""Build and deploy the AWS functions and the Raspberry Pi IoT identity."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import boto3
from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parents[1]
ROBOT = ROOT / "voice-robot"
sys.path.insert(0, str(ROBOT))
from line_delivery import SUMMARY_EVENT, SUMMARY_TOPIC, TOKEN_PARAMETER

REGION = "us-east-1"
NAME = "cc26-voice-robot"
CONVERSATION = f"{NAME}-conversation"
NOTIFICATION = f"{NAME}-line-notify"
IOT_RULE = "cc26_voice_robot_line_summary"
PI = f"{NAME}-pi"
FISH_TOKEN_PARAMETER = "/cc26/voice-robot/fish-audio-api-token"
PROJECT_TAG = {"Project": NAME}
DEPENDENCIES = ("aiohttp==3.13.3", "amazon-transcribe==0.6.4", "boto3==1.44.19")


def zip_conversation(build_dir):
    package = build_dir / "package"
    package.mkdir()
    subprocess.run([
        "uv", "pip", "install", "--target", str(package), "--python-platform",
        "aarch64-manylinux2014", "--python-version", "3.13", "--only-binary", ":all:", *DEPENDENCIES,
    ], check=True)
    for filename in ("cloud_conversation.py", "aws_conversation.py", "line_delivery.py"):
        shutil.copyfile(ROBOT / filename, package / filename)
    shutil.copytree(ROBOT / "conversation", package / "conversation")
    archive = Path(shutil.make_archive(str(build_dir / "conversation"), "zip", package))
    if archive.stat().st_size > 50 * 1024 * 1024:
        raise RuntimeError("The deployment archive exceeds the Lambda direct-upload limit.")
    return archive


def aws_session(args):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("AWS_")}
    base = [args.aws_cli, "--profile", args.profile, "--region", REGION, "--no-cli-pager", "--output", "json"]

    def aws(*command):
        return json.loads(subprocess.check_output(base + list(command), env=environment, timeout=30))

    if aws("sts", "get-caller-identity")["Account"] != args.account_id:
        raise SystemExit("The AWS CLI profile points to a different account.")
    keys = aws("configure", "export-credentials", "--format", "process")
    return boto3.Session(
        aws_access_key_id=keys["AccessKeyId"], aws_secret_access_key=keys["SecretAccessKey"],
        aws_session_token=keys.get("SessionToken"), region_name=REGION,
    )


def ensure_token(ssm, name, path):
    value = path.read_text().strip()
    if not value or len(value.splitlines()) != 1:
        raise ValueError(f"{path} must contain one token.")
    try:
        ssm.put_parameter(Name=name, Value=value, Type="SecureString", Tier="Standard", Overwrite=False)
    except ssm.exceptions.ParameterAlreadyExists:
        if ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"] != value:
            raise ValueError(f"Existing value for {name} differs. Rotate it deliberately before redeploying.")


def allow(action, resource, condition=None):
    result = {"Effect": "Allow", "Action": action, "Resource": resource}
    if condition:
        result["Condition"] = condition
    return result


def policy(statements):
    return {"Version": "2012-10-17", "Statement": statements}


def trust(service):
    return policy([{"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"Service": service}}])


def secret_permissions(account, key_arn, parameter):
    arn = f"arn:aws:ssm:{REGION}:{account}:parameter{parameter}"
    return [
        allow("ssm:GetParameter", arn),
        allow("kms:Decrypt", key_arn, {"StringEquals": {
            "kms:ViaService": f"ssm.{REGION}.amazonaws.com", "kms:EncryptionContext:PARAMETER_ARN": arn,
        }}),
    ]


def log_permissions(account, function):
    return allow(
        ["logs:CreateLogStream", "logs:PutLogEvents"],
        f"arn:aws:logs:{REGION}:{account}:log-group:/aws/lambda/{function}:*",
    )


def deploy_notification(session, account, key_arn):
    rule_arn = f"arn:aws:iot:{REGION}:{account}:rule/{IOT_RULE}"
    template = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "Route conversation summaries from AWS IoT Core to LINE.",
        "Resources": {
            "Logs": {"Type": "AWS::Logs::LogGroup", "Properties": {
                "LogGroupName": f"/aws/lambda/{NOTIFICATION}", "RetentionInDays": 3,
            }},
            "ExecutionRole": {"Type": "AWS::IAM::Role", "Properties": {
                "AssumeRolePolicyDocument": trust("lambda.amazonaws.com"),
                "Policies": [{"PolicyName": "LineDelivery", "PolicyDocument": policy([
                    log_permissions(account, NOTIFICATION), *secret_permissions(account, key_arn, TOKEN_PARAMETER),
                ])}],
            }},
            "Notifier": {"Type": "AWS::Lambda::Function", "DependsOn": "Logs", "Properties": {
                "FunctionName": NOTIFICATION, "Description": "Deliver AWS IoT Core conversation summaries to LINE.",
                "Runtime": "python3.13", "Handler": "index.lambda_handler",
                "Role": {"Fn::GetAtt": ["ExecutionRole", "Arn"]}, "Timeout": 25, "MemorySize": 128,
                "Environment": {"Variables": {"LINE_TOKEN_PARAMETER": TOKEN_PARAMETER}},
                "Code": {"ZipFile": (ROBOT / "line_delivery.py").read_text()},
            }},
            "AsyncDelivery": {"Type": "AWS::Lambda::EventInvokeConfig", "Properties": {
                "FunctionName": {"Ref": "Notifier"}, "Qualifier": "$LATEST",
                "MaximumEventAgeInSeconds": 120, "MaximumRetryAttempts": 1,
            }},
            "IoTInvocation": {"Type": "AWS::Lambda::Permission", "Properties": {
                "Action": "lambda:InvokeFunction", "FunctionName": {"Ref": "Notifier"},
                "Principal": "iot.amazonaws.com", "SourceArn": rule_arn, "SourceAccount": account,
            }},
            "SummaryRule": {"Type": "AWS::IoT::TopicRule", "DependsOn": ["IoTInvocation", "AsyncDelivery"], "Properties": {
                "RuleName": IOT_RULE, "TopicRulePayload": {
                    "Sql": f"SELECT * FROM '{SUMMARY_TOPIC}' WHERE event_type = '{SUMMARY_EVENT}'",
                    "AwsIotSqlVersion": "2016-03-23", "RuleDisabled": False,
                    "Actions": [{"Lambda": {"FunctionArn": {"Fn::GetAtt": ["Notifier", "Arn"]}}}],
                },
            }},
        },
    }
    cfn = session.client("cloudformation")
    stack = f"{NAME}-line"
    settings = {"StackName": stack, "TemplateBody": json.dumps(template), "Capabilities": ["CAPABILITY_IAM"]}
    try:
        cfn.describe_stacks(StackName=stack)
    except ClientError as error:
        if error.response["Error"]["Code"] != "ValidationError" or "does not exist" not in str(error):
            raise
        cfn.create_stack(**settings, TimeoutInMinutes=5, OnFailure="ROLLBACK")
        operation = "create"
    else:
        try:
            cfn.update_stack(**settings)
        except ClientError as error:
            if "No updates are to be performed" not in str(error):
                raise
            return
        operation = "update"
    print(f"Deploying IoT Core and LINE notification stack ({operation}).", flush=True)
    cfn.get_waiter(f"stack_{operation}_complete").wait(
        StackName=stack, WaiterConfig={"Delay": 5, "MaxAttempts": 60},
    )


def ensure_role(iam, name, service, statements):
    try:
        arn = iam.create_role(
            RoleName=name, AssumeRolePolicyDocument=json.dumps(trust(service)),
            Tags=[{"Key": key, "Value": value} for key, value in PROJECT_TAG.items()],
        )["Role"]["Arn"]
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
    iam.put_role_policy(RoleName=name, PolicyName="VoiceRobot", PolicyDocument=json.dumps(policy(statements)))
    return arn


def deploy_conversation(session, account, key_arn, archive):
    iam = session.client("iam")
    role = ensure_role(iam, f"{CONVERSATION}-role", "lambda.amazonaws.com", [
        log_permissions(account, CONVERSATION),
        allow("transcribe:StartStreamTranscription", "*"),
        allow("bedrock:InvokeModel", f"arn:aws:bedrock:{REGION}::foundation-model/amazon.nova-micro-v1:0"),
        allow("polly:SynthesizeSpeech", "*"),
        allow("iot:Publish", f"arn:aws:iot:{REGION}:{account}:topic/{SUMMARY_TOPIC}"),
        *secret_permissions(account, key_arn, FISH_TOKEN_PARAMETER),
    ])
    logs = session.client("logs")
    group = f"/aws/lambda/{CONVERSATION}"
    try:
        logs.create_log_group(logGroupName=group)
    except logs.exceptions.ResourceAlreadyExistsException:
        pass
    logs.put_retention_policy(logGroupName=group, retentionInDays=3)
    endpoint = session.client("iot").describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
    environment = {"Variables": {"FISH_TOKEN_PARAMETER": FISH_TOKEN_PARAMETER, "IOT_DATA_URL": f"https://{endpoint}"}}
    client = session.client("lambda")
    code = archive.read_bytes()
    waiter = {"Delay": 2, "MaxAttempts": 35}
    try:
        existing = client.get_function_configuration(FunctionName=CONVERSATION)
    except client.exceptions.ResourceNotFoundException:
        for attempt in range(8):
            try:
                client.create_function(
                    FunctionName=CONVERSATION, Runtime="python3.13", Role=role,
                    Handler="cloud_conversation.lambda_handler", Code={"ZipFile": code}, Architectures=["arm64"],
                    Timeout=35, MemorySize=512, Environment=environment, Tags=PROJECT_TAG,
                )
                break
            except client.exceptions.InvalidParameterValueException as error:
                if "cannot be assumed" not in str(error) or attempt == 7:
                    raise
                time.sleep(5)
        client.get_waiter("function_active_v2").wait(FunctionName=CONVERSATION, WaiterConfig=waiter)
    else:
        if existing["Architectures"] != ["arm64"] or existing["Handler"] != "cloud_conversation.lambda_handler":
            raise RuntimeError("The existing function does not match the robot deployment.")
        client.update_function_code(FunctionName=CONVERSATION, ZipFile=code)
        client.get_waiter("function_updated_v2").wait(FunctionName=CONVERSATION, WaiterConfig=waiter)
        if existing.get("Environment", {}).get("Variables") != environment["Variables"]:
            client.update_function_configuration(FunctionName=CONVERSATION, Environment=environment)
            client.get_waiter("function_updated_v2").wait(FunctionName=CONVERSATION, WaiterConfig=waiter)
    try:
        url = client.get_function_url_config(FunctionName=CONVERSATION)
    except client.exceptions.ResourceNotFoundException:
        url = client.create_function_url_config(FunctionName=CONVERSATION, AuthType="AWS_IAM", InvokeMode="BUFFERED")
    if url["AuthType"] != "AWS_IAM" or url["InvokeMode"] != "BUFFERED":
        raise RuntimeError("The existing Lambda URL must use IAM authentication and buffered responses.")
    return url["FunctionUrl"]


def provision_pi(session, account, csr, destination, function_url):
    iam = session.client("iam")
    iot = session.client("iot")
    function = f"arn:aws:lambda:{REGION}:{account}:function:{CONVERSATION}"
    role = ensure_role(iam, f"{PI}-role", "credentials.iot.amazonaws.com", [
        allow("lambda:InvokeFunctionUrl", function, {"StringEquals": {
            "lambda:FunctionUrlAuthType": "AWS_IAM", "credentials-iot:ThingName": PI,
        }}),
        allow("lambda:InvokeFunction", function, {
            "Bool": {"lambda:InvokedViaFunctionUrl": "true"}, "StringEquals": {"credentials-iot:ThingName": PI},
        }),
    ])
    try:
        iot.create_thing(thingName=PI)
    except iot.exceptions.ResourceAlreadyExistsException:
        pass
    try:
        iot.create_role_alias(roleAlias=PI, roleArn=role, credentialDurationSeconds=900)
    except iot.exceptions.ResourceAlreadyExistsException:
        if iot.describe_role_alias(roleAlias=PI)["roleAliasDescription"]["roleArn"] != role:
            raise RuntimeError("The existing IoT role alias points to a different role.")
    document = policy([allow("iot:AssumeRoleWithCertificate", f"arn:aws:iot:{REGION}:{account}:rolealias/{PI}")])
    try:
        iot.create_policy(policyName=PI, policyDocument=json.dumps(document))
    except iot.exceptions.ResourceAlreadyExistsException:
        if json.loads(iot.get_policy(policyName=PI)["policyDocument"]) != document:
            raise RuntimeError("The existing IoT policy differs from the expected device policy.")
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    certificate = destination / "device.crt"
    metadata = destination / "device-certificate.json"
    if not certificate.exists() and not metadata.exists():
        result = iot.create_certificate_from_csr(certificateSigningRequest=csr.read_text(), setAsActive=True)
        certificate.write_text(result["certificatePem"])
        metadata.write_text(json.dumps({"certificateArn": result["certificateArn"]}))
    else:
        provided = subprocess.check_output(["openssl", "req", "-in", str(csr), "-pubkey", "-noout"])
        existing = subprocess.check_output(["openssl", "x509", "-in", str(certificate), "-pubkey", "-noout"])
        if provided != existing:
            raise RuntimeError("The device certificate in the output folder does not match the CSR.")
    arn = json.loads(metadata.read_text())["certificateArn"]
    iot.attach_policy(policyName=PI, target=arn)
    iot.attach_thing_principal(thingName=PI, principal=arn, thingPrincipalType="EXCLUSIVE_THING")
    endpoint = iot.describe_endpoint(endpointType="iot:CredentialProvider")["endpointAddress"]
    config = destination / "aws-bridge-config.json"
    config.write_text(json.dumps({
        "thing": PI, "alias": PI, "credential_endpoint": endpoint, "function_url": function_url, "region": REGION,
    }, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aws-cli", default="aws")
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "default"))
    parser.add_argument("--account-id", required=True)
    parser.add_argument("--fish-key-file", type=Path, required=True)
    parser.add_argument("--line-token-file", type=Path, required=True)
    parser.add_argument("--device-csr", type=Path, required=True)
    parser.add_argument("--device-out", type=Path, default=ROOT / ".device")
    args = parser.parse_args()
    session = aws_session(args)
    ssm = session.client("ssm")
    ensure_token(ssm, TOKEN_PARAMETER, args.line_token_file)
    ensure_token(ssm, FISH_TOKEN_PARAMETER, args.fish_key_file)
    key_arn = session.client("kms").describe_key(KeyId="alias/aws/ssm")["KeyMetadata"]["Arn"]
    with tempfile.TemporaryDirectory(prefix="cc26-voice-deploy-") as folder:
        archive = zip_conversation(Path(folder))
        deploy_notification(session, args.account_id, key_arn)
        function_url = deploy_conversation(session, args.account_id, key_arn, archive)
    provision_pi(session, args.account_id, args.device_csr, args.device_out, function_url)
    print(f"Pi configuration written to {args.device_out}. No LINE messages were sent.", flush=True)


if __name__ == "__main__":
    main()
