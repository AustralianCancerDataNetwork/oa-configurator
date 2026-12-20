# Config Reference

!!! note
    Configuration lives at `~/.config/omop/config.toml` by default. Override the path by setting
    `OA_CONFIG_PATH` to any `.toml` file (e.g. `OA_CONFIG_PATH=~/projects/omop.toml`).
    The path is resolved when `oa_configurator` is first imported, so set the variable before
    starting the process. Changing it within a running process does not change the resolved path.

---

## `[connections.<name>]`

One section per named physical connection: server address, credentials, target database. The name is referenced by databases (`[databases.*].connection`/`vocab_connection`).

| Field | Type | Required | Description |
|---|---|---|---|
| `dialect` | string | **yes** | SQLAlchemy dialect string, e.g. `postgresql+psycopg`, `sqlite` |
| `host` | string | for non-SQLite | Hostname or IP. Required for every dialect except SQLite, which connects to a local file and has no host to speak of. |
| `port` | int | no | Port number |
| `user` | string | no | Database username |
| `password` | string | no | Plaintext password *(see security note below)* |
| `database_name` | string | for SQLite | Database name on the server. Required for SQLite (no implicit default): an absolute path, or `:memory:` for an in-memory database. |
| `test_only` | bool | `false` | Marks this connection as intended for testing only. Excluded from production database prompts; used as a safety check to prevent accidental test operations on production data. |

!!! warning "Security note"
    Passwords are stored in plaintext in this file. Restrict permissions with `chmod 600 ~/.config/omop/config.toml`. Secret-management support (env-backed passwords, Vault, etc.) is planned for a future release.

### Supported Dialects { #supported-dialects }

As the project is built on [SQLAlchemy](https://www.sqlalchemy.org/), support is inherently
limited to dialects [SQLAlchemy itself supports](https://docs.sqlalchemy.org/en/20/dialects/).
Three are implemented today:

| SQLAlchemy Dialect | Supported |
| :----------------- | :-------: |
| PostgreSQL (9.6+) | :white_check_mark: |
| SQLite (3.12+) | :white_check_mark: |
| DuckDB (1.0+) | :white_check_mark: |
| Microsoft SQL Server (2012+) | :x: |
| MySQL / MariaDB (5.6+ / 10+) | :x: |
| Oracle Database (11+) | :x: |

If your dialect isn't supported, lodge a feature request [in the GitHub repo](https://github.com/AustralianCancerDataNetwork/oa-configurator/issues).

### Example: PostgreSQL

```toml
[connections.cdm]
dialect       = "postgresql+psycopg"
host          = "localhost"
port          = 5432
user          = "omop"
password      = "changeme"
database_name = "omop_cdm"
```

### Example: SQLite in-memory (for tests)

```toml
[connections.test_db]
dialect       = "sqlite"
database_name = ":memory:"
```

---

## `[databases.<name>]`

Every entry declares an explicit `kind`, discriminating which of the fields below apply. See [DatabaseKind](api/resources.md#databasekind) for the current members; there is no default and no inference from other fields.

| Field | Type | Required | Applies to | Description |
|---|---|---|---|---|
| `kind` | string | **yes** | both | Discriminator. See [DatabaseKind](api/resources.md#databasekind). |
| `connection` | string | **yes** | both | Connection name (from `[connections.*]`) used as the primary server |
| `schema_name` | string | no | Generic only | Schema this database's tables live in. No default (unset means "use the connection's own default", e.g. Postgres's own `search_path`). Rejected at construction time if set against a connection whose dialect has no real schema concept (e.g. SQLite). |
| `cdm_schema` | string | no | CDM only | Primary/CDM schema this database's clinical tables live in, matching OHDSI's own CDM/VOCAB/RESULTS naming. No default (unset means "use the connection's own default", e.g. Postgres's own `search_path`). Rejected at construction time if set against a connection whose dialect has no real schema concept (e.g. SQLite). |
| `vocab_connection` | string | no | CDM only | Separate connection if vocabulary lives on a different server. Falls back to `connection`. |
| `vocab_schema` | string | no | CDM only | Vocabulary schema. Falls back to `cdm_schema` when not set. |
| `results_schema` | string | no | CDM only | Achilles / Atlas results schema |

No two `[databases.*]` entries may use the same schema on one physical database. See [Config-time validation](architecture.md#entry-exclusivity) for what is allowed.

A `RefTo` naming one kind rejects an entry of the other, at construction time, with a "wrong kind" error distinct from "doesn't exist" (`mismatched_kind_refs`).

`omop-config databases add` is a group with one subcommand per kind. Each subcommand only declares the fields that kind actually has. Every example below pairs the resulting TOML with the CLI command that produces it.

### Example: a generic database (e.g. a vector store's own tables)

```bash
omop-config databases add generic emb_db --connection emb
```

```toml
[databases.emb_db]
kind       = "generic"
connection = "emb"
```

### Example: CDM, all in one schema

```bash
omop-config databases add cdm cdm_db --connection cdm --cdm-schema omop
```

```toml
[databases.cdm_db]
kind       = "cdm"
connection = "cdm"
cdm_schema = "omop"
```

### Example: CDM, separate vocab and results schemas

```bash
omop-config databases add cdm cdm_db --connection cdm \
  --cdm-schema omop --vocab-schema omop_vocab --results-schema results
```

```toml
[databases.cdm_db]
kind           = "cdm"
connection     = "cdm"
cdm_schema     = "omop"
vocab_schema   = "omop_vocab"
results_schema = "results"
```

### Example: CDM, vocabulary on a separate server

```bash
omop-config databases add cdm cdm_db --connection cdm \
  --vocab-connection central_vocab --cdm-schema omop
```

```toml
[databases.cdm_db]
kind              = "cdm"
connection        = "cdm"
vocab_connection  = "central_vocab"
cdm_schema        = "omop"
```

---

## `[vector_stores.<name>]`

Which storage backend an embedding-capable package should use. Referenced by a consuming package's own field (e.g. `vector_store_name`), the same way `[databases.*]`/`[models.*]` are.

| Field | Type | Required | Description |
|---|---|---|---|
| `backend_type` | string | **yes** | Storage backend key, e.g. `sqlitevec`, `pgvector`. A plain string validated by the owning package, not by `oa-configurator` itself. |
| `database` | string | **yes** | Name of a `[databases.*]` entry (from `[databases.*]`), which must have `kind = "generic"` |
| `faiss_cache_dir` | string | no | Directory to cache FAISS index files, if the consuming package uses one |
| `configuration` | table | `{}` | Free-form per-store knobs with no dedicated field, passed through verbatim |

```toml
[vector_stores.vector_store]
backend_type = "pgvector"
database     = "emb_db"
```

A sqlite-backed store is expressed the same way as pgvector: `database` points at a `[databases.*]` entry whose own `[connections.*]` entry has `dialect = "sqlite"`. There is no separate `sqlite_path` field.

---

## `[providers.<name>]`

A concrete LLM/embedding provider connection. Referenced by `[models.*].provider`. Managed via `omop-config providers add <name>` / `omop-config providers list`, or hand-edited.

| Field | Type | Required | Description |
|---|---|---|---|
| `provider` | string | **yes** | Provider key, e.g. `ollama`, `llamacpp`, `vllm`, `openai`, `anthropic`, `gemini` |
| `base_url` | string | no | Base URL for this deployment (a local server, a cloud vendor endpoint, and so on). Must not contain userinfo, see below |
| `api_key` | string | no | Plaintext API key *(see security note above)* |

!!! warning "No credentials in `base_url`"

    A `base_url` carrying userinfo (`https://user:password@host/v1`) is rejected. Put the credential in `api_key`, which is declared secret and is masked wherever the stack renders configuration. See [Secrets](secrets.md).

```toml
[providers.local-ollama]
provider = "ollama"
base_url = "http://localhost:11434"
```

---

## `[models.<name>]`

A named, reusable, concretely-configured model, served through a `[providers.*]` entry. Consuming packages reference it by name (e.g. an `embedding_model_name` field on their own `[tools.*]` extra just names an entry here). Managed via `omop-config models add <name>` / `omop-config models list`, or hand-edited.

| Field | Type | Required | Description |
|---|---|---|---|
| `provider` | string | **yes** | Name of the provider entry (from `[providers.*]`) this model is served through |
| `model` | string | **yes** | Model name or identifier passed to the provider |
| `embedding_dim` | int | no | Embedding dimension override. Unset lets the provider's own discovery determine it. |
| `document_prefix` | string | no | Prefix prepended to document/passage text before embedding, for asymmetric embedding models (e.g. nomic-embed-text, E5, BGE) |
| `query_prefix` | string | no | Prefix prepended to query text before embedding, for asymmetric embedding models |
| `configuration` | table | `{}` | Free-form per-model knobs (`max_tokens`, `temperature`, and so on) with no dedicated field, passed through verbatim |
| `embeddings` | bool | false | Whether this specific model supports the embeddings endpoint. Required for any model used for embedding. |
| `tool_use` | bool | false | Whether this specific model supports tool/function calling |
| `structured_output` | bool | false | Whether this specific model supports structured (schema-constrained) output |
| `extended_thinking` | bool | false | Whether this specific model supports reasoning/extended-thinking output |

```toml
[models.nomic-embed]
provider        = "local-ollama"
model           = "nomic-embed-text:v1.5"
embedding_dim   = 768
document_prefix = "search_document: "
query_prefix    = "search_query: "
embeddings      = true

[models.nomic-embed.configuration]
temperature = 0.0
```

---

## `[tools.<name>]`

Per-package configuration. The `name` must match the package's `tool_name` class variable on its `PackageConfigBase` subclass. Fields are package-specific; each package defines its own typed schema, validated lazily against its `PackageConfigBase` subclass, not against a fixed set of fields oa-configurator itself knows about.

### Example: omop_emb

```toml
[tools.omop_emb]
cdm_db               = "cdm_db"
embedding_model_name = "embedding-model"
vector_store_name    = "vector_store"
```

### What is stored

A section holds every value of the package, defaults included. `omop-config configure` writes each field that is not `None` under its own name, so the installation keeps the values it was configured with when a package upgrade changes a default. A field set to `None` has no key and is listed under `_unset` instead, so a later save does not fill in its default again. A package reads only what is stored: a field under `_unset` is `None`, and a field that is neither stored nor listed is an error naming the field and asking you to run `omop-config configure <tool>`, or `--defaults` to keep the stored values and take the defaults for the rest. A package release that adds a field therefore needs a reconfigure.

At a prompt, connection, database, model and package fields behave the same:

- Enter keeps the stored value, keeps `None` for a field under `_unset`, or takes the default when nothing is stored.
- Typing a value stores it.
- Typing `None` unsets a field that accepts `None`: its key is removed and the field is listed under `_unset`. A sensitive field hides what is typed.

`omop-config configure <tool> --defaults` does the same without prompting, which suits CI and container builds. A package field cannot declare an `alias` or `validation_alias`. A renamed field is a breaking change that needs a reconfigure.

Keys that are not fields of the installed package are kept, because another environment or a newer package version may use them. `omop-config configure` names them after saving. `omop-config prune` lists them for every installed package, and `omop-config prune --apply` removes them. Pruning with an older package version removes keys that a newer version uses, so check the list first.

---

## `[logging]`

Controls log output for `oa_configurator` and any consuming packages. Defaults to WARNING with no handler until `configure_logging()` is called.

| Field | Type | Default | Description |
|---|---|---|---|
| `level` | string | `null` | Override the verbosity-derived level for all OMOP loggers: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `loggers` | table | `{}` | Fine-grained level overrides for specific loggers, e.g. `{"sqlalchemy.engine": "INFO"}` |

See [Logging](logging.md) for full details.
