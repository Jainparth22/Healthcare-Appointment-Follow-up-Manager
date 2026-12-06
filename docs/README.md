# Documentation

Start with the row that matches what you are trying to do.

| I want to… | Read |
|---|---|
| **Understand what the app does and why**, in plain language | [how-it-works.md](how-it-works.md) |
| **Use it** as a patient, doctor, front-desk member or admin | [user-guide.md](user-guide.md) |
| **Judge how safe it is**: AI controls, prescribing checks, vitals, privacy, and the honest limits | [clinical-safety.md](clinical-safety.md) |
| **Run, deploy, upgrade or troubleshoot it** | [operations.md](operations.md) |
| **Look up a setting** (default, editable in the UI or not) | [configuration.md](configuration.md) *(generated)* |
| **Call the API** (every endpoint, and which roles can call it) | [api-reference.md](api-reference.md) *(generated)* |
| **See the database**: tables, constraints, lifecycle, migrations | [data-model.md](data-model.md) |
| **Verify it**: what is tested, how, and what is not | [testing.md](testing.md) |
| **Understand the engineering**: concurrency proof, failure modes, scaling, trade-offs | [../ARCHITECTURE.md](../ARCHITECTURE.md) |
| **Read the short design summary** of the four graded problems (≤ 800 words) | [../DESIGN.md](../DESIGN.md) |
| **Get running in two minutes** | [../README.md](../README.md#quickstart--zero-external-infrastructure) |

## Suggested reading orders

- **New to the project (20 min):** README → how-it-works → user-guide (your role) → clinical-safety §1 and §7.
- **Reviewing it as an engineer:** how-it-works §4–7 → ARCHITECTURE §4–6 → data-model §3 → testing.
- **Deploying it:** operations §1–3 → configuration → operations §7–8.
- **Assessing clinical risk or compliance:** clinical-safety (all) → data-model §5 → operations §3.

## Generated documents

`api-reference.md` and `configuration.md` are produced from the running code so they cannot drift:

```bash
cd backend
PYTHONPATH=. python -m tools.gen_api_docs
PYTHONPATH=. python -m tools.gen_config_docs
```

The test-suite fails if either file is stale, if a setting has no description, or if a link in any document is broken ([testing §4](testing.md#4-docs-are-tested-too)).
