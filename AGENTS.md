# Repository Agent Guide

These instructions apply repository-wide. A more specific `AGENTS.md` may refine them for its subtree.

## Find the relevant instructions

| Task | Guide and checks |
| --- | --- |
| API, analysis runs, or Agent runtime | [Durable analysis and run interfaces](docs/durable-analysis.md), [run verification](docs/durable-analysis.md#验证入口), [backend guide](backend/README.md) |
| UI, streaming, or report rendering | [Frontend guide and checks](frontend/README.md#验证命令), [run interfaces](frontend/README.md#依赖后端接口) |
| Sources, verdict evidence, or quotations | [Evidence flow and targeted checks](docs/evidence-context.md#从检索候选到报告引文), [execution safety](docs/execution-safety.md) |
| Shared fields or evaluation | [Public contracts](contracts/README.md), [dataset protocol and commands](docs/dataset-quality.md#命令) |

## Rules for changes

- Keep FastAPI endpoints in `backend/app/api/` transport-only. Prefer extending the current Agent runtime before introducing a framework. Record durable architecture decisions in [ADRs](docs/adr/README.md).
- Update JSON Schema, Pydantic models, and TypeScript interfaces together.
- Preserve evidence requirements when changing verdicts or evaluating replay scores.
- Keep offline tests deterministic and mark genuinely live tests with `@pytest.mark.slow`.
- Never commit API keys, internal gateway addresses, cookies, captured private pages, or raw user data. See the [sensitive-data policy](SECURITY.md#sensitive-data).

Run the smallest relevant checks first, then the [complete local gate](CONTRIBUTING.md#local-checks). Document any check that cannot run and why.
