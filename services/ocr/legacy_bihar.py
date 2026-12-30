"""Same account contract in each independently deployed IGWA service."""
import os
from contextvars import ContextVar

from bson import ObjectId

legacy_user = ContextVar("ocr_legacy_user", default=None)


def read_scope(uid, code):
    return tenant_scope(code, uid is not None and uid == legacy_user.get())


TENANT_FIELDS = ("state", "stateIsoCode", "isoCode", "tenantId")
ACCOUNT_FIELDS = {name: 1 for name in (*TENANT_FIELDS, "status", "deletedAt", "tokenVersion")}


def unscoped(data):
    return not any(field in data for field in TENANT_FIELDS)


def approved(uid):
    # Operator-controlled, deployment-specific IDs. No timestamps or wildcards.
    return ObjectId.is_valid(uid) and str(uid) in {
        item.strip().lower() for item in os.getenv("IGWA_LEGACY_BIHAR_USER_IDS", "").split(",")
        if ObjectId.is_valid(item.strip())
    }


def legacy_account(claims, account, version_claim="tokenVersion"):
    uid = claims.get("sub")
    if not (isinstance(uid, str) and ObjectId.is_valid(uid) and account
            and unscoped(claims) and unscoped(account)
            and account.get("_id") == ObjectId(uid) and approved(str(account["_id"]))
            and account.get("status") == "ACTIVE" and account.get("deletedAt") is None):
        return False
    return all(k not in claims or (type(claims[k]) is int and claims[k] == account.get("tokenVersion"))
               for k in {version_claim, "tokenVersion"})


def tenant_scope(code, legacy):
    if not legacy or code != "br":
        return {"tenantId": code}
    # Keep caller's owner, parent, deletion and pagination filters intact.
    # Explicit null and malformed arrays are not historical absence.
    missing = {"tenantId": {"$exists": False}}
    for prefix in ("", "rawFirMetadata."):
        for key in ("isoCode", "stateIsoCode", "tenantId"):
            if prefix or key != "tenantId":
                missing[prefix + key] = {"$in": [None, "br", "BR"]}
        missing[prefix + "state"] = {"$in": [None, "Bihar", "BIHAR", "bihar", "\u092c\u093f\u0939\u093e\u0930"]}
    return {"$and": [{"$or": [{"tenantId": {"$eq": "br", "$not": {"$type": "array"}}}, missing]}]}
