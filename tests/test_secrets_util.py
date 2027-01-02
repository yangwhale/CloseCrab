"""closecrab/infra/secrets.py 和 livekit.room._load_config 的 Secret Manager 读取。

全部 mock，不碰真 Secret Manager / Firestore。
"""

import sys
import types

import pytest

from closecrab.infra import secrets as S


class _Resp:
    def __init__(self, data: bytes):
        self.payload = types.SimpleNamespace(data=data)


class FakeClient:
    def __init__(self, values=None, error=None):
        self.values = values or {}
        self.error = error
        self.calls = []

    def access_secret_version(self, request):
        name = request["name"]
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        if name not in self.values:
            raise LookupError(f"NotFound {name}")
        return _Resp(self.values[name])


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    S.clear_cache()
    for k in ("CLOSECRAB_SECRETS_PROJECT", "CLOSECRAB_LIVEKIT_API_SECRET_NAME",
              "CLOSECRAB_LIVEKIT_NATIVE_SECRET_NAME"):
        monkeypatch.delenv(k, raising=False)
    yield
    S.clear_cache()


def _use(monkeypatch, client):
    monkeypatch.setattr(S, "_get_client", lambda: client)
    return client


def test_reads_latest_default_names_and_strips(monkeypatch):
    from closecrab.constants import SECRETS_PROJECT_DEFAULT as P
    c = _use(monkeypatch, FakeClient({
        f"projects/{P}/secrets/livekit-api-secret/versions/latest": b"api-val\n",
        f"projects/{P}/secrets/livekit-native-secret/versions/latest": b"  native-val ",
    }))
    assert S.livekit_api_secret() == "api-val"
    assert S.livekit_native_secret() == "native-val"
    assert len(c.calls) == 2


def test_cached_in_process(monkeypatch):
    from closecrab.constants import SECRETS_PROJECT_DEFAULT as P
    c = _use(monkeypatch, FakeClient({f"projects/{P}/secrets/livekit-api-secret/versions/latest": b"v"}))
    for _ in range(5):
        assert S.livekit_api_secret() == "v"
    assert len(c.calls) == 1
    S.clear_cache()
    S.livekit_api_secret()
    assert len(c.calls) == 2


def test_env_overrides_project_and_names(monkeypatch):
    monkeypatch.setenv("CLOSECRAB_SECRETS_PROJECT", "proj-x")
    monkeypatch.setenv("CLOSECRAB_LIVEKIT_API_SECRET_NAME", "a-name")
    monkeypatch.setenv("CLOSECRAB_LIVEKIT_NATIVE_SECRET_NAME", "n-name")
    c = _use(monkeypatch, FakeClient({
        "projects/proj-x/secrets/a-name/versions/latest": b"A",
        "projects/proj-x/secrets/n-name/versions/latest": b"N",
    }))
    assert (S.livekit_api_secret(), S.livekit_native_secret()) == ("A", "N")
    assert c.calls == ["projects/proj-x/secrets/a-name/versions/latest",
                       "projects/proj-x/secrets/n-name/versions/latest"]


def test_error_raises_and_is_not_cached(monkeypatch):
    c = _use(monkeypatch, FakeClient(error=PermissionError("403 denied")))
    with pytest.raises(S.SecretUnavailable) as ei:
        S.livekit_api_secret()
    assert isinstance(ei.value.__cause__, PermissionError)
    # 失败不进缓存：权限补上之后同一进程能读到
    c.error = None
    from closecrab.constants import SECRETS_PROJECT_DEFAULT as P
    c.values[f"projects/{P}/secrets/livekit-api-secret/versions/latest"] = b"ok"
    assert S.livekit_api_secret() == "ok"


def test_empty_value_is_error(monkeypatch):
    from closecrab.constants import SECRETS_PROJECT_DEFAULT as P
    _use(monkeypatch, FakeClient({f"projects/{P}/secrets/livekit-api-secret/versions/latest": b"  \n"}))
    with pytest.raises(S.SecretUnavailable):
        S.livekit_api_secret()


def test_error_message_has_no_value(monkeypatch):
    from closecrab.constants import SECRETS_PROJECT_DEFAULT as P
    _use(monkeypatch, FakeClient({f"projects/{P}/secrets/livekit-api-secret/versions/latest": b" "}))
    with pytest.raises(S.SecretUnavailable) as ei:
        S.livekit_api_secret()
    assert "livekit-api-secret" in str(ei.value)


# ── livekit.room._load_config：api_secret 只认 Secret Manager ──────────────

class _Doc:
    def __init__(self, data):
        self._d = data
        self.exists = data is not None

    def get(self):
        return self

    def to_dict(self):
        return self._d


class _FakeFS:
    def __init__(self, bot_doc, shared):
        self.bot_doc, self.shared = bot_doc, shared

    def collection(self, name):
        fs = self

        class _C:
            def document(self, doc_id):
                return _Doc(fs.bot_doc if name == "bots" else fs.shared)
        return _C()


def _patch_firestore(monkeypatch, bot_doc, shared):
    mod = types.ModuleType("google.cloud.firestore")
    mod.Client = lambda **kw: _FakeFS(bot_doc, shared)
    import google.cloud
    monkeypatch.setitem(sys.modules, "google.cloud.firestore", mod)
    monkeypatch.setattr(google.cloud, "firestore", mod, raising=False)


_BOT = {"channels": {"livekit": {"enabled": True, "api_secret": "per-bot-old"}}}
_SHARED = {"url": "wss://sfu.example/lk", "api_key": "APIxyz", "api_secret": "firestore-old"}


def test_load_config_uses_secret_manager(monkeypatch):
    from closecrab.livekit import room as lk_room
    _patch_firestore(monkeypatch, _BOT, _SHARED)
    monkeypatch.setattr(S, "livekit_api_secret", lambda: "from-sm")
    cfg = lk_room._load_config("b1")
    assert cfg == {"url": "wss://sfu.example/lk", "api_key": "APIxyz",
                   "api_secret": "from-sm", "room": "b1"}


def test_load_config_no_firestore_fallback(monkeypatch, caplog):
    from closecrab.livekit import room as lk_room
    _patch_firestore(monkeypatch, _BOT, _SHARED)

    def boom():
        raise S.SecretUnavailable("403")
    monkeypatch.setattr(S, "livekit_api_secret", boom)
    with caplog.at_level("ERROR", logger="closecrab.voice.livekit_out"):
        assert lk_room._load_config("b1") is None
    assert any("api_secret" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")
