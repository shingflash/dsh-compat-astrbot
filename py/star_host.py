#!/usr/bin/env python3
"""star_host.py - load an AstrBot (Python) plugin behind a fake AstrBot API and
speak stdio JSON-lines.

This is not AstrBot itself; it only implements the layer plugins usually touch:
  astrbot.api.logger / event(AstrMessageEvent, filter) / star(Context, Star, register)
  astrbot.api.provider.ProviderRequest / message_components

Protocol (one JSON per line):
  request   {"id":1,"method":"list"}
            {"id":2,"method":"command","params":{"name":"selfdrive","text":"detail"}}
            {"id":3,"method":"tool","params":{"name":"t","args":{}}}
  response  {"id":1,"result":{...}} / {"id":1,"error":"..."}
  event     {"event":"ready","plugin":"...","commands":[...],"tools":[...],"hooks":[...]}
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import inspect
import json
import logging
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

LOG = logging.getLogger("star_host")
logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                    format="[%(levelname)s] %(message)s")

# ---------------------------------------------------------------- fake AstrBot


class MessageResult:
    def __init__(self, text: str):
        self.text = str(text)

    def __str__(self) -> str:
        return self.text


class _MessageObj:
    """Stand-in for AstrBot's AstrBotMessage (event.message_obj): plugins read
    message_obj.group_id / .message / .sender directly."""

    def __init__(self, message_str: str, sender_id: str, group_id: str):
        self.message_str = message_str
        self.message = [Plain(message_str)] if message_str else []
        self.group_id = group_id or None
        self.sender = types.SimpleNamespace(user_id=sender_id or "0",
                                            nickname=sender_id or "local")
        self.self_id = "dsh-compat"
        self.message_id = ""
        self.raw_message = None
        self.type = "group" if group_id else "private"


class AstrMessageEvent:
    def __init__(self, message_str: str = "", sender_id: str = "",
                 group_id: str = "", admin: bool = False):
        self.message_str = message_str
        self.sender_id = sender_id
        self.group_id = group_id
        self.unified_msg_origin = f"local:{sender_id or '0'}"
        self.message_obj = _MessageObj(message_str, sender_id, group_id)
        self._admin = bool(admin)
        self._extras: dict = {}
        # outbound messages: there is no chat transport behind the host, so send()
        # records what the plugin tried to push instead of delivering it.
        self.sent: list = []

    async def send(self, message) -> None:
        self.sent.append(str(message))
        LOG.info("event.send (captured, not delivered): %s", str(message)[:200])

    def plain_result(self, text: str) -> MessageResult:
        return MessageResult(text)

    def is_admin(self) -> bool:
        return self._admin

    def get_sender_id(self) -> str:
        return self.sender_id

    def get_group_id(self) -> str:
        return self.group_id

    def get_message_str(self) -> str:
        return self.message_str

    def get_self_id(self) -> str:
        return self.message_obj.self_id

    def get_extra(self, key: str = "", default=None):
        return self._extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self._extras[key] = value


class ProviderRequest:
    def __init__(self, system_prompt: str = ""):
        self.system_prompt = system_prompt
        self.prompt = ""
        self.contexts: list = []
        self.conversation = None


class _ProviderManager:
    """Provider registry shaped like AstrBot's ProviderManager.

    Filled from DSH_COMPAT_PROVIDERS (see _make_providers); with no provider
    configured the containers stay empty so plugins see an honest answer.
    Plugins inspect .inst_map / *_provider_insts before falling back to
    get_provider_by_id; real containers avoid a permissive _AnyCallable that
    fails isinstance / iteration checks.
    """

    def __init__(self, chat=None, embedding=None):
        self.provider_insts: list = list(chat or [])
        self.embedding_provider_insts: list = list(embedding or [])
        self.rerank_provider_insts: list = []
        self.stt_provider_insts: list = []
        self.tts_provider_insts: list = []
        self.inst_map: dict = {}
        for p in self.provider_insts + self.embedding_provider_insts:
            self.inst_map[p.provider_id] = p


class LLMResponse:
    """Stand-in for astrbot.core.provider.entities.LLMResponse."""

    def __init__(self, completion_text: str = "", role: str = "assistant",
                 is_chunk: bool = False, raw_completion=None,
                 result_chain=None, usage=None):
        self.completion_text = completion_text or ""
        self.role = role
        self.is_chunk = is_chunk
        self.raw_completion = raw_completion
        self.result_chain = result_chain
        self.usage = usage or {}
        self.reasoning_content = ""
        self.id = None
        self.tools_calls = []

    def __str__(self) -> str:
        return self.completion_text


class _ProviderMeta:
    def __init__(self, pid: str, model: str, kind: str, provider_type: str):
        self.id = pid
        self.model = model
        self.type = provider_type
        self.provider_type = provider_type
        self.kind = kind
        self.probabilistic = True


def _post_json(url: str, payload: dict, api_key: str = "", timeout: float = 120.0) -> dict:
    import urllib.error
    import urllib.request
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"provider HTTP {e.code}: {detail}") from e
    except Exception as e:
        raise RuntimeError(f"provider request failed: {type(e).__name__}: {e}") from e
    try:
        return json.loads(raw)
    except Exception as e:
        raise RuntimeError(f"provider returned non-JSON: {raw[:200]}") from e


class Provider:
    """Stand-in for astrbot.core.provider.provider.Provider backed by an
    OpenAI-compatible HTTP endpoint (chat/completions + embeddings).

    Configured via DSH_COMPAT_PROVIDERS, never implicitly: no env means no
    provider and plugins keep their "no provider available" path.
    """

    def __init__(self, provider_config: dict | None = None, **_kw):
        self.provider_config = dict(provider_config or {})

    # -- metadata
    def meta(self):
        c = self.provider_config
        return _ProviderMeta(str(c.get("id", "provider")), str(c.get("model", "")),
                             str(c.get("kind", "chat")),
                             str(c.get("type", "openai_chat_completion")))

    @property
    def provider_id(self) -> str:
        return str(self.provider_config.get("id", "provider"))

    @property
    def model_name(self) -> str:
        return str(self.provider_config.get("model", ""))

    def _url(self, path: str) -> str:
        base = str(self.provider_config.get("base_url", "")).rstrip("/")
        if not base:
            raise RuntimeError(f"provider {self.provider_id} has no base_url configured")
        return f"{base}/{path}"

    # -- chat
    async def text_chat(self, prompt=None, session_id=None, contexts=None,
                        system_prompt=None, image_urls=None, **kwargs) -> LLMResponse:
        del session_id, image_urls, kwargs
        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": str(system_prompt)})
        for c in contexts or []:
            if isinstance(c, dict) and c.get("role") in ("system", "user", "assistant"):
                messages.append({"role": c["role"], "content": str(c.get("content") or "")})
        if prompt is not None:
            messages.append({"role": "user", "content": str(prompt)})
        payload = {"model": self.model_name, "messages": messages, "stream": False}
        data = await asyncio.to_thread(
            _post_json, self._url("chat/completions"), payload,
            str(self.provider_config.get("api_key", "")),
            float(self.provider_config.get("timeout", 120.0)))
        choices = data.get("choices") or []
        text = ""
        if choices:
            msg = choices[0].get("message") or {}
            text = msg.get("content") or choices[0].get("text") or ""
        return LLMResponse(completion_text=text, raw_completion=data,
                           usage=data.get("usage") or {})

    async def text_chat_stream(self, prompt=None, session_id=None, contexts=None,
                               system_prompt=None, **kwargs):
        # Buffered one-shot delivered as a single chunk: plugins that accumulate
        # chunk.completion_text behave the same as with a real stream.
        resp = await self.text_chat(prompt=prompt, session_id=session_id,
                                    contexts=contexts, system_prompt=system_prompt, **kwargs)
        resp.is_chunk = True
        yield resp

    # -- embeddings
    async def get_embeddings(self, texts) -> list[list[float]]:
        if isinstance(texts, str):
            texts = [texts]
        payload = {"model": self.model_name, "input": [str(t) for t in texts]}
        data = await asyncio.to_thread(
            _post_json, self._url("embeddings"), payload,
            str(self.provider_config.get("api_key", "")),
            float(self.provider_config.get("timeout", 120.0)))
        rows = data.get("data") or []
        if rows and isinstance(rows[0], dict) and "index" in rows[0]:
            rows = sorted(rows, key=lambda r: r.get("index", 0))
        vectors = [list(map(float, r.get("embedding") or [])) for r in rows]
        if len(vectors) != len(texts):
            raise RuntimeError(
                f"embedding provider returned {len(vectors)} vectors for {len(texts)} inputs")
        if vectors and vectors[0]:
            self.provider_config["_dim"] = len(vectors[0])
        return vectors

    async def get_embedding(self, text: str) -> list[float]:
        return (await self.get_embeddings([text]))[0]

    async def get_embeddings_batch(self, contents, batch_size=None, **_kw):
        del batch_size, _kw
        return await self.get_embeddings(contents)

    def get_dim(self) -> int:
        c = self.provider_config
        dim = c.get("dim") or c.get("_dim")
        if dim:
            return int(dim)
        try:
            data = _post_json(self._url("embeddings"),
                              {"model": self.model_name, "input": ["dimension probe"]},
                              str(c.get("api_key", "")), float(c.get("timeout", 30.0)))
            vec = ((data.get("data") or [{}])[0]).get("embedding") or []
            dim = len(vec)
        except Exception as e:
            LOG.warning("provider %s: get_dim probe failed: %s", self.provider_id, e)
            return 0
        if dim:
            c["_dim"] = int(dim)
        return int(dim or 0)


def _make_providers() -> tuple[list, list]:
    """Build providers from the DSH_COMPAT_PROVIDERS env var (JSON array).

    Entry: {"id": "...", "kind": "chat"|"embedding", "base_url": ".../v1",
            "api_key": "...", "model": "...", "dim": 768}
    Unset env -> no providers, preserving the previous honest-empty behaviour.
    """
    import os
    raw = (os.environ.get("DSH_COMPAT_PROVIDERS") or "").strip()
    if not raw:
        return [], []
    try:
        entries = json.loads(raw)
    except Exception as e:
        LOG.warning("DSH_COMPAT_PROVIDERS is not valid JSON: %s", e)
        return [], []
    if isinstance(entries, dict):
        entries = entries.get("providers") or []
    chat, embed = [], []
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict) or not e.get("base_url") or not e.get("model"):
            LOG.warning("DSH_COMPAT_PROVIDERS entry ignored (needs base_url + model): %r", e)
            continue
        p = Provider(e)
        if str(e.get("kind") or "chat").lower().startswith("embed"):
            embed.append(p)
        else:
            chat.append(p)
    return chat, embed


class Context:
    def __init__(self, config: dict | None = None):
        self.config = config or {}
        self._llm_tools: list = []
        self._chat_providers, self._embedding_providers = _make_providers()
        self.provider_manager = _ProviderManager(self._chat_providers, self._embedding_providers)

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        LOG.debug("Context.%s is not emulated; returning a permissive no-op", name)
        return _AnyCallable()

    def add_llm_tools(self, *tools) -> None:
        self._llm_tools.extend(tools)

    def get_config(self) -> dict:
        return self.config

    # Provider queries. With DSH_COMPAT_PROVIDERS set these are real Provider
    # objects; with it unset the honest answer is [] / None (never an
    # _AnyCallable, which crashes plugins on len() / [0]).
    def get_all_providers(self) -> list:
        return list(self._chat_providers)

    def get_all_tts_providers(self) -> list:
        return []

    def get_all_stt_providers(self) -> list:
        return []

    def get_all_embedding_providers(self) -> list:
        return list(self._embedding_providers)

    def get_all_rerank_providers(self) -> list:
        return []

    def get_provider_by_id(self, provider_id=None, *a, **k):
        if provider_id is None:
            return None
        return self.provider_manager.inst_map.get(str(provider_id))

    def get_using_provider(self, umo=None, *a, **k):
        return self._chat_providers[0] if self._chat_providers else None

    async def get_using_provider_async(self, umo=None, *a, **k):
        return self.get_using_provider(umo)


class _AnyCallable:
    """Callable, awaitable and attribute-permissive: plugins use unknown Star
    helpers as `await self.x(...)`, `self.x.y(...)` and `self.x.y.z` alike."""

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return self

    def __call__(self, *_a, **_k):
        return self

    def __await__(self):
        async def _result():
            return ""
        return _result().__await__()


class Star:
    def __init__(self, context: Context | None = None, config: dict | None = None):
        self.context = context or Context(config)

    def __getattr__(self, name: str):
        """AstrBot's Star base class ships helpers we do not emulate
        (html_render, text_to_image, ...). Degrade to an async no-op instead of
        crashing the plugin the first time it calls one."""
        if name.startswith("__"):
            raise AttributeError(name)
        LOG.debug("Star.%s is not emulated; returning a permissive no-op", name)
        return _AnyCallable()


class _Decorator:
    """The result of calling an unmodelled filter: applying it is a no-op."""

    def __call__(self, fn, *_a, **_k):
        return fn


class _Permissive:
    """Stand-in for an unmodelled AstrBot enum member or filter.

    `filter.PRIVATE_MESSAGE`, `filter.EventMessageType.PRIVATE_MESSAGE` and
    `@filter.permission_type(...)` all have to work from the same object.
    """

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return self

    def __getitem__(self, _item):
        return self

    def __or__(self, _other):
        return self

    def __ror__(self, _other):
        return self

    def __call__(self, *_a, **_k):
        return _Decorator()


class _CommandGroup:
    """What @filter.command_group returns in AstrBot: members are declared with
    @group.command("sub"). Commands surface as "<group> <sub>"."""

    def __init__(self, name: str):
        self.name = name

    def command(self, name: str | None = None, **_kw):
        def deco(fn):
            fn.__astrbot_command__ = f"{self.name} {name or fn.__name__}"
            return fn
        return deco

    def group(self, name: str | None = None):
        return _CommandGroup(f"{self.name} {name or ''}".strip())

    def __call__(self, *a, **k):
        return None


class _Filter:
    """Record decorator metadata as function attributes; the host scans them."""

    def command(self, name: str | None = None, alias=None, **_kw):
        def deco(fn):
            fn.__astrbot_command__ = name or fn.__name__
            return fn
        return deco

    def llm_tool(self, name: str | None = None, **_kw):
        def deco(fn):
            fn.__astrbot_tool__ = name or fn.__name__
            return fn
        return deco

    def on_llm_request(self, **_kw):
        def deco(fn):
            fn.__astrbot_hook__ = "on_llm_request"
            return fn
        return deco

    def command_group(self, name: str | None = None):
        def deco(fn):
            group = _CommandGroup(name or fn.__name__)
            return group
        return deco

    def event_message_type(self, *a, **kw):
        def deco(fn):
            return fn
        return deco

    def __getattr__(self, name: str):
        """Any filter we do not model (regex, permission_type, on_decorating_result,
        after_message_sent, PRIVATE_MESSAGE, ...) must degrade to a no-op, not blow
        up the whole plugin at import time."""
        if name.startswith("__"):
            raise AttributeError(name)
        LOG.debug("filter.%s is not emulated; using a permissive stub", name)
        return _Permissive()


filter = _Filter()
logger = LOG


class StarTools:
    @staticmethod
    def get_data_dir(name: str = "", *, plugin_name: str = "", **_kw) -> Path:
        """Real AstrBot derives the plugin's data dir from the caller; most plugins
        just call get_data_dir() with no argument."""
        name = name or plugin_name
        if not name:
            import inspect as _inspect
            for frame in _inspect.stack()[1:6]:
                mod = frame.frame.f_globals.get("__name__", "")
                if mod and mod not in ("star_host", "astrbot_plugin_under_test", "__main__") and "." in mod or mod.startswith("astrbot_plugin"):
                    name = mod.split(".")[-1] if not mod.startswith("astrbot_plugin") else mod.split(".")[0]
                    break
        name = name or "default"
        p = Path.home() / ".dsh_compat_astrbot" / name
        p.mkdir(parents=True, exist_ok=True)
        return p


@dataclass
class FunctionTool:
    """Stand-in for astrbot.api.FunctionTool: plugins subclass it with @dataclass."""

    name: str = ""
    description: str = ""
    parameters: dict = field(default_factory=dict)
    handler: object = None


class Plain:
    def __init__(self, text: str = ""):
        self.text = str(text)

    def __str__(self) -> str:
        return self.text


class MessageChain(list):
    """Stand-in for astrbot.core.message.message_event_result.MessageChain."""

    def __init__(self, chain=None):
        super().__init__(chain or [])

    def __str__(self) -> str:
        return "\n".join(str(c) for c in self)

    def message(self, text: str):
        self.append(Plain(text))
        return self


class MessageEventResult(list):
    """Stand-in for astrbot.api.event.MessageEventResult: a component chain that
    real plugins build with .message() / append and return from a handler."""

    def __init__(self, chain: list | None = None):
        super().__init__(chain or [])
        self.message_str = ""

    def message(self, text: str):
        self.message_str = str(text)
        return self

    def use_t2i(self, _flag: bool = True):
        return self

    def __str__(self) -> str:
        if self.message_str:
            return self.message_str
        return "\n".join(str(c) for c in self)


class _StubModule(types.ModuleType):
    """Forgiving module: an unknown attribute becomes a permissive class.

    The hook has to live in the module dict (PEP 562); a `__getattr__` defined on
    the ModuleType subclass is never consulted by CPython.
    """

    def __init__(self, name: str):
        super().__init__(name)
        self.__path__ = []
        self.__dict__["__getattr__"] = self._auto

    def _auto(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        # a real (fake) submodule may already be registered: hand that back instead
        # of shadowing it with a stub class.
        mod = sys.modules.get(f"{self.__name__}.{name}")
        if mod is not None:
            setattr(self, name, mod)
            return mod
        LOG.debug("astrbot stub: %s.%s auto-created", self.__name__, name)

        def _init(_self, *a, **k):
            _self.args, _self.kwargs = a, k

        def _getattr(_self, item):
            raise AttributeError(item)

        def _call(_self, *a, **k):
            if len(a) == 1 and not k and (inspect.isfunction(a[0]) or inspect.ismethod(a[0])):
                return a[0]
            return _self

        class _StubMeta(type):
            # StarTools.get_data_dir(...) and friends: class-level use must work
            # both as a call and as an attribute chain (obj.method(...)).
            def __getattr__(cls, item):
                # dunders must stay absent: stdlib/pydantic dataclasses probe
                # __dataclass_fields__ and would iterate our stub.
                if item.startswith("__"):
                    raise AttributeError(item)
                return _Permissive()

            def __getitem__(cls, _item):
                return cls

        stub = _StubMeta(name, (), {
            "__init__": _init, "__getattr__": _getattr, "__call__": _call,
            # plugins subclass generics: FunctionTool[AstrAgentContext]
            "__class_getitem__": classmethod(lambda cls, _item: cls),
        })
        setattr(self, name, stub)
        return stub


class _StubLoader:
    def create_module(self, spec):
        mod = _StubModule(spec.name)
        mod.__path__ = []
        return mod

    def exec_module(self, module):
        pass


class _AstrbotStubFinder:
    """Last-resort: astrbot.core.* / astrbot.api.* paths we did not model still
    import, so a plugin fails only on the feature it actually uses."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "astrbot" or fullname.startswith("astrbot."):
            import importlib.machinery
            return importlib.machinery.ModuleSpec(fullname, _StubLoader(), is_package=True)
        return None


def _install_fake_astrbot() -> None:
    api = _StubModule("astrbot.api")
    api.logger = LOG
    api.StarTools = StarTools
    api.FunctionTool = FunctionTool

    ev = _StubModule("astrbot.api.event")
    ev.AstrMessageEvent = AstrMessageEvent
    ev.MessageEventResult = MessageEventResult
    ev.filter = filter

    star = _StubModule("astrbot.api.star")
    star.Context = Context
    star.Star = Star
    star.StarTools = StarTools

    def register(name, author="", desc="", version="", *args, **extra):
        def deco(cls):
            cls.__astrbot_meta__ = {"name": name, "author": author,
                                    "desc": desc, "version": version,
                                    **{k: v for k, v in extra.items()}}
            return cls
        return deco
    star.register = register

    prov = _StubModule("astrbot.api.provider")
    prov.ProviderRequest = ProviderRequest
    prov.Provider = Provider
    prov.LLMResponse = LLMResponse

    comp = _StubModule("astrbot.api.message_components")
    comp.Plain = Plain

    astrbot = _StubModule("astrbot")
    astrbot.api = api
    api.event, api.star, api.provider, api.message_components = ev, star, prov, comp

    # astrbot.api.all re-exports the public surface; `from astrbot.api.all import *`
    # is the most common import line in real plugins.
    allmod = _StubModule("astrbot.api.all")
    exported = {
        "AstrMessageEvent": AstrMessageEvent,
        "MessageEventResult": MessageEventResult,
        "MessageChain": MessageChain,
        "filter": filter,
        "logger": LOG,
        "Plain": Plain,
        "ProviderRequest": ProviderRequest,
        "Context": Context,
        "Star": Star,
        "StarTools": StarTools,
        "register": register,
        "FunctionTool": FunctionTool,
        "Provider": Provider,
        "LLMResponse": LLMResponse,
    }
    for k, v in exported.items():
        setattr(allmod, k, v)
    extra = ["BaseMessageComponent", "MessageChain", "At", "AtAll", "Image", "Reply",
             "Record", "Video", "File", "EventMessageType", "PermissionType",
             "MessageType", "FunctionTool", "AstrBotConfig",
             "TextPart", "ImagePart", "ToolSet"]
    for name in extra:
        getattr(allmod, name)            # auto-creates the permissive stub class
    allmod.__all__ = list(exported) + extra
    api.all = allmod

    core = _StubModule("astrbot.core")
    core_star = _StubModule("astrbot.core.star")
    core_tools = _StubModule("astrbot.core.star.star_tools")
    core_tools.StarTools = StarTools
    core_star.star_tools = core_tools
    core.star = core_star

    # astrbot.core.message.message_event_result: real MessageChain lives here
    # (plugins import it directly for event.send(...) / manual pushes).
    core_msg = _StubModule("astrbot.core.message")
    mer = types.ModuleType("astrbot.core.message.message_event_result")
    mer.MessageChain = MessageChain
    mer.MessageEventResult = MessageEventResult
    mer.__path__ = []
    core_msg.message_event_result = mer
    core.message = core_msg

    # astrbot.core.provider.provider / .entities: plugins import Provider and
    # LLMResponse from here and run isinstance checks against them, so they must
    # be the same classes Context hands out.
    core_prov = _StubModule("astrbot.core.provider")
    cp_provider = _StubModule("astrbot.core.provider.provider")
    cp_provider.Provider = Provider
    cp_entities = _StubModule("astrbot.core.provider.entities")
    cp_entities.LLMResponse = LLMResponse
    core_prov.provider = cp_provider
    core_prov.entities = cp_entities
    core.provider = core_prov

    # astrbot.core.utils.astrbot_path: plugins call these to find their data dir.
    # Root it at the real AstrBot data dir so paths match what plugins expect.
    import os as _os
    _data = Path(_os.environ.get("ASTRBOT_DATA_DIR") or (Path.home() / "data"))
    utils = _StubModule("astrbot.core.utils")
    apath = types.ModuleType("astrbot.core.utils.astrbot_path")
    apath.get_astrbot_path = lambda: str(_data.parent)
    apath.get_astrbot_root = lambda: str(_data.parent)
    apath.get_astrbot_data_path = lambda: str(_data)
    apath.get_astrbot_config_path = lambda: str(_data / "config")
    apath.get_astrbot_plugin_path = lambda: str(_data / "plugins")
    apath.get_astrbot_plugin_data_path = lambda: str(_data / "plugin_data")
    apath.get_astrbot_temp_path = lambda: str(_data / "temp")
    apath.get_astrbot_workspaces_path = lambda: str(_data / "workspaces")
    apath.get_astrbot_skills_path = lambda: str(_data / "skills")
    apath.get_astrbot_backups_path = lambda: str(_data / "backups")
    utils.astrbot_path = apath
    core.utils = utils

    for mod in (astrbot, api, ev, star, prov, comp, allmod, core, core_star, core_tools,
                core_msg, mer, core_prov, cp_provider, cp_entities, utils, apath):
        mod.__path__ = []          # make them packages, else astrbot.core fails
        sys.modules[mod.__name__] = mod
    if not any(isinstance(f, _AstrbotStubFinder) for f in sys.meta_path):
        sys.meta_path.append(_AstrbotStubFinder())


# ---------------------------------------------------------------- load & call


def _seed_star_imports(allmod, plugin_dir: Path) -> None:
    """`from astrbot.api.all import *` copies the module dict, so any name the
    plugin expects but we do not export becomes a NameError at import time.
    Read the plugin's own AST and pre-create the missing Capitalized names."""
    import ast

    wanted: set[str] = set()
    for py in plugin_dir.rglob("*.py"):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        star = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom) and not n.level and n.module
            and n.module.startswith("astrbot") and any(a.name == "*" for a in n.names)
        ]
        if not star:
            continue
        bound = {n.name for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        bound |= {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign)
                  for t in n.targets if isinstance(t, ast.Name)}
        bound |= {a.asname or a.name for n in ast.walk(tree)
                  if isinstance(n, (ast.Import, ast.ImportFrom))
                  for a in n.names if a.name != "*"}
        for n in ast.walk(tree):
            if (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                    and n.id not in bound and n.id[:1].isupper()):
                wanted.add(n.id)
    for name in wanted:
        if name not in allmod.__dict__:
            getattr(allmod, name)       # permissive stub class, via _StubModule
    allmod.__all__ = [k for k in allmod.__dict__ if not k.startswith("_")]


def load_plugin(plugin_dir: str, config: dict) -> Star:
    main_py = Path(plugin_dir) / "main.py"
    if not main_py.exists():
        raise FileNotFoundError(f"main.py not found: {main_py}")
    _install_fake_astrbot()
    try:
        _seed_star_imports(sys.modules["astrbot.api.all"], Path(plugin_dir))
    except Exception as e:              # never block loading over a seeding miss
        LOG.debug("star-import seeding skipped: %s", e)
    # Load main.py as a package so relative imports ("from .utils import x")
    # resolve; they are extremely common in real AstrBot plugins.
    pkg = "astrbot_plugin_under_test"
    spec = importlib.util.spec_from_file_location(
        pkg, str(main_py), submodule_search_locations=[str(Path(plugin_dir).resolve())])
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {main_py}")
    mod = importlib.util.module_from_spec(spec)
    if str(Path(plugin_dir).resolve()) not in sys.path:
        sys.path.insert(0, str(Path(plugin_dir).resolve()))
    sys.modules[pkg] = mod
    spec.loader.exec_module(mod)

    ctx = Context(config)
    for _, obj in vars(mod).items():
        if inspect.isclass(obj) and issubclass(obj, Star) and obj is not Star:
            params = list(inspect.signature(obj.__init__).parameters)[1:]
            if "config" in params:
                return obj(ctx, config)
            return obj(ctx)
    raise RuntimeError("main.py defines no Star subclass")


# Tools registered through ctx.add_llm_tools() in __init__ (FunctionTool
# instances) live here so the JSON frames only carry serialisable metadata.
_CTX_TOOLS: dict[str, object] = {}


class _ToolContext:
    """Permissive stand-in for AstrBot's ContextWrapper[AstrAgentContext]."""

    def __init__(self):
        self.context = _AnyCallable()
        self.event = AstrMessageEvent(admin=True)
        self.conversation = None

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return _AnyCallable()


def _ctx_tool_meta(tool) -> dict:
    name = str(getattr(tool, "name", "") or "") or type(tool).__name__
    desc = str(getattr(tool, "description", "") or "")
    params = getattr(tool, "parameters", None)
    meta = {"name": name, "attr": None, "source": "context",
            "description": desc.split("\n\n")[0][:400]}
    if isinstance(params, dict):
        meta["parameters"] = params
    return meta


def collect(inst: Star) -> dict:
    commands, tools, hooks = [], [], []
    seen: set[str] = set()
    for cls in type(inst).__mro__:
        for attr, fn in vars(cls).items():
            if attr in seen or not callable(fn):
                continue
            seen.add(attr)
            if hasattr(fn, "__astrbot_command__"):
                commands.append({"name": fn.__astrbot_command__, "attr": attr})
            if hasattr(fn, "__astrbot_tool__"):
                doc = inspect.getdoc(fn) or ""
                tools.append({"name": fn.__astrbot_tool__, "attr": attr,
                              "source": "decorator",
                              "description": doc.split("\n\n")[0][:400]})
            if hasattr(fn, "__astrbot_hook__"):
                hooks.append({"name": fn.__astrbot_hook__, "attr": attr})
    # FunctionTool instances registered via self.context.add_llm_tools(...)
    ctx = getattr(inst, "context", None)
    names = {t["name"] for t in tools}
    for tool in getattr(ctx, "_llm_tools", None) or []:
        try:
            meta = _ctx_tool_meta(tool)
        except Exception as e:          # a broken tool must not hide the good ones
            LOG.debug("skipping ctx tool: %s", e)
            continue
        if meta["name"] in names:
            continue
        names.add(meta["name"])
        _CTX_TOOLS[meta["name"]] = tool
        tools.append(meta)
    return {"commands": commands, "tools": tools, "hooks": hooks}


async def _consume(ret):
    if inspect.isasyncgen(ret):
        outs = []
        async for item in ret:
            outs.append(item)
        return outs
    if inspect.iscoroutine(ret):
        return await ret
    return ret


def _to_text(ret) -> str:
    if ret is None:
        return ""
    if isinstance(ret, (MessageResult, MessageEventResult)):
        return str(ret)
    if isinstance(ret, (list, tuple)):
        return "\n".join(_to_text(x) for x in ret if x is not None)
    return str(ret)


async def call_command(inst: Star, attr: str, text: str, admin: bool) -> str:
    fn = getattr(inst, attr)
    event = AstrMessageEvent(message_str=text, admin=admin)
    params = inspect.signature(fn).parameters
    args = [event]
    if len(params) >= 3:  # self, event, arg
        parts = text.split(maxsplit=1)
        args.append(parts[1] if len(parts) > 1 else "")
    return _to_text(await _consume(fn(*args)))


async def call_tool(inst: Star, attr: str, tool_name: str, args: dict) -> str:
    fn = getattr(inst, attr)
    event = AstrMessageEvent(admin=True)
    kwargs = dict(args or {})
    params = inspect.signature(fn).parameters
    if "event" in params:
        kwargs["event"] = event
    return _to_text(await _consume(fn(**kwargs)))


async def call_ctx_tool(name: str, args: dict) -> str:
    """Invoke a FunctionTool instance registered through ctx.add_llm_tools().

    AstrBot tools expose `async def call(self, context, **kwargs)` with either
    named parameters or **kwargs, so the accepted kwargs are filtered against
    the signature and a permissive context wrapper is passed positionally."""
    tool = _CTX_TOOLS.get(name)
    if tool is None:
        raise KeyError(f"no such tool: {name}")
    fn = None
    for cand in ("call", "run", "handler", "func", "__call__"):
        fn = getattr(tool, cand, None)
        if callable(fn):
            break
    if fn is None:
        raise RuntimeError(f"tool {name} has no callable entry")
    kwargs = dict(args or {})
    pos = []
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        plist = list(sig.parameters.values())
        accepts_kwargs = any(p.kind is p.VAR_KEYWORD for p in plist)
        if plist and plist[0].name in ("context", "ctx", "run_context") \
                and plist[0].name not in kwargs:
            pos.append(_ToolContext())
            plist = plist[1:]
        if not accepts_kwargs:
            allowed = {p.name for p in plist
                       if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
            kwargs = {k: v for k, v in kwargs.items() if k in allowed}
    return _to_text(await _consume(fn(*pos, **kwargs)))


async def call_hook(inst: Star, attr: str, text: str, system_prompt: str) -> str:
    fn = getattr(inst, attr)
    event = AstrMessageEvent(message_str=text)
    req = ProviderRequest(system_prompt)
    await _consume(fn(event, req))
    return req.system_prompt


# ---------------------------------------------------------------- stdio loop


def write_frame(obj: dict) -> None:
    try:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except UnicodeEncodeError:
        # Last resort if stdout could not be switched to utf-8.
        sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
    sys.stdout.flush()


async def main_async(args) -> int:
    cfg = {}
    if args.config:
        try:
            cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
        except Exception as e:
            write_frame({"event": "fatal", "error": f"cannot read config: {e}"})
            return 2
    try:
        inst = load_plugin(args.plugin, cfg)
        if getattr(args, "init", False):
            # opt-in only: probe stays side-effect free unless --init is passed.
            timeout = float(getattr(args, "init_timeout", 30.0))
            before = len(collect(inst)["tools"])
            holder = None
            for cls in type(inst).__mro__:
                if "initialize" in vars(cls):
                    holder = getattr(inst, "initialize")
                    break
            err = None
            if holder is not None:
                try:
                    await asyncio.wait_for(_consume(holder()), timeout=timeout)
                except Exception as e:
                    err = f"{type(e).__name__}: {e}"
            # Plugins like livingmemory start a background init task in __init__;
            # give those tasks a bounded chance to register their tools.
            cur = asyncio.current_task()
            loop_ = asyncio.get_running_loop()
            deadline = loop_.time() + timeout
            while loop_.time() < deadline:
                bg = [t for t in asyncio.all_tasks() if t is not cur and not t.done()]
                if not bg:
                    break
                if len(collect(inst)["tools"]) != before:
                    await asyncio.sleep(0.2)
                    break
                await asyncio.sleep(0.2)
            after = len(collect(inst)["tools"])
            write_frame({"event": "init", "ran": holder is not None,
                         "tools_before": before, "tools_after": after,
                         "error": err})
        info = collect(inst)
    except Exception as e:
        write_frame({"event": "fatal", "error": f"{type(e).__name__}: {e}"})
        return 2

    write_frame({"event": "ready", "plugin": Path(args.plugin).name,
                 "commands": [c["name"] for c in info["commands"]],
                 "tools": [t["name"] for t in info["tools"]],
                 "hooks": [h["name"] for h in info["hooks"]]})

    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        try:
            if method == "list":
                result = {"plugin": Path(args.plugin).name, **info}
            elif method == "command":
                target = next((c for c in info["commands"] if c["name"] == params.get("name")), None)
                if not target:
                    raise KeyError(f"no such command: {params.get('name')}")
                result = await call_command(inst, target["attr"], params.get("text", ""),
                                            bool(params.get("admin")))
            elif method == "tool":
                target = next((t for t in info["tools"] if t["name"] == params.get("name")), None)
                if not target:
                    raise KeyError(f"no such tool: {params.get('name')}")
                if target.get("attr"):
                    result = await call_tool(inst, target["attr"], params.get("name"),
                                             params.get("args") or {})
                else:
                    result = await call_ctx_tool(params.get("name"),
                                                 params.get("args") or {})
            elif method == "hook":
                if not info["hooks"]:
                    raise KeyError("plugin defines no on_llm_request")
                result = params.get("system_prompt", "")
                for hook in info["hooks"]:
                    result = await call_hook(inst, hook["attr"], params.get("text", ""), result)
            elif method == "shutdown":
                write_frame({"id": rid, "result": True})
                break
            else:
                raise KeyError(f"unknown method: {method}")
            write_frame({"id": rid, "result": result})
        except Exception as e:
            write_frame({"id": rid, "error": f"{type(e).__name__}: {e}"})
    return 0


def _force_utf8_stdio() -> None:
    """Windows console/python default is gbk (cp936); plugin output contains
    emoji and would raise UnicodeEncodeError mid-frame. Node reads utf-8."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main() -> int:
    _force_utf8_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--plugin", required=True)
    ap.add_argument("--config", default="")
    ap.add_argument("--init", action="store_true",
                    help="call plugin.initialize() once before probing (opt-in)")
    ap.add_argument("--init-timeout", type=float, default=30.0)
    args = ap.parse_args()
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
