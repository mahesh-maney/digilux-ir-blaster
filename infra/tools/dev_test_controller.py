#!/usr/bin/env python3
"""A dedicated test controller for exercising the IR controller routes in dev.

    ./.venv/bin/python tools/dev_test_controller.py status          # read-only
    ./.venv/bin/python tools/dev_test_controller.py create --yes    # AWS writes
    ./.venv/bin/python tools/dev_test_controller.py postman-env     # local file only
    ./.venv/bin/python tools/dev_test_controller.py delete --yes    # AWS writes

A real controller proves itself with its IoT certificate. To test from a laptop
or Postman we need one we hold the private key for. `create` makes exactly
that, and nothing else:

  IoT thing        ir-test-controller (type digilux-network-controller,
                   attribute purpose=ir-postman-testing)
  certificate      new, ACTIVE; private key saved ONLY to .local/test-controller/
  IoT policy       digilux-ir-test-controller: iot:AssumeRoleWithCertificate on
                   rolealias/digilux-ir-controller. No MQTT, no other alias.
  subscription     digilux_controller_subscriptions row, status ACTIVE,
                   tier "test", expires in one year (IR checks entitlement)
  encryption key   CTRL-ir-test-controller added to digilux-ir-encryption
                   (responses are encrypted in dev); existing keys untouched

`postman-env` trades the certificate for 1-hour AWS credentials at the IoT
credentials provider (exactly what firmware does) and writes a ready-to-import
Postman environment to .local/postman/. Re-run it when the hour is up.

`delete` removes everything `create` made. IR codes the test controller
learned stay in the repository.

Account and names come from config/dev.json. Every write needs --yes.
"""
import argparse
import base64
import datetime as dt
import getpass
import json
import os
import secrets
import ssl
import sys
import urllib.request

import boto3
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = json.load(open(os.path.join(ROOT, "config", "dev.json")))
REGION = CONFIG["region"]
ACCOUNT = CONFIG["account"]
THING = "ir-test-controller"
THING_TYPE = CONFIG.get("controllerThingTypes", ["digilux-network-controller"])[0]
POLICY = "digilux-ir-test-controller"
ROLE_ALIAS = CONFIG["controllerRoleAlias"]
SUBS_TABLE = CONFIG["subscriptionsTable"]
SECRET = CONFIG["encryptionKeySecret"]
KID = f"CTRL-{THING}"

LOCAL = os.path.join(ROOT, ".local", "test-controller")
CERT_FILE = os.path.join(LOCAL, "device.crt")
KEY_FILE = os.path.join(LOCAL, "device.key")
STATE_FILE = os.path.join(LOCAL, "state.json")
ENC_KEY_FILE = os.path.join(LOCAL, "encryption-key.b64")
POSTMAN_OUT = os.path.join(ROOT, ".local", "postman")
DEV_COLLECTION = os.path.join(ROOT, "postman", "digilux-ir-dev.postman_collection.json")

iot = boto3.client("iot", region_name=REGION)
ddb = boto3.resource("dynamodb", region_name=REGION)
sm = boto3.client("secretsmanager", region_name=REGION)


def _check_account():
    actual = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    if actual != ACCOUNT:
        sys.exit(f"Refusing: credentials are for account {actual}, config is {ACCOUNT}.")


def _private_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


def _state():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}


def _secret_payload():
    return json.loads(sm.get_secret_value(SecretId=SECRET)["SecretString"])


# ── status (read-only) ───────────────────────────────────────────────────────

def status(_args):
    _check_account()
    state = _state()
    try:
        thing = iot.describe_thing(thingName=THING)
        print(f"thing          {THING} (type {thing.get('thingTypeName') or '-'})")
        principals = iot.list_thing_principals(thingName=THING)["principals"]
        for arn in principals:
            cid = arn.rsplit("/", 1)[-1]
            st = iot.describe_certificate(certificateId=cid)["certificateDescription"]["status"]
            pols = [p["policyName"] for p in iot.list_attached_policies(target=arn)["policies"]]
            print(f"certificate    {cid[:12]}... {st}, policies {pols}")
    except iot.exceptions.ResourceNotFoundException:
        print(f"thing          {THING}: not created")
    try:
        iot.get_policy(policyName=POLICY)
        print(f"policy         {POLICY}: exists")
    except iot.exceptions.ResourceNotFoundException:
        print(f"policy         {POLICY}: not created")
    item = ddb.Table(SUBS_TABLE).get_item(Key={"controllerId": THING}).get("Item")
    print(f"subscription   {item['status'] + ' until ' + item['subscriptionExpiresAt'] if item else 'none'}")
    keys = _secret_payload().get("keys", {})
    print(f"encryption key {KID}: {'present' if KID in keys else 'absent'}")
    print(f"local files    {'present' if os.path.exists(KEY_FILE) else 'absent'} ({LOCAL})")
    if state:
        print(f"created        {state.get('created_at')}")


# ── create ───────────────────────────────────────────────────────────────────

def create(args):
    if not args.yes:
        sys.exit("create writes to the dev AWS account; re-run with --yes")
    _check_account()
    state = _state()

    # 1. thing
    try:
        iot.describe_thing(thingName=THING)
        print(f"thing {THING}: already exists")
    except iot.exceptions.ResourceNotFoundException:
        iot.create_thing(thingName=THING, thingTypeName=THING_TYPE,
                         attributePayload={"attributes": {"purpose": "ir-postman-testing"}})
        print(f"thing {THING}: created")

    # 2. certificate (only if we do not already hold one)
    if state.get("certificate_arn") and os.path.exists(KEY_FILE):
        cert_arn = state["certificate_arn"]
        print("certificate: already created (key on disk)")
    else:
        cert = iot.create_keys_and_certificate(setAsActive=True)
        cert_arn = cert["certificateArn"]
        _private_write(CERT_FILE, cert["certificatePem"])
        _private_write(KEY_FILE, cert["keyPair"]["PrivateKey"])
        state.update(certificate_arn=cert_arn, certificate_id=cert["certificateId"])
        print(f"certificate {cert['certificateId'][:12]}...: created, key saved to {KEY_FILE}")

    # 3. policy: the credentials provider and nothing else
    document = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": "iot:AssumeRoleWithCertificate",
        "Resource": f"arn:aws:iot:{REGION}:{ACCOUNT}:rolealias/{ROLE_ALIAS}"}]}
    try:
        iot.create_policy(policyName=POLICY, policyDocument=json.dumps(document))
        print(f"policy {POLICY}: created")
    except iot.exceptions.ResourceAlreadyExistsException:
        print(f"policy {POLICY}: already exists")
    iot.attach_policy(policyName=POLICY, target=cert_arn)
    iot.attach_thing_principal(thingName=THING, principal=cert_arn)
    print("policy and thing attached to the certificate")

    # 4. subscription (only if absent; never overwrite)
    now = dt.datetime.now(dt.timezone.utc)
    try:
        ddb.Table(SUBS_TABLE).put_item(
            Item={"controllerId": THING, "status": "ACTIVE",
                  "subscriptionId": f"{THING}-test", "subscriptionTier": "test",
                  "entitlementVersion": 1,
                  "subscriptionExpiresAt": (now + dt.timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "createdAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "updatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
            ConditionExpression="attribute_not_exists(controllerId)")
        print(f"subscription row for {THING}: created (ACTIVE, 1 year)")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        print(f"subscription row for {THING}: already exists (left as is)")

    # 5. encryption key (add ours; keep every other key)
    payload = _secret_payload()
    keys = payload.setdefault("keys", {})
    if KID in keys and os.path.exists(ENC_KEY_FILE):
        print(f"encryption key {KID}: already present")
    else:
        key_b64 = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        keys[KID] = {"key": key_b64}
        sm.put_secret_value(SecretId=SECRET, SecretString=json.dumps(payload))
        _private_write(ENC_KEY_FILE, key_b64)
        print(f"encryption key {KID}: added (copy saved to {ENC_KEY_FILE})")

    state["created_at"] = state.get("created_at") or now.isoformat()
    _private_write(STATE_FILE, json.dumps(state, indent=2))
    print("\nDone. Next: tools/dev_test_controller.py postman-env")


# ── postman-env ──────────────────────────────────────────────────────────────

def _credentials():
    endpoint = iot.describe_endpoint(endpointType="iot:CredentialProvider")["endpointAddress"]
    ctx = ssl.create_default_context()
    ctx.load_cert_chain(CERT_FILE, KEY_FILE)
    req = urllib.request.Request(
        f"https://{endpoint}/role-aliases/{ROLE_ALIAS}/credentials",
        headers={"x-amzn-iot-thingname": THING})
    with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
        return endpoint, json.load(resp)["credentials"]


def postman_env(args):
    if not os.path.exists(KEY_FILE):
        sys.exit("No test controller key on disk. Run: tools/dev_test_controller.py create --yes")
    endpoint, creds = _credentials()
    enc_key = open(ENC_KEY_FILE).read().strip() if os.path.exists(ENC_KEY_FILE) else ""

    # The environment starts from the collection's own variables (its defaults).
    env = {"values": [{"key": v["key"], "value": v.get("value", ""), "enabled": True}
                      for v in json.load(open(DEV_COLLECTION))["variable"]],
           "_postman_variable_scope": "environment"}
    username = args.username or input("App username (Cognito, blank to skip app requests): ").strip()
    password = getpass.getpass("App password (not shown): ") if username else ""
    values = {
        "credentialsEndpoint": endpoint, "controllerId": THING,
        "accessKeyId": creds["accessKeyId"], "secretAccessKey": creds["secretAccessKey"],
        "sessionToken": creds["sessionToken"], "credentialsExpire": creds["expiration"],
        "encryptionKeyB64": enc_key, "username": username, "password": password,
    }
    for entry in env["values"]:
        if entry["key"] in values:
            entry["value"] = values[entry["key"]]
        # Plain variables: some Postman versions and compatible clients drop the
        # value of a "secret" variable on import, which leaves sessionToken empty
        # (API Gateway: "The security token included in the request is invalid").
        # The file itself is private (mode 600, gitignored).
        entry["type"] = "default"
    env["name"] = "Digilux IR dev (ready)"
    env.pop("id", None)  # no fixed id: Postman refuses an id already in the workspace
    out = os.path.join(POSTMAN_OUT, "digilux-ir-dev-ready.postman_environment.json")
    _private_write(out, json.dumps(env, indent=2))
    print(f"wrote {out}")
    print(f"controller credentials valid until {creds['expiration']} (re-run after that)")
    print("Import it together with postman/digilux-ir-dev.postman_collection.json, select")
    print("'Digilux IR dev (ready)', and run the collection.")


# ── delete ───────────────────────────────────────────────────────────────────

def delete(args):
    if not args.yes:
        sys.exit("delete writes to the dev AWS account; re-run with --yes")
    _check_account()
    try:
        for arn in iot.list_thing_principals(thingName=THING)["principals"]:
            iot.detach_thing_principal(thingName=THING, principal=arn)
            for pol in iot.list_attached_policies(target=arn)["policies"]:
                iot.detach_policy(policyName=pol["policyName"], target=arn)
            cid = arn.rsplit("/", 1)[-1]
            iot.update_certificate(certificateId=cid, newStatus="INACTIVE")
            iot.delete_certificate(certificateId=cid)
            print(f"certificate {cid[:12]}...: deleted")
        iot.delete_thing(thingName=THING)
        print(f"thing {THING}: deleted")
    except iot.exceptions.ResourceNotFoundException:
        print(f"thing {THING}: not present")
    try:
        iot.delete_policy(policyName=POLICY)
        print(f"policy {POLICY}: deleted")
    except iot.exceptions.ResourceNotFoundException:
        print(f"policy {POLICY}: not present")
    item = ddb.Table(SUBS_TABLE).get_item(Key={"controllerId": THING}).get("Item")
    if item and item.get("subscriptionTier") == "test":
        ddb.Table(SUBS_TABLE).delete_item(Key={"controllerId": THING})
        print("subscription row: deleted")
    elif item:
        print("subscription row: left in place (not a test row)")
    payload = _secret_payload()
    if KID in payload.get("keys", {}):
        del payload["keys"][KID]
        sm.put_secret_value(SecretId=SECRET, SecretString=json.dumps(payload))
        print(f"encryption key {KID}: removed")
    for path in (CERT_FILE, KEY_FILE, ENC_KEY_FILE, STATE_FILE):
        if os.path.exists(path):
            os.remove(path)
    print("local key files removed")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    for name in ("create", "delete"):
        p = sub.add_parser(name)
        p.add_argument("--yes", action="store_true", help="confirm the AWS writes")
    p = sub.add_parser("postman-env")
    p.add_argument("--username", help="app username (prompted if omitted)")
    args = parser.parse_args()
    {"status": status, "create": create, "postman-env": postman_env,
     "delete": delete}[args.command](args)


if __name__ == "__main__":
    main()
