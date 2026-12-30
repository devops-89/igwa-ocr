from contextvars import ContextVar

from backend.legacy_bihar import tenant_scope

# AnyIO propagates the ASGI task context into worker threads.
actor = ContextVar("chatbot_actor")


def tenant_id() -> str:
    return actor.get().tenant_id


def read_scope(owner):
    user = actor.get()
    legacy = getattr(user, "legacy", False) and owner == user.user_id
    return tenant_scope(user.tenant_id, legacy)
