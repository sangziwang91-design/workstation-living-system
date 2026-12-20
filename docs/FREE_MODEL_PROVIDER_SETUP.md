# Free-model provider integration for WLS RSI

## Decision

WLS should use free inference first, with a provider-neutral adapter and a strict zero-spend ceiling. The current OpenAICompatibleProposalPort already supports the OpenAI chat-completions wire contract; the missing capability was provider-specific URL paths. The adapter now accepts a separately validated endpoint_path, so one transport can reach multiple compatible hosts without embedding provider-specific credentials or SDKs.

## Verified provider options (20 December 2026)

| Provider | Free access evidence | WLS-compatible endpoint | Important limits / caveats |
|---|---|---|---|
| Google Gemini API | Gemini API has a free tier; current per-model quota is shown in AI Studio | Base URL: https://generativelanguage.googleapis.com/v1beta/openai; path: /chat/completions; model ID from AI Studio | Free-tier prompts/responses may be used to improve Google products. Send only public/synthetic WLS fixtures and source, never owner-private context. |
| Groq | Free developer tier with per-model rate limits | Base URL: https://api.groq.com/openai/v1; path: /chat/completions | Limits vary by model and organization; inspect the live console. |
| OpenRouter | Free :free model routes | Base URL: https://openrouter.ai/api/v1; path: /chat/completions | Free variants are rate-limited; current published limit is 20 RPM and 50 requests/day unless credits have been purchased. Model availability changes. |
| Cloudflare Workers AI | 10,000 Neurons/day free allocation | Requires account-specific URL, model route and token; verify the selected model's billing eligibility | Some frontier models require a paid plan or prepaid credits. Not a default candidate until its exact route and free eligibility are confirmed. |
| Moonshot Kimi API | No permanent free API tier verified | Base URL: https://api.moonshot.ai/v1; path: /chat/completions | Direct API requires a funded balance; consumer Kimi app access is not an API quota. Do not select under zero-spend policy. |
| Z.AI / GLM | API supports OpenAI-compatible chat completions | Base URL: https://api.z.ai/api/paas/v4; path: /chat/completions | Do not assume a free quota from the API protocol alone. Confirm account pricing before use. |

Free-tier quotas, model names, privacy terms and regional availability change. Recheck the provider console immediately before each experiment. A free web chat subscription or coding-agent quota is not automatically an API entitlement and must not be scraped or reverse-proxied into WLS.

## Current WLS configuration

The manual rsi-pilot.yml workflow reads:
- GitHub secret WLS_RSI_API_KEY (provider key; never commit it);
- repository variable WLS_RSI_BASE_URL;
- repository variable WLS_RSI_MODEL_ID;
- optional repository variable WLS_RSI_ENDPOINT_PATH (defaults to /v1/chat/completions).

Examples:

**Gemini**
- WLS_RSI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
- WLS_RSI_ENDPOINT_PATH=/chat/completions
- WLS_RSI_MODEL_ID=<model ID shown in AI Studio>

**Groq**
- WLS_RSI_BASE_URL=https://api.groq.com/openai/v1
- WLS_RSI_ENDPOINT_PATH=/chat/completions
- WLS_RSI_MODEL_ID=<model ID shown in Groq console>

**OpenRouter**
- WLS_RSI_BASE_URL=https://openrouter.ai/api/v1
- WLS_RSI_ENDPOINT_PATH=/chat/completions
- WLS_RSI_MODEL_ID=<exact free model ID ending in :free>

The existing workflow still requires an explicit manual approve_model_usage input and caps the trial at two provider calls. A provider returning HTTP 429 or 5xx must fail closed; automatic failover is not enabled in this first integration because retrying across vendors can create unexpected disclosure and quota consumption.

## Data boundary

The RSI risk trial edits only agent/strategy.json candidate data and uses a frozen independent evaluator. It does not modify live WLS policy. Do not send owner_context, private memory exports, patient information, secrets, private holdouts, or personal files to a free-tier provider. The public repository's code and synthetic test cases are the only acceptable remote prompt material for this pilot.

## GPT-6 passive reviewer role

The current ChatGPT GPT-6 session is not a callable API endpoint, and this session does not expose a reusable ChatGPT account token or inference URL to GitHub Actions. WLS must not attempt browser-cookie extraction, account-session reuse, or undocumented endpoints.

GPT-6 can participate as a passive, out-of-band adversarial reviewer:
1. WLS stores the exact candidate artifact, parent digest, model ID, prompt digest, usage receipt, evaluator digest and independent score.
2. The candidate diff and sanitized evidence are exposed in a review packet or PR.
3. GPT-6 reviews the candidate against the frozen task objective, known failure modes and independent evaluator results.
4. Review output is stored as a separate reviewer opinion, never merged into the evaluator score and never treated as an authorization.
5. The deterministic evaluator and owner-controlled promotion gate remain authoritative.

This review path is human-mediated and on-demand, not a background model call or continuous GPT-6 integration. It provides an independent test channel without pretending the ChatGPT subscription is an API credit.

## Acceptance criteria for the next pilot

- [ ] A free provider key is supplied by the owner as WLS_RSI_API_KEY.
- [ ] The provider's current free quota and data-use terms are checked.
- [ ] The exact endpoint path passes adapter tests.
- [ ] A manual, two-call maximum pilot completes without billing.
- [ ] Model ID and token usage are recorded; unavailable usage fields remain UNKNOWN.
- [ ] Candidate artifacts remain data-only and are independently scored.
- [ ] No private owner context or private holdout is transmitted.
- [ ] GPT-6 review, if requested, is recorded separately from model score and owner approval.
## Core Planner endpoint configuration

The same provider-neutral endpoint routing is available to the ordinary WLS
Planner (not only the RSI pilot). The following settings are stored in the
runtime provider configuration:

- `type: openai_compatible`
- `base_url`: provider API base URL
- `endpoint_path`: validated absolute API path; defaults to
  `/chat/completions`
- `model`: exact provider model identifier
- `api_key_env`: environment variable name holding the key
- `privacy: external_allowed` and `max_cost_class: free` are required for a
  remote free-tier route; the default `local_only` policy correctly rejects
  remote inference.

Example provider block for a Gemini-compatible endpoint:

```json
{
  "type": "openai_compatible",
  "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
  "endpoint_path": "/chat/completions",
  "model": "MODEL_ID_FROM_AI_STUDIO",
  "api_key_env": "WLS_RSI_API_KEY",
  "privacy": "external_allowed",
  "max_cost_class": "free",
  "cost_class": "free",
  "paid": false,
  "fallback": "cognitive"
}
```

This enables the model to propose plans through the canonical Planner. It does
not make the provider the WLS authority. Remote planning can disclose the
serialized planning context. The outbound guard fails closed when owner-specific
fields are present, including workspace events, goals, memories, world facts,
skills, self-model, relationships, drives, affect, and local paths. The explicit
`allow_owner_context_remote: true` setting bypasses this guard and must only be
used after the Owner has reviewed the exact data disclosure. Never use a
free-tier provider for patient data, private Owner memory, credentials, private
holdouts, or personal files. The default remains local-only.



### Runtime-enforced limits and what they do not prove

The OpenAI-compatible planner now rejects remote inference unless the provider configuration explicitly declares all of:

- `privacy: external_allowed`
- `cost_class: free`
- `max_cost_class: free`
- `paid: false`

These are **configuration declarations**, not independent verification of a provider's billing terms, account quota, free-tier eligibility, or future pricing. WLS cannot guarantee zero spend from these fields. Confirm the provider console and billing controls before enabling the endpoint; if the free entitlement is uncertain, keep the remote provider disabled.

The runtime also requires a dedicated environment variable ending in `_API_KEY`, constrains `timeout_seconds` to 0.2–180, bounds `max_input_bytes` to 1 KiB–1 MiB, bounds `max_output_tokens` to 1–8192, and rejects responses larger than 4 MiB. The defaults are 65,536 input bytes and 1,024 output tokens.

Remote context egress is fail-closed for private or unclassified fields. `allow_owner_context_remote: true` is an explicit bypass, not a sanitizer or redaction mechanism; do not enable it for patient information, private memory, credentials, private files, or other sensitive data.


The RSI model-pilot path applies the same remote disclosure/free-only declaration. Remote runs require both `--confirm-model-usage` and `--confirm-free-external`; the latter is an owner declaration, not a billing API check. Local loopback endpoints do not require the remote declaration.
