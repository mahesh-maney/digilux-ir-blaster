"""Friendly submitter labels resolved from Cognito subs.

Run: ./.venv/bin/python tests/test_user_labels.py
No AWS calls: the Cognito client is an in-memory fake.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))

from botocore.exceptions import ClientError  # noqa: E402

from ir_shared import directory  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


class FakeCognito:
    def __init__(self, users):
        self.users = users
        self.calls = []

    def admin_get_user(self, *, UserPoolId, Username):
        self.calls.append((UserPoolId, Username))
        user = self.users.get(Username)
        if user is None:
            raise ClientError(
                {"Error": {"Code": "UserNotFoundException", "Message": "nope"}},
                "AdminGetUser")
        if user == "ERROR":
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
                "AdminGetUser")
        return user


def attrs(**values):
    return {"Username": values.pop("_username", "u"),
            "UserAttributes": [{"Name": k, "Value": v} for k, v in values.items()]}


fake = FakeCognito({
    "sub-a": attrs(_username="sub-a", email="alice@digilux.co.in", sub="sub-a"),
    "sub-b": attrs(_username="sub-b", preferred_username="bob.p", sub="sub-b"),
    "sub-c": attrs(_username="sub-c", sub="sub-c"),
    "sub-err": "ERROR",
})
directory._client = fake
directory.reset_cache()
os.environ["COGNITO_USER_POOL_ID"] = "ap-south-1_test"
os.environ["USER_LABEL_ATTRIBUTE"] = "email"

resolved = directory.labels(["sub-a", "sub-b", "sub-c", "sub-err", "sub-missing"])
check("email attribute is the primary label",
      resolved.get("sub-a") == "alice@digilux.co.in", resolved)
check("preferred_username is the fallback when email is absent",
      resolved.get("sub-b") == "bob.p", resolved)
check("a username equal to the sub is omitted (no information)",
      "sub-c" not in resolved, resolved)
check("lookup failures are omitted, never raised",
      "sub-err" not in resolved and "sub-missing" not in resolved, resolved)
check("every requested sub was looked up once",
      sorted(u for _, u in fake.calls) == sorted(["sub-a", "sub-b", "sub-c", "sub-err", "sub-missing"]),
      fake.calls)

calls_before = len(fake.calls)
again = directory.labels(["sub-a", "sub-b"])
check("labels are cached across calls",
      again == {"sub-a": "alice@digilux.co.in", "sub-b": "bob.p"}
      and len(fake.calls) == calls_before, (again, fake.calls[calls_before:]))

os.environ["COGNITO_USER_POOL_ID"] = ""
check("without a pool id nothing is looked up", directory.labels(["sub-a"]) == {})
os.environ["COGNITO_USER_POOL_ID"] = "ap-south-1_test"
directory.reset_cache()
os.environ["USER_LABEL_ATTRIBUTE"] = "preferred_username"
check("the label attribute is configurable",
      directory.labels(["sub-b"]).get("sub-b") == "bob.p")
check("empty input returns an empty mapping", directory.labels([]) == {})

print(f"{PASS} passed, {len(FAIL)} failed")
for failure in FAIL:
    print("  FAIL:", failure)
raise SystemExit(1 if FAIL else 0)
