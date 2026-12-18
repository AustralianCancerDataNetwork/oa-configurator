# PackageConfigBase API

Use these APIs when your application collects package settings itself instead of sending the user through `omop-config configure`.

## Validate a complete candidate

`StackConfig.tools` holds plain dictionaries because oa-configurator cannot know the schemas of packages that are discovered later at runtime. Before accepting a proposed stack, call `PackageConfigBase.validate_candidate()` on the package class. It applies that package's field and model validators and checks every `RefTo` against the same proposed stack, without loading or saving a file.

A schema problem raises `PackageConfigInvalidError`. Use `tool_name` to identify the affected `[tools.<name>]` section and `errors()` to attach messages to form fields, including nested fields and model-level errors. These details deliberately omit rejected values and validator context, and the exception does not retain the original pydantic error, so displaying or logging the exception cannot echo a submitted secret. A missing or wrong-kind reference raises `ConfigurationError` with the package field path.

## Plan a change for review

Use `plan_configure()` when your application needs to preview a change before the user approves it. Pass the current stack and the proposed package values; the function returns a new, fully validated `StackConfig` and leaves the current object unchanged, even when planning fails. Nested dictionaries can create or update entries reached through `RefTo` fields, which lets a UI submit one complete proposal instead of reproducing oa-configurator's schema traversal.

Planning never reads or writes the active configuration file. The returned candidate keeps `loaded_path` as provenance, but your application still decides whether and when to call `save_stack_config()`. Failures are ordinary `ConfigurationError` or `PackageConfigInvalidError` exceptions: this API does not print CLI guidance or raise `typer.Exit`.

## Defaults and unknown keys

A planned section holds every field that is not `None`: the proposed values, the stored ones, and the class default for any other field that was not set to `None` before. Fields set to `None` are listed under `_unset`. Stored keys that are not fields are left as they are.

`PackageConfigBase.unknown_keys()` names those keys, with a dotted path for a key inside the table of a nested model field (e.g. `llm.old_key`). Only names are reported, never values.

## Remove unknown keys

`prune_unknown_keys()` takes a stack and the installed package classes and returns a `PruneReport` with a validated copy of the stack without the keys that are not fields of those classes, and the removed names per tool. It does not alter the input and writes nothing. Sections without a class in the list are left alone. The CLI equivalent is `omop-config prune`, which only lists until `--apply` is passed.

::: oa_configurator.package_base.PackageConfigBase

::: oa_configurator.package_base.PackageConfigInvalidError

## Errors from the stack file itself

`StackConfigInvalidError` is the whole-file sibling of the above, raised by [`load_stack_config()`](loader.md) when a file parses as TOML but does not validate as a `StackConfig`. It sanitizes identically by providing field paths and reasons, never the rejected value, because a stack file holds every password and API key in the deployment.

::: oa_configurator.package_base.StackConfigInvalidError

::: oa_configurator.package_base.plan_configure

::: oa_configurator.package_base.prune_unknown_keys

::: oa_configurator.package_base.PruneReport
