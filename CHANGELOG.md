# CHANGELOG

## Unreleased

- README rewritten as bilingual (English + 中文) with badges and a sectioned layout
- star_host: real provider shim — `Provider` / `LLMResponse` backed by any
  OpenAI-compatible endpoint (chat/completions + embeddings), configured via the
  `DSH_COMPAT_PROVIDERS` env var (JSON array of `{id, kind, base_url, api_key,
  model, dim}`). Unset env keeps the previous honest-empty behaviour. Context
  now returns these instances from `get_all_providers`,
  `get_all_embedding_providers`, `get_provider_by_id`, `get_using_provider(_async)`;
  `astrbot.core.provider.provider` / `.entities` expose the same classes.

## 1.0.2

- All in-code instruction text switched to English (comments, errors, protocol
  docs, CLI messages)
- Python interpreter auto-detection: `--python` -> `PYTHON` -> `py -3` ->
  `python3` -> `python`, each validated with `--version`
- Clear error when no Python 3 is found
- Verified end to end with Node v24.21.0 on real plugins

## 1.0.1

- Folded into 1.0.2 (not published separately): interpreter probe fix and
  documentation of the verified runtime

## 1.0.0

- First release: Node host + fake AstrBot API in Python
- Supports command / llm_tool / on_llm_request
- stdio JSON-lines protocol with `--probe` and `--rpc`
