import re
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ritesmith.schemas.artifact import RiskLevel


class CASPProviderConfig(BaseModel):
    url: str
    resource_types: list[str] = []  # empty = handles all types
    weight: int = 100
    priority: int = 0  # lower = tried first


class ExternalMCPToolPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    alias: str
    effect: Literal["read", "write", "destructive"]
    profile: Literal[
        "readonly_network", "sensitive_personal", "notification", "side_effects", "trusted_internal"
    ]
    risk_level: Literal["low", "medium", "high", "critical"] | None = None
    # Explicit, separate permission for the authenticated direct MCP surface.
    direct: bool = False

    @model_validator(mode="after")
    def check_policy(self):
        if self.effect != "read" and self.profile not in (
            "notification",
            "side_effects",
            "trusted_internal",
        ):
            raise ValueError("MCP writes require an effectful runtime profile")
        return self

    @property
    def risk(self) -> str:
        order = tuple(RiskLevel)
        floor = (
            "high"
            if self.effect == "destructive" or self.profile in ("side_effects", "trusted_internal")
            else "medium"
            if self.effect == "write" or self.profile != "readonly_network"
            else "low"
        )
        return max(floor, self.risk_level or "low", key=order.index)

    @property
    def privileged(self) -> bool:
        return self.effect != "read" or self.risk != "low"


class ExternalMCPConfig(BaseModel):
    # A server name is separate from its remote tool names; use stable aliases.
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    url: str = Field(pattern=r"^https?://")
    transport: Literal["sse", "streamable_http"] = "sse"
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    # remote tool name -> Luau-safe local alias. Explicit opt-in; no wildcard.
    read_only_tools: dict[str, str] = Field(default_factory=dict)
    tools: dict[str, ExternalMCPToolPolicy] = Field(default_factory=dict)

    @property
    def policies(self) -> dict[str, ExternalMCPToolPolicy]:
        return {
            **{
                remote: ExternalMCPToolPolicy(
                    alias=alias, effect="read", profile="readonly_network", direct=True
                )
                for remote, alias in self.read_only_tools.items()
            },
            **self.tools,
        }

    @model_validator(mode="after")
    def validate_aliases(self):
        if set(self.read_only_tools) & set(self.tools):
            raise ValueError("MCP tools cannot be configured in both maps")
        aliases = [policy.alias for policy in self.policies.values()]
        if len(set(aliases)) != len(aliases):
            raise ValueError("MCP aliases must be unique")
        for alias in aliases:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
                raise ValueError("MCP alias must be a Luau identifier")
            if alias in {
                "and",
                "break",
                "continue",
                "do",
                "else",
                "elseif",
                "end",
                "false",
                "for",
                "function",
                "if",
                "in",
                "local",
                "nil",
                "not",
                "or",
                "repeat",
                "return",
                "then",
                "true",
                "until",
                "while",
            }:
                raise ValueError("MCP alias cannot be a Luau keyword")
            if len(f"mcp_{self.name}__{alias}") > 64:
                raise ValueError("MCP exported tool name exceeds 64 characters")
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RITESMITH_", env_file=".env", extra="ignore", env_parse_none_str="null"
    )

    # HTTP
    http_host: str = "0.0.0.0"
    http_port: int = 8081

    # Database
    database_url: str = "postgresql+asyncpg://ritesmith:ritesmith@localhost:5432/ritesmith"

    # LLM
    # Two tiers: llm_model does the hard generation (workflow/lua, repairs);
    # llm_model_fast does classification and short reviews (analyze_intent,
    # llm.evaluate). Keep llm_model_fast non-reasoning — reasoning models spend
    # their whole token budget before emitting the JSON these call sites parse.
    llm_provider: str = "openai"
    llm_model: str = "gpt-5-mini"
    llm_model_fast: str = "gpt-4.1-mini"
    llm_script_model: str | None = None
    llm_workflow_model: str | None = None
    llm_reasoning_effort: Literal["minimal", "none", "low", "medium", "high"] | None = "low"
    llm_script_effort: Literal["minimal", "none", "low", "medium", "high"] | None = None
    llm_workflow_effort: Literal["minimal", "none", "low", "medium", "high"] | None = None
    llm_fallback_enabled: bool = True
    generation_specialized_prompts: bool = True
    generation_compact_workflows: bool = True
    generation_unified_proposal: bool = True
    generation_parallel_tests: bool = True
    generation_avoid_speculative_workflow_tests: bool = True
    generation_latency_target_seconds: float = Field(default=10, gt=0)
    generation_typed_prompts: bool = True
    generation_luau_assembly: bool = False
    # Semantic plans compiled to native Trama; disable to fall back to compact graphs.
    generation_semantic_workflows: bool = True
    # Deprecated compatibility setting; it no longer selects JSON rendering behavior.
    generation_workflow_typed_json: bool = False
    generation_bounded_recovery: bool = True
    generation_deadline_seconds: float = Field(default=60, gt=0)
    generation_recovery_min_seconds: float = Field(default=3, ge=0)
    generation_recovery_attempts: int = Field(default=1, ge=0, le=4)
    # "proposal": one JSON answer validated afterwards (default). "agent": the model uses
    # validation/simulation/lookup tools and submits only what passes (llm/agent_loop.py).
    generation_mode: Literal["proposal", "agent"] = "proposal"
    # IANA zone the agent uses to read "tonight", "at 9am", "today" in requests.
    local_timezone: str = "UTC"
    generation_agent_max_turns: int = Field(default=12, ge=2, le=30)
    generation_agent_turn_tokens: int = Field(default=8000, ge=1000, le=32000)
    # Compile/validate/simulate/Luau tools run in a child process with these limits.
    generation_agent_isolate_tools: bool = True
    generation_agent_tool_timeout_seconds: float = Field(default=30, gt=0, le=300)
    generation_agent_tool_memory_mb: int = Field(default=512, ge=128, le=4096)
    llm_timeout_seconds: int = 180  # gpt-5* reasoning + workflow JSON regularly exceeds 60s
    # Compare each plan's readback with the user's own words (core/intent_verification.py).
    # shadow records the verdict only; enforce blocks a mismatch.
    intent_verification: Literal["off", "shadow", "enforce"] = "off"
    intent_verification_model: str | None = None  # default: llm_workflow_model, else llm_model
    intent_verification_effort: Literal["minimal", "none", "low", "medium", "high"] | None = "low"
    intent_verification_timeout_seconds: float = Field(default=30, gt=0, le=120)

    # Embeddings (deferred to V1)
    embeddings_enabled: bool = False

    # Script language for newly generated scripts: "luau" (LunarDyson) or "lua" (lupa).
    # Existing artifacts always run on the runtime of their own artifact_type. "luau"
    # falls back to "lua" when the lunardyson package is not installed.
    script_language: Literal["lua", "luau"] = "luau"
    # When true, a program that only fails the strict Luau type check after the repair
    # budget is a generation FAILURE. When false (default), it is persisted as
    # certification="nonstrict" and the PolicyEngine requires approval to run it.
    require_strict_typecheck: bool = False
    # When true, a requested script_language="luau" with the lunardyson package
    # missing is a hard startup failure instead of a silent fallback to "lua" —
    # set this in production so the isolation guarantee never changes unnoticed.
    require_luau: bool = False

    # Lua runtime (lua_timeout_ms / lua_memory_limit_mb also bound Luau executions)
    lua_enabled: bool = True
    lua_timeout_ms: int = 1000
    lua_memory_limit_mb: int = 32
    # Threads that run Luau VM steps (CPU). With the async step driver they are held only
    # while the VM computes, not while a script waits for tools.
    lua_sandbox_workers: int = 8
    # In-flight Luau executions; also the size of the I/O pool that runs their (blocking)
    # provider calls. This, not lua_sandbox_workers, bounds script throughput.
    luau_max_concurrency: int = Field(default=128, ge=1, le=1024)

    # Luau budgets beyond the VM CPU deadline (lua_timeout_ms). The VM deadline does
    # not interrupt a blocked Python tool call (the VM is not running during it), so:
    #   - luau_tool_timeout_ms caps each individual host-tool call (0 disables);
    #   - luau_wall_clock_ms is a whole-execution wall-clock backstop that abandons
    #     the run if exceeded (0 disables). Set it above VM + summed tool timeouts.
    luau_tool_timeout_ms: int = 5000
    luau_wall_clock_ms: int = 0

    # Generation
    generation_max_attempts: int = 2

    # Test gate: artifacts at/above this risk level must pass executed test cases
    # (caller-supplied, else LLM-generated as a sanity gate). "" / "off" disables.
    require_tests_min_risk: str = "medium"

    # Reuse (three-stage: FTS recall → deterministic contract compat → LLM judge)
    reuse_recall_limit: int = 10
    # When true (default), an LLM makes the final relevance call among compatible
    # candidates. When false, reuse runs deterministic-only (best compatible FTS hit).
    reuse_llm_judge: bool = True

    # Policy
    policy_default: str = "deny"
    allow_unapproved_low_risk: bool = True
    shell_generation_enabled: bool = False

    # Workflow delegation
    workflow_delegation_enabled: bool = False
    workflow_engine_url: str | None = None
    # Development only: accept workflows without Trama, with a synthetic trama_* id.
    workflow_stub: bool = False  # RITESMITH_WORKFLOW_STUB
    # false = workflows using privileged external MCP tools run without human approval.
    external_mcp_writes_require_approval: bool = True
    # Delegations whose acceptance Trama never confirmed are closed after this window;
    # their execution grants stop working from then on.
    submission_unknown_ttl_seconds: int = 900  # RITESMITH_SUBMISSION_UNKNOWN_TTL_SECONDS

    # Observability
    otel_enabled: bool = False

    # Web search
    web_search_api_key: str | None = None  # RITESMITH_WEB_SEARCH_API_KEY (Brave)
    exa_api_key: str | None = None  # RITESMITH_EXA_API_KEY

    # Telegram
    telegram_bot_token: str | None = None  # RITESMITH_TELEGRAM_BOT_TOKEN
    telegram_chat_id: str | None = None  # RITESMITH_TELEGRAM_CHAT_ID

    # Google (OAuth2 — one token.json covers both Calendar and Gmail)
    google_token_json: str | None = None  # RITESMITH_GOOGLE_TOKEN_JSON (path)
    google_client_secrets_json: str | None = None  # RITESMITH_GOOGLE_CLIENT_SECRETS_JSON
    google_calendar_ids: str | None = (
        None  # RITESMITH_GOOGLE_CALENDAR_IDS e.g. "personal:primary,family:id@..."
    )

    # DuckDB
    duckdb_path: str | None = None  # RITESMITH_DUCKDB_PATH
    duckdb_allowed_paths: str = ""  # RITESMITH_DUCKDB_ALLOWED_PATHS (comma-separated)

    # Obsidian vault
    obsidian_vault_path: str | None = None  # RITESMITH_OBSIDIAN_VAULT_PATH

    # Artifact lifecycle
    artifact_ttl_days: int = 30  # RITESMITH_ARTIFACT_TTL_DAYS (0 = no TTL)

    # Reports
    reports_path: str | None = None  # RITESMITH_REPORTS_PATH (e.g. /path/to/reports)

    # Trama integration
    public_url: str | None = None  # RITESMITH_PUBLIC_URL (e.g. http://ritesmith:8081)
    trama_token: str | None = None  # RITESMITH_TRAMA_TOKEN (shared secret for /trama/execute)
    # Comma-separated hosts a plan callback_url may target even though they are
    # private (e.g. the LAN address of the agent that created the plan).
    callback_allowed_hosts: str = ""  # RITESMITH_CALLBACK_ALLOWED_HOSTS
    # Bearer token for every REST route except /health, /metrics, /trama and /mcp.
    # Unset = REST API open (development only; a warning is logged at startup).
    api_token: str | None = Field(default=None, repr=False)  # RITESMITH_API_TOKEN
    # Secret for server-issued approval tokens (falls back to api_token, then trama_token).
    approval_secret: str | None = None  # RITESMITH_APPROVAL_SECRET

    # CASP providers — JSON array of CASPProviderConfig objects
    # e.g. RITESMITH_CASP_PROVIDERS='[{"url":"http://home-api:8000"}]'
    casp_providers: list[CASPProviderConfig] = []

    # CASP re-planning
    casp_max_replan_attempts: int = 2

    # External MCP servers; only explicitly classified tools are bridged.
    mcp_servers: list[ExternalMCPConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_mcp_names(self):
        names = set()
        for server in self.mcp_servers:
            for policy in server.policies.values():
                name = f"mcp_{server.name}__{policy.alias}"
                if name in names:
                    raise ValueError(f"Duplicate MCP tool name: {name}")
                names.add(name)
        return self

    # HTTP MCP fails closed without a service credential. Required on BOTH SSE endpoints.
    mcp_access_token: str | None = Field(default=None, repr=False)

    # Grafana + Prometheus
    grafana_url: str = "http://localhost:3000"  # RITESMITH_GRAFANA_URL
    grafana_token: str | None = None  # RITESMITH_GRAFANA_TOKEN (service account token)
    prometheus_url: str = "http://localhost:9090"  # RITESMITH_PROMETHEUS_URL


@lru_cache
def get_settings() -> Settings:
    return Settings()
