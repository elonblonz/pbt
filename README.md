# pbt

Edit Power Query as **Spark SQL** (or read it as **PySpark**), and compile it back to **M** inside your PBIP/TMDL project.

```text
existing M in .tmdl ──pbt import──▶ queries/*.sql ──you edit──▶ pbt build ──▶ M back in .tmdl
                                         │
                                         └── steps pbt can't translate are flagged with a reason
                                             and kept as raw M, so nothing is lost
```

- **Every Power Query step becomes one CTE** named after the step, so the SQL reads like the Applied Steps pane, and step names survive the round trip.
- **Untranslatable steps are flagged with a reason**, for example *"Table.FillDown: fill down depends on row order; SQL needs an explicit ordering column"*. pbt converts everything up to that step and keeps the rest as raw M, attached after the SQL.
- **The generated M is a build output.** `pbt check` fails CI if someone hand-edits it in Desktop, or edits the SQL without rebuilding.

## Install

```bash
pip install git+https://github.com/elonblonz/pbt
```

Python 3.10+. Dependencies: `sqlglot` (SQL parsing) and `typer` (CLI). pbt only reads and writes files on your machine; nothing is sent anywhere.

## Quick start

```bash
# 1. Pull every query out of a PBIP semantic model
pbt import MyReport.SemanticModel            # -> queries/*.sql
pbt import MyReport.SemanticModel --lang pyspark --out pyspark/   # read-only PySpark view

# 2. Edit queries/Sales.sql, then compile back into the TMDL
pbt build MyReport.SemanticModel

# 3. In CI: fail if generated M is stale or was edited by hand
pbt check MyReport.SemanticModel

# One-off conversions
pbt convert query.m              # M   -> SQL (flags go to stderr)
pbt convert query.m --to pyspark # M   -> PySpark
pbt convert query.sql            # SQL -> M
```

Example `import` output:

```text
◐ Sales Targets  partial
    Filled Down: Table.FillDown: fill down depends on row order; SQL needs an explicit ordering column (...)
✔ Sales          full
✔ Customers      full
· ServerName     skipped
    parameter or empty expression
```

## What the SQL looks like

```sql
-- pbt: query 'Sales'. Each CTE is one Power Query step; `pbt build` compiles this back to M.
-- pbt:connection Sql.Database("srv", "db")
WITH `Filtered Rows` AS (
  SELECT * FROM dbo.Orders WHERE `Year` = 2026 AND NOT Region IS NULL
), `Grouped Rows` AS (
  SELECT Region, SUM(Sales) AS Sales, COUNT(*) AS Orders FROM `Filtered Rows` GROUP BY Region
)
SELECT * FROM `Grouped Rows`
```

Table names resolve like this:

| In SQL | Becomes in M |
|---|---|
| `dbo.Orders` | `Source{[Schema="dbo",Item="Orders"]}[Data]` on the `-- pbt:connection` |
| `Customers` (bare name) | a reference to the **Customers** query in the model |
| a name from a `/* pbt:source … */` block | the raw M source steps in that block (Excel, CSV, SharePoint, native queries…) |
| a CTE name | that step |

You can also write SQL from scratch: `SELECT … FROM … JOIN … WHERE … GROUP BY … HAVING … ORDER BY … LIMIT` compiles to the equivalent Power Query steps.

## What converts

| Power Query | SQL |
|---|---|
| Filter rows (`Table.SelectRows`) | `WHERE` |
| Add column, conditional column (`if … then … else`) | `expr AS col`, `CASE WHEN` |
| Choose / remove / rename columns | `SELECT a, b`, `* EXCEPT (…)`, `a AS b` |
| Change type | `CAST` |
| Transform column (Upper, Trim, …), Replace values | `* EXCEPT (c), f(c) AS c` |
| Group by: Sum, Average, Min, Max, Count rows, Count distinct | `GROUP BY` + aggregates |
| Merge queries + expand (inner, left, right, full, left anti) | `JOIN` |
| Sort, Keep top rows, Remove duplicates | `ORDER BY`, `LIMIT`, `DISTINCT` |
| Text, number and date functions; `??`; `List.Contains` | `UPPER`, `SUBSTRING`, `ROUND`/`BROUND`, `COALESCE`, `IN`, … |

Things pbt **flags** (with the reason) include fill down/up, index columns, pivot/unpivot, "All Rows" groupings, removing duplicates on selected columns, custom functions, parameters inside expressions, web/API calls and window functions.

### Semantics pbt handles for you

- **Nulls:** M's `[x] = null` becomes SQL `x IS NULL`, and SQL `x = NULL` (never true) is rejected with an explanation.
- **Rounding:** M's `Number.Round` rounds half to even, so it becomes `BROUND`. SQL `ROUND` becomes `Number.Round(…, RoundingMode.AwayFromZero)`.
- **Case-insensitive text matching** (`Comparer.OrdinalIgnoreCase`) becomes `LOWER()` on both sides.
- **`Text.Middle` is 0-based and `SUBSTRING` is 1-based;** pbt adjusts the index.

### Known differences

- In SQL, renamed or retyped columns move to the end of the column list. In M they stay in place. This doesn't affect the model.
- An `ORDER BY` in a CTE isn't guaranteed to carry through later CTEs in Spark. In M, sort order is preserved.
- pbt doesn't know your schemas yet, so `SELECT *` across a join, column reordering and unpivot-other-columns need explicit column lists.

## Azure DevOps

```yaml
- script: |
    pip install git+https://github.com/elonblonz/pbt
    pbt check MyReport.SemanticModel --queries queries
  displayName: Power Query is in sync with queries/
```

## Layout

```text
src/pbt/
  m/parser.py      hand-written M parser (keeps source text for every node)
  m/to_ir.py       M -> plan, with flags + raw-M tail
  sql/to_ir.py     Spark SQL -> plan (via sqlglot)
  ir.py            the shared plan: named steps, expressions, flags
  emit/sql.py      plan -> Spark SQL (one CTE per step)
  emit/m.py        plan -> M
  emit/pyspark.py  plan -> PySpark (output only for now)
  tmdl.py          find/replace M in TMDL partitions and expressions
  project.py       import / build / check
```

## Development

```bash
pip install -e ".[dev]"
pytest
```

The key test property: **M → SQL → M → SQL is a fixpoint**. Converting back and forth never drifts.

Use only synthetic examples in tests, fixtures and issues. Never commit real client queries, table names or data.

## Roadmap

- PySpark → M (read PySpark DataFrame chains back in)
- Databricks connector sources (`catalog.schema.table`), `UNION ALL` ⇄ `Table.Combine`
- Window functions ⇄ index columns / fill down, given an ordering column
- Schema awareness (from TMDL columns) to unlock `SELECT *` joins and unpivot
- Column-level lineage and a fold linter
- External Tools button for Power BI Desktop
