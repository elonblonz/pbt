# pbt

Edit Power Query as **Spark SQL** or **PySpark**, and compile it back to **M** inside your PBIP/TMDL project. (PySpark reads back filters, column selection, added, changed, renamed and removed columns, grouping, joins, sorts, `limit`, `distinct`, appends, index columns, fill down/up and keep-the-first-row-per-group.)

```text
existing M in .tmdl ──pbt import──▶ queries/*.sql ──you edit──▶ pbt build ──▶ M back in .tmdl
                                         │
                                         └── steps pbt can't translate are flagged with a reason
                                             and kept as raw M, so nothing is lost
```

- **Every Power Query step becomes one CTE** named after the step, so the SQL reads like the Applied Steps pane, and step names survive the round trip.
- **Untranslatable steps are flagged with a reason**, for example *"Table.Pivot: pivoting depends on the values in the data; not supported yet"*. pbt converts everything up to that step and keeps the rest as raw M, attached after the SQL.
- **The generated M is a build output.** `pbt check` fails CI if someone hand-edits it in Desktop, edits the SQL without rebuilding, or changes the columns of a query that a `SELECT *` join uses.

## Install

```bash
pip install git+https://github.com/elonblonz/pbt
```

Python 3.10+. Dependencies: `sqlglot` (SQL parsing) and `typer` (CLI). pbt only reads and writes files on your machine; nothing is sent anywhere.

## Quick start

```bash
# 1. Pull every query out of a PBIP semantic model
pbt import MyReport.SemanticModel            # -> queries/*.sql
pbt import MyReport.SemanticModel --lang pyspark --out pyspark/   # PySpark view (see below)

# 2. Edit queries/Sales.sql, then compile back into the TMDL
pbt build MyReport.SemanticModel
pbt build MyReport.SemanticModel --queries pyspark/   # ...or from PySpark files

# 3. In CI: fail if generated M is stale or was edited by hand
pbt check MyReport.SemanticModel

# After changing queries in Desktop: refresh the files that can't hold unbuilt edits
pbt import MyReport.SemanticModel --update

# Find the steps that stop query folding
pbt lint MyReport.SemanticModel

# Where each column comes from
pbt lineage MyReport.SemanticModel

# One-off conversions
pbt convert query.m              # M   -> SQL (flags go to stderr)
pbt convert query.m --to pyspark # M   -> PySpark
pbt convert query.sql            # SQL -> M
pbt convert query.py             # PySpark -> M
pbt convert query.sql --model MyReport.SemanticModel   # look up other queries' columns, for joins
pbt convert query.m --model MyReport.SemanticModel     # ...and for unpivoting the other columns of a query
```

Example `import` output:

```text
◐ Sales Targets  partial
    Filled Down: Table.FillDown: fill down depends on row order; pbt converts it straight after a Sort step (...)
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
| `main.sales.orders` (Databricks connection) | Unity Catalog navigation: `main_Database` → `sales_Schema` → `orders_Table` |
| `gold.orders` (Fabric Lakehouse or Warehouse connection) | workspace → lakehouse or warehouse → `orders` |
| `Customers` (bare name) | a reference to the **Customers** query in the model |
| a name from a `/* pbt:source … */` block | the raw M source steps in that block (Excel, CSV, SharePoint, native queries…) |
| a CTE name | that step |

In partly converted queries you may see lines like `-- pbt:step Orders = table dbo.Orders`. They record names that the raw M after the SQL still uses, so `pbt build` can define them again. Keep them while that raw M is there.

You can also write SQL from scratch: `SELECT … FROM … JOIN … WHERE … GROUP BY … HAVING … ORDER BY … LIMIT` compiles to the equivalent Power Query steps.

### `SELECT *` across joins

Power Query has to name every column it expands from a merge, so pbt looks up the right-hand table's columns and lists them for you:

```sql
-- pbt:connection Sql.Database("srv", "db")
SELECT *
FROM dbo.Orders o
LEFT JOIN Customers c ON o.CustomerID = c.CustomerID
```

```text
#"Expanded Customers" = Table.ExpandTableColumn(#"Merged Queries", "Customers", {"Name", "Tier"}, {"Name", "Tier"})
```

- **Where the columns come from:** the steps of the joined query or CTE if they list them, otherwise the `column` definitions Power BI keeps in the TMDL file (as of the last refresh). pbt can't see the columns of a database table you join directly, such as `dbo.Customers`: list those, or join to a query that's in the model.
- **Join keys:** with `ON o.CustomerID = c.CustomerID`, an inner or left join returns one `CustomerID`, the left one. Right and full joins need `COALESCE` written out, and pbt shows you how.
- **Other columns with the same name** on both sides are refused, because Power Query can't hold two. Use `* EXCEPT (c.Name)`, or `* EXCEPT (c.Name), c.Name AS CustomerName`.
- If pbt can't see the left table's columns (here `dbo.Orders`), `pbt build` prints a warning listing the names to check.
- `o.*`, `c.*` and `c.* EXCEPT (…)` work too. When the joined query's columns change, `pbt check` reports the query as stale until you run `pbt build` again.

### Columns without a table alias

In a query with joins you can leave the alias off. pbt finds the table each column belongs to, using the same column lists as `SELECT *`:

```sql
SELECT Region, Tier          -- Tier is expanded from Customers
FROM Orders o
JOIN Customers c ON o.CustomerID = c.CustomerID
```

- A column that's in two of the tables is refused, as in SQL: write `c.Name` or `p.Name`. The exception is the key of an inner or left join, where pbt takes the left one.
- A name that's in none of them is refused too, so a typo shows up in `pbt build` rather than at the next refresh. If the column is new and the model hasn't been refreshed since, write the alias (`o.NewColumn`) and pbt takes your word for it.
- When pbt can't see the columns of two or more of the tables (`dbo.Orders` joined to `dbo.Customers`), it reads the column from the `FROM` table and `pbt build` prints a warning. Write the alias to be sure.
- A name from the `SELECT` list can be used again further along it, and in `GROUP BY`, `HAVING` and `ORDER BY`: `SELECT c.Tier AS T, UPPER(T) AS Caps`.

### Joining onto a database table

`SELECT o.Region, c.Name FROM dbo.Orders o JOIN Customers c …` is fine in SQL even if `dbo.Orders` has a `Name` of its own. Power Query can't expand a second `Name` next to it, and pbt can't see `dbo.Orders`'s columns to check. So it expands the joined column under a temporary name and renames it once the other columns are gone:

```text
#"Expanded Customers" = Table.ExpandTableColumn(#"Merged Queries", "Customers", {"Name"}, {"c.Name"}),
#"Selected Columns"   = Table.SelectColumns(#"Expanded Customers", {"Region", "c.Name"}),
#"Renamed Columns"    = Table.RenameColumns(#"Selected Columns", {{"c.Name", "Name"}})
```

- This only happens when pbt can't see every column to the left of the join. Joining onto a query in the model, or a CTE that lists its columns, expands under the final name directly.
- Next to `o.*`, the column keeps its name: `SELECT o.*, c.Tier` returns `dbo.Orders`'s own `Tier` too, in SQL as in M.
- An aggregate without `AS` is named after the column as written: `SUM(c.Amount)` is `sum_Amount`. Two aggregates that end up with the same name are refused.

### Computed columns on a database table

The same goes for a computed column, with or without a join. `SELECT OrderID, UPPER(City) AS Region FROM dbo.Orders` fails to refresh if `dbo.Orders` already has a `Region`, because Power Query can't add a second one. So pbt adds it under a temporary name and renames it after the `SELECT` list:

```text
#"Added Region"          = Table.AddColumn(dbo_Orders, "__pbt_Region", each Text.Upper([City])),
#"Removed Other Columns" = Table.SelectColumns(#"Added Region", {"OrderID", "__pbt_Region"}),
#"Renamed Columns"       = Table.RenameColumns(#"Removed Other Columns", {{"__pbt_Region", "Region"}})
```

- Only when pbt can't show the table lacks that name: a query in the model, a CTE that lists its columns, or a column the SQL already removed (`* EXCEPT (Region)`) gets the plain `Table.AddColumn`.
- Next to a `*` nothing changes: `SELECT *, UPPER(City) AS Region` would return two `Region` columns in SQL too.
- Queries made by `pbt import` aren't affected, so they still round-trip unchanged.

### Databricks (Unity Catalog)

Queries built with the Azure Databricks connector (`Databricks.Catalogs`, or `DatabricksMultiCloud.Catalogs`) navigate catalog → schema → table. pbt reads that as a three-part name and writes the same navigation steps back:

```sql
-- pbt:connection Databricks.Catalogs("adb-1111111111111111.1.azuredatabricks.net", "/sql/1.0/warehouses/0000000000000000", [Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null])
-- pbt:view main.sales.v_customers
SELECT o.region, c.segment, SUM(o.amount) AS revenue
FROM main.sales.orders o
JOIN main.sales.v_customers c ON o.customer_id = c.customer_id
GROUP BY o.region, c.segment
```

```text
main_Database    = Source{[Name="main",Kind="Database"]}[Data],
sales_Schema     = main_Database{[Name="sales",Kind="Schema"]}[Data],
orders_Table     = sales_Schema{[Name="orders",Kind="Table"]}[Data],
v_customers_View = sales_Schema{[Name="v_customers",Kind="View"]}[Data],
...
```

- Tables in the same catalog and schema share one catalog step and one schema step.
- Power BI looks up views with `Kind="View"`, so `pbt import` lists each view in a `-- pbt:view` line. If you add a view to hand-written SQL, add that line too, or pbt navigates to it as a table.
- On a Databricks connection, name every table as `catalog.schema.table`. Three-part names on any other connection are rejected with an explanation.
- Native queries (`Databricks.Query`, `Value.NativeQuery`) are kept as raw M source steps.

### Microsoft Fabric (Lakehouse, Warehouse, SQL endpoint)

Fabric's connectors navigate workspace → lakehouse or warehouse → table. pbt puts the workspace and lakehouse in the `-- pbt:connection` line, so the SQL only has `schema.table`:

```sql
-- pbt:connection Lakehouse.Contents([]){[workspaceId = "00000000-0000-0000-0000-000000000001"]}[Data]{[lakehouseId = "00000000-0000-0000-0000-000000000002"]}[Data]
SELECT region, SUM(amount) AS revenue
FROM gold.orders
GROUP BY region
```

```text
Source           = Lakehouse.Contents([]),
#"Navigation 1"  = Source{[workspaceId = "00000000-0000-0000-0000-000000000001"]}[Data],
#"Navigation 2"  = #"Navigation 1"{[lakehouseId = "00000000-0000-0000-0000-000000000002"]}[Data],
gold_Schema      = #"Navigation 2"{[Id = "gold", ItemKind = "Schema"]}[Data],
gold_orders      = gold_Schema{[Id = "orders", ItemKind = "Table"]}[Data],
...
```

- **Lakehouse without schemas:** tables appear as `dbo.<table>`, the name its SQL analytics endpoint uses, and `pbt import` adds the line `-- pbt:lakehouse no-schemas`. Add that line yourself when you write SQL for such a lakehouse.
- **Warehouse:** the same, with `Fabric.Warehouse([])` and `warehouseId`.
- **SQL endpoint:** `Sql.Database("….datawarehouse.fabric.microsoft.com", "MyLakehouse")` works like any SQL Server. `Sql.Databases("server")` followed by picking a database works too, as `Sql.Databases("server"){[Name="MyLakehouse"]}[Data]`.
- The IDs can be parameters (`{[workspaceId = WorkspaceId]}`), or names (`workspaceName`, `lakehouseName`). pbt keeps whatever is there.
- A query that reads from two lakehouses, or from `Files`, keeps its source steps as raw M.

## Parameters

A model parameter read inside a step, such as incremental refresh's `RangeStart` and `RangeEnd`, becomes a
Databricks SQL named parameter marker, and `pbt build` turns it back into the parameter:

```sql
-- pbt:parameter :RangeStart TIMESTAMP = TIMESTAMP '2024-01-01 00:00:00'
-- pbt:parameter :RangeEnd TIMESTAMP = TIMESTAMP '2025-01-01 00:00:00'
WITH `Filtered Rows` AS (
  SELECT * FROM dbo.Orders
  WHERE OrderDate >= :RangeStart AND OrderDate < :RangeEnd
)
SELECT * FROM `Filtered Rows`
```

```text
#"Filtered Rows" = Table.SelectRows(dbo_Orders, each [OrderDate] >= RangeStart and [OrderDate] < RangeEnd)
```

- The `pbt:parameter` lines say each parameter's type and its value in the model (from its `expressions.tmdl`
  entry), so you know what to type when the Databricks SQL editor asks for it. They're for reading only: the
  build doesn't need them. A name that isn't a plain word is quoted, as `` :`Sales Region` ``.
- `pbt build` checks each `:name` against the model's parameters and refuses one the model doesn't have
  (add it in Desktop with *Manage Parameters* first). It doesn't create or change parameters.
- In PySpark the code reads them from a dict at the top, filled in with the model's values:
  `F.col('OrderDate') >= F.lit(params['RangeStart'])`. A parameter pbt can't read a value for is `None`, with a
  comment to set it.
- `pbt convert` on a lone `.m` file can't see the model, so any name in an expression that isn't a step of the
  query (or a library name like `Number.PI`) is taken for a parameter. Pass `--model` to check against the real ones.
- Parameters where pbt needs a number written out (the count in *Keep top rows*, a `Text.Start` length in the
  PySpark view) are still flagged. Positional markers (`?`) are refused.

## PySpark

`pbt import --lang pyspark` writes each query as PySpark DataFrame code, one variable per Power Query step. Simple steps read back into M, so you can edit them and run `pbt build --queries pyspark/`:

```python
# pbt: query 'Customers'. Each variable is one Power Query step; `pbt build` compiles simple steps back to M.
# pbt:connection Sql.Database("srv", "db")
# pbt:name keep_gold = Keep gold
from pyspark.sql import functions as F

dbo_customers = spark.table('dbo.Customers')
removed_other_columns = dbo_customers.select('CustomerID', 'Name', 'Tier')
keep_gold = removed_other_columns.filter(F.col('Tier') == 'Gold')

result = keep_gold
```

- **What reads back:** `spark.table(...)` (or `spark.read.table`), `filter` / `where` (a Column or a SQL string), `select` (names, columns, `.alias(...)`), `withColumn`, `withColumns`, `withColumnRenamed`, `drop`, `groupBy(…).agg(…)` / `.count()` (and `df.agg(…)` for the whole table), `join`, `orderBy` / `sort`, `limit`, `distinct` / `dropDuplicates()`, and `unionByName` / `union`. Expressions: `F.col`, `F.lit`, `df["col"]`, the usual operators (`&`, `|`, `~`, comparisons, arithmetic), `F.when(...).otherwise(...)`, `.isNull()`, `.isNotNull()`, `.isin(...)`, `.between(...)`, `.cast(...)` (type names or `pyspark.sql.types` classes), `.contains` / `.startswith` / `.endswith` / `.like`, `F.upper`, `F.lower`, `F.trim`, `F.length`, `F.abs`, `F.round`, `F.bround`, `F.substring`, `F.concat`, `F.concat_ws`, `F.coalesce`, `F.replace`, `F.year` / `F.month` / `F.dayofmonth`, `F.date_add`, `F.to_date(F.lit('2026-01-31'))`, and `F.expr("…")` with Spark SQL inside. Window functions: see *Windows* below. A file that keeps steps as raw M can't be read back yet: edit its SQL view instead.
- **How:** each method call becomes one Spark SQL CTE, which goes through the same compiler as hand-written SQL. A DataFrame method and its SQL run the same way in Spark, so PySpark gets the same Power Query steps and the same checks (and some messages speak SQL).
- **Step names:** a variable assigned once names its step: `filtered_rows` becomes *Filtered Rows*. Names a variable can't spell are kept in `# pbt:name variable = Step name` lines. Steps earlier in a chain, and a variable assigned again and again (`df = df.filter(...)`), get the names Power Query's UI would use (*Filtered Rows*, *Renamed Columns*…). The query returns `result`, or else the last DataFrame assigned.
- **Tables:** `spark.table('dbo.Orders')` reads a table through the `# pbt:connection` line; a bare name, `spark.table('Customers')`, is another query in the model (in a lakehouse without schemas, a bare name is a table unless the model has a query by that name, or the line says `# Power Query query`). Names with spaces go in backticks: ``spark.table('`Sales Targets`')``. `display(df)` and `df.show()` lines are skipped, so notebook code can be pasted in.
- **`withColumn`** replaces a column that's there and adds one that isn't. pbt knows a column is there when its value reads it, or the earlier steps or the model show it. On a database table pbt can't see, `withColumn("Region", …)` without reading `Region` is an add, which fails the refresh if the table already has a `Region`.
- **Grouping:** `.agg(…)` takes `F.sum`, `F.avg` / `F.mean`, `F.min`, `F.max`, `F.count`, `F.countDistinct`, each named with `.alias(…)` (Spark would call it `sum(Sales)`), so `.agg({"Sales": "sum"})` and `.groupBy(…).sum(…)` are refused with the form to write. `F.count("*")` and `F.count(F.lit(1))` count rows (`Table.RowCount`); `.count()` after `groupBy` makes a column called `count`, as in Spark.
- **Joins:** `orders.join(customers, "CustomerID", "left")` (or a list of keys) is a merge on those keys that keeps one `CustomerID`, as Spark does. A condition works too: `orders["CustomerID"] == customers["CustID"]`, several joined with `&`, and `F.col("Tier")` when pbt can see which DataFrame has `Tier`. A `.drop(customers["CustomerID"])` straight after the join is folded in. `how` can be inner, left, right, full / outer or left_anti; semi and cross joins have no Power Query merge and are refused. The right-hand side can be a chain (`customers.filter(…)`), which becomes steps of its own, and `F.broadcast(…)` is ignored. A right or full join on a condition whose two keys have the same name would return two columns of that name, so pbt asks you to rename one. The PySpark view writes merges as `join(right.select(F.col("k").alias("__r_k"), …), …).drop("__r_k")`, which reads back as one merge and expand, with no extra steps.
- **Sorting:** `orderBy("a", F.col("b").desc())`, `F.desc("b")`, or `ascending=` (one flag or one per column). Power Query sorts nulls first going up and last going down, as Spark does by default, so `asc_nulls_last()` and `desc_nulls_first()` are refused. `dropDuplicates(["CustomerID"])` keeps any row of each group, so it's refused with the keep-row-1 pattern to write instead (see *Windows*); `dropDuplicates()` on every column is fine.
- **Windows:** `F.row_number().over(Window.orderBy(…))` is an index column (with `- 1`, `* 10 + 100` and `.cast(…)` as in SQL). `F.last(c, ignorenulls=True)` over `Window.orderBy(…).rowsBetween(Window.unboundedPreceding, Window.currentRow)` is fill down; `F.first(…)` over `rowsBetween(Window.currentRow, Window.unboundedFollowing)` is fill up (`F.last_value` / `F.first_value(c, ignoreNulls=True)` and `rowsBetween(0, …)` work too). `.withColumn("rn", F.row_number().over(Window.partitionBy(…).orderBy(…))).where(F.col("rn") == 1).drop("rn")` keeps the first row of each group: a sort and Remove Duplicates, as `QUALIFY … = 1` in SQL. Each becomes the same SQL window the SQL view uses, so the same shapes are accepted; a window can be inline or a variable (`w = Window.orderBy("LineNo")…`), and `from pyspark.sql.window import Window` works. Refused with the fix: `F.last` without `ignorenulls=True` (that takes nulls too, so nothing is filled), a fill window without `rowsBetween` (rows that tie on the sort columns would see each other), `F.row_number()` over `partitionBy` other than in that keep-row-1 pattern, `F.rank()` and other window functions, and aggregates over a window. An index the M left untyped keeps a `# pbt:untyped-index <step>` line, as in the SQL view.
- `drop` and `withColumnRenamed` of a column that isn't there do nothing in Spark; in Power Query the step fails at refresh.

## What converts

| Power Query | SQL |
|---|---|
| Filter rows (`Table.SelectRows`) | `WHERE` |
| Add column, conditional column (`if … then … else`) | `expr AS col`, `CASE WHEN` |
| Choose / remove / rename columns | `SELECT a, b`, `* EXCEPT (…)`, `a AS b` |
| Reorder columns (`Table.ReorderColumns`) | `SELECT a, b, * EXCEPT (a, b)`, or every column in order when pbt knows them |
| Change type | `CAST` |
| Transform column (Upper, Trim, …), Replace values | `* EXCEPT (c), f(c) AS c` |
| Group by: Sum, Average, Min, Max, Count rows, Count distinct | `GROUP BY` + aggregates |
| Merge queries + expand (inner, left, right, full, left anti) | `JOIN` |
| Sort, Keep top rows, Remove duplicates | `ORDER BY`, `LIMIT`, `DISTINCT` |
| Index column straight after a sort (`Table.AddIndexColumn`) | `ROW_NUMBER() OVER (ORDER BY …)` |
| Fill down / up straight after a sort (`Table.FillDown`, `Table.FillUp`) | `LAST_VALUE(c) IGNORE NULLS OVER (ORDER BY … ROWS …)` |
| Remove duplicates on selected columns straight after a sort (`Table.Distinct(t, {"a"})`) | `QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY …) = 1` |
| Append queries (`Table.Combine`) | `UNION ALL` (`UNION` becomes append + remove duplicates) |
| Unpivot (`Table.Unpivot`, `Table.UnpivotOtherColumns`) | `UNPIVOT (Value FOR Attribute IN (a, b))` |
| Text, number and date functions; `??`; `List.Contains` | `UPPER`, `SUBSTRING`, `ROUND`/`BROUND`, `COALESCE`, `IN`, … |
| Model parameters in expressions (`each [OrderDate] >= RangeStart`) | Named parameter markers (`:RangeStart`); see [Parameters](#parameters) |

Things pbt **flags** (with the reason) include fill down/up, index columns and removing duplicates on selected columns that don't come straight after a sort, pivot, unpivot-other-columns on a table pbt can't see, "All Rows" groupings, custom functions, other queries or steps read inside an expression, web/API calls and window functions other than `ROW_NUMBER()`, `LAST_VALUE` and `FIRST_VALUE`.

### Semantics pbt handles for you

- **Nulls:** M's `[x] = null` becomes SQL `x IS NULL`, and SQL `x = NULL` (never true) is rejected with an explanation.
- **Sorting nulls:** `Table.Sort` puts nulls first going up and last going down, which is Spark's default too. An `ORDER BY` with `NULLS FIRST` / `NULLS LAST` the other way round (`Amount DESC NULLS FIRST`) is refused; before, pbt dropped it and the M sorted the nulls to the other end.
- **Rounding:** M's `Number.Round` rounds half to even, so it becomes `BROUND`. SQL `ROUND` becomes `Number.Round(…, RoundingMode.AwayFromZero)`.
- **Case-insensitive text matching** (`Comparer.OrdinalIgnoreCase`) becomes `LOWER()` on both sides.
- **`Text.Middle` is 0-based and `SUBSTRING` is 1-based;** pbt adjusts the index.
- **Names from the `SELECT` list** can be used further along it and in `GROUP BY`: `SELECT OrderID AS ID, ID * 2 AS Twice` computes `OrderID * 2`. As in Spark, a column of the table with that name wins over the alias. When pbt can't see the table's columns (a database table, say), it reads the table's column and `pbt build` prints a warning; repeat the expression, or write `Orders.ID`, to settle it.
- **Reordering:** `Table.ReorderColumns` leaves the columns it doesn't list where they are; the listed ones swap into the places they held. When pbt can see every column (after a Choose Columns step, say, or reading another query at `pbt build`), the SQL lists them all in Power Query's final order, with a `-- pbt:reorder <step>` line so `pbt build` writes `Table.ReorderColumns` again. Otherwise it writes `SELECT a, b, * EXCEPT (a, b)`, which keeps every column. Going the other way, `SELECT a, b, * EXCEPT (a, b)` becomes `Table.ReorderColumns`, listing every column when pbt can see them. The PySpark view adds a small `reorder_columns` helper that matches M exactly.
- **Appending:** `Table.Combine` lines columns up by name and fills missing ones with null; SQL `UNION ALL` lines them up by position. pbt writes `UNION ALL` and adds a `-- pbt:warning` so you check that every input has the same columns in the same order. In hand-written SQL, branches that list their columns must use the same names in the same order (or write `UNION ALL BY NAME`), otherwise pbt refuses rather than build M that pairs the wrong columns. The PySpark view uses `unionByName(..., allowMissingColumns=True)`, which matches M exactly.

- **Unpivoting:** `Table.Unpivot` and Spark's `UNPIVOT` both leave out null values (Spark's default is `EXCLUDE NULLS`) and put the attribute and value columns after the columns they keep. `UNPIVOT INCLUDE NULLS`, several value columns, and `IN (Jan AS January)` are refused, as Power Query can't do them in one step; rename the column first instead. The PySpark view uses `DataFrame.unpivot` and filters out nulls to match.
- **Index columns:** Power Query numbers rows in the order they arrive, so pbt converts *Add Index Column* when the step before it is a sort. `Table.Sort` by Sales descending, then `Table.AddIndexColumn(…, "Rank", 1, 1, Int64.Type)`, becomes `ROW_NUMBER() OVER (ORDER BY Sales DESC) AS Rank`. Other starts and increments become arithmetic: *From 0* is `ROW_NUMBER() OVER (…) - 1`, and starting at 100 going up by 10 is `(ROW_NUMBER() OVER (…) - 1) * 10 + 100`. Going the other way, `ROW_NUMBER() OVER (ORDER BY …)` in a `SELECT` list (with or without that arithmetic) becomes a sort and an index column, typed `Int64.Type`, or the type of a `CAST` around it. An index without a column type, which older versions of Desktop wrote, gets a `-- pbt:untyped-index <step>` line so `pbt build` writes it without one again. `PARTITION BY`, `RANK()`, other window functions, a window in `WHERE` or `QUALIFY`, and `ROW_NUMBER()` in a `SELECT` with `GROUP BY` are refused with a hint (number the rows in a CTE, then filter or group in the next one). Both languages sort nulls first going up and last going down, so `NULLS FIRST` / `NULLS LAST` the other way round are refused. On a database table pbt can't see, the index is added under a temporary name and renamed, as for computed columns above. The PySpark view uses `F.row_number().over(Window.orderBy(…))`.
- **Fill down / up:** Power Query fills in the order rows arrive, so pbt converts *Fill Down* and *Fill Up* when the step before them is a sort (or an index or fill step straight after one). `Table.Sort` by LineNo, then `Table.FillDown(…, {"Dept"})`, becomes `LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS Dept`; fill up is `FIRST_VALUE(…) IGNORE NULLS OVER (ORDER BY … ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)`. Going the other way, those two shapes in a `SELECT` list become a sort and a fill step, and `LAST_VALUE(Dept, true)` and `LAST(Dept) IGNORE NULLS` work too. Fills with the same order share one step, as Desktop writes them. pbt refuses the shapes that would give something else: no `IGNORE NULLS` (that's the column unchanged), the default frame (rows that tie on the `ORDER BY` columns would see each other), `PARTITION BY`, a filled column under a new name (Power Query fills in place, so rename it in the next CTE), and a `SELECT` that also reads the column before it's filled. A fill after a step that filled one of the sort columns stays as raw M, because SQL would order by the filled values. The PySpark view uses `F.last(…, ignorenulls=True)` over a `Window` with the same frame.
- **Remove duplicates on selected columns:** Power Query keeps the first row of each group in the order rows arrive, so pbt converts *Remove Duplicates* on some columns when the step before it is a sort (or an index, fill or remove-duplicates step straight after one). `Table.Sort` by OrderDate descending, then `Table.Distinct(…, {"CustomerID"})`, becomes `SELECT * FROM … QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC) = 1`: each customer's latest order. Power Query can skip a sort that comes before `Table.Distinct` and then keep any row of a group, so pbt warns when the M doesn't buffer the sorted rows, and `pbt build` always writes `Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})`. Going the other way, `QUALIFY ROW_NUMBER() OVER (PARTITION BY … ORDER BY …) = 1` (or `<= 1`) becomes a sort and a remove-duplicates step, after `WHERE` and before the `SELECT` list, as in Spark; the `ORDER BY` column doesn't have to be selected. Refused with a hint: other `QUALIFY` filters (`= 2`, `RANK()`, plain conditions), no `PARTITION BY` (that's `ORDER BY … LIMIT 1`), no `ORDER BY`, expressions instead of columns, `QUALIFY` with `GROUP BY`, and `QUALIFY` next to window functions in the `SELECT` list. `Table.Distinct` with a comparer (`Comparer.OrdinalIgnoreCase`) stays as raw M. The PySpark view numbers the rows with `F.row_number()` over a `Window.partitionBy(…).orderBy(…)` and keeps row 1; `dropDuplicates` would keep any row.
- **Unpivot other columns** (what Desktop's *Unpivot Columns* writes) unpivots every column it doesn't keep, so the SQL has to list them. pbt can when it sees every column going in: after a Choose Columns or Group By step, or when the step reads another query in the model (its steps, then the TMDL column list). A `-- pbt:unpivot-others <step> keep {…}` line then makes `pbt build` write `Table.UnpivotOtherColumns` again. If the input later gains a column the `UNPIVOT` doesn't list, `pbt check` reports the query as stale and `pbt build` writes `Table.Unpivot` with the listed columns, which is what the SQL says, and warns. On a database table pbt can't see, the step stays as raw M.

### Known differences

- In SQL, renamed or retyped columns move to the end of the column list. In M they stay in place. This doesn't affect the model.
- An `ORDER BY` in a CTE isn't guaranteed to carry through later CTEs in Spark. In M, sort order is preserved.
- `SELECT * EXCEPT (Amount), CAST(Amount AS BIGINT) AS Amount, Amount * 2 AS Doubled` changes the type first, so `Doubled` uses the converted `Amount`. SQL would use the original.
- When pbt can't see every column (a database table, say), `SELECT a, b, * EXCEPT (a, b)` puts `a` and `b` first, while `Table.ReorderColumns` only swaps them among their own places. The two agree when the list names every column, as Power Query writes it. Moving a single column to the front this way does nothing in M, and `pbt build` warns about it. Column order doesn't affect the model.
- Spark's `UNPIVOT` needs the unpivoted columns to have a common type and errors when it can't find one; Power Query's value column can mix types. If the columns' types differ, change them first.
- When rows tie on every sort column, which of them gets which index number, which value fills which row, or which row of a group survives Remove Duplicates, isn't fixed in either language: Spark picks an order, and Power Query keeps the order the rows arrived in, which a database doesn't promise. Add a column that's unique (an ID or line number) as the last sort column to make the result repeatable.
- Fill down or up on an Excel or CSV sheet with no sort before it stays as raw M: the sheet's row order is the only order there is, and SQL has no row order to fill in.
- Unpivot other columns straight from a database table stays as raw M: pbt can't see the table's columns, and the model only keeps the query's final columns.

## Query folding (`pbt lint`)

`pbt lint` reads every query in the model and reports the step where query folding stops, why, and how many later steps Power Query then runs itself instead of the source:

```text
$ pbt lint MyReport.SemanticModel
! Sales          breaks
    Added Index: Table.AddIndexColumn: index columns don't fold: Power Query numbers the rows itself; the 3 steps after it run in Power Query too
    also: Invoked Custom Function: calls the custom function fnClean for each row; Power Query runs it itself, so this step doesn't fold (folding already stopped at "Added Index"; this step would stop it next)
✔ Customers      folds
· Sales Targets  no-fold
    Source: Excel files don't fold, so Power Query does every step itself; nothing to fix here

1 fold, 1 stop folding, 1 read a source that never folds, 0 unclear.
```

- **What it flags:** `Table.Buffer` (also inside another step), index columns, fill down/up, keep or remove bottom rows, reverse rows, transpose, promote/demote headers, inserted rows, split column; custom functions called for each row or applied to a column (from the model or defined in the query); per-row lookups into another table in an added column; "All Rows" groupings; joins and appends of data from two different sources (with the `EnableCrossDatabaseFolding` hint for two databases on one SQL Server); and steps after a native query (`Value.NativeQuery` without `[EnableFolding=true]`, or the `Query` option of `Sql.Database`).
- **Sources:** SQL Server, Oracle, PostgreSQL, MySQL, Snowflake, BigQuery, Redshift, Teradata, SAP HANA, DB2, Databricks and Fabric count as folding sources. Excel, CSV, JSON, folders, SharePoint files and tables typed into the query never fold, so those queries get a note, not a warning. A query that reads another query carries on from where that one stopped; parameters count as their value.
- **What it can't judge:** a step it doesn't know (`Table.Pivot`, say), an unfamiliar connector, or a custom function given the whole table gets a note, and pbt stops checking that query there rather than guess. It looks at the shape of each step, not at every function inside it: a filter that calls a text function your connector can't translate still passes. Desktop's *View Native Query* and folding indicators have the final word.
- `pbt lint queries/Sales.sql` lints the M that a SQL file compiles to, and `pbt lint query.m --model MyReport.SemanticModel` lints one M file with the model's other queries in view. `--json` prints the findings for other tools.
- It exits with 1 when a query stops folding, so it can run in CI next to `pbt check`. Note that `pbt build` writes a `Table.Buffer` for `QUALIFY ROW_NUMBER() … = 1` (see *Remove duplicates on selected columns* above), which `pbt lint` reports.

## Column lineage (`pbt lineage`)

`pbt lineage` lists, for every column a query returns, the source table and column it comes from and the steps that change it on the way:

```text
$ pbt lineage MyReport.SemanticModel --query Sales
✔ Sales  traced
    Region  ← dbo.Orders.Region
                Uppercased: UPPER(Region)
    Tier    ← dbo.Customers.Tier via Customers
    Sales   ← dbo.Orders.Sales, dbo.Orders.Discount
                Added Custom: Sales - Discount AS Net
                Grouped Rows: SUM(Net) AS Sales
                Changed Type: type DECIMAL(19,4)
    Orders  ← no source column
                Grouped Rows: COUNT(*) AS Orders
```

- **References are followed:** `Tier` comes from the **Customers** query, which reads `dbo.Customers`, so the origin is `dbo.Customers.Tier via Customers`. Queries that refer to each other in a loop stop at the query that closes the loop.
- **What's listed:** renames, type changes, computed and transformed columns (as SQL), aggregates, fill down/up, index columns, unpivots and appends. Filters, sorts, joins and removing duplicates change which rows there are, not what a column holds, so they aren't listed.
- **Kinds** (in `--json`): `direct` (the same values, perhaps renamed or retyped), `derived` (computed from one or more columns), `aggregated`, `generated` (no source column: an index, a constant, a row count) and `unknown`.
- **Columns pbt can't list:** on `SELECT *` from a database table, pbt uses the columns the model's TMDL lists for the query (as of the last refresh). Without them it lists the columns the query names, and `*` for the rest.
- **Raw M:** columns from Excel, CSV and other raw M sources show the connector and step they come from. When a query ends in raw M (a step pbt can't translate), columns are traced from the last step pbt understands, and marked as passing through raw M that may change them; columns only the raw M makes are `unknown`.
- The temporary names `pbt build` uses on tables it can't see (`__pbt_Region`, `c.Name`) are left out; you see the final names.
- `pbt lineage queries/Sales.sql --model MyReport.SemanticModel` traces one file; `--queries queries` traces a model with your edited SQL in place of its M, as `pbt build` would. `--query` (repeatable) picks queries, `--json` prints everything for other tools.
- Names are Power Query's column names, which is what the model's `sourceColumn` holds; a column renamed in the model itself shows under its Power Query name.

## Power BI Desktop buttons

```bash
pbt desktop install        # adds "pbt", "pbt build", "pbt lint" and "pbt lineage" under External Tools
                           # (run from an administrator prompt)
pbt desktop install --lang pyspark --name "pbt PySpark" --button import   # another import button, for PySpark
```

Restart Desktop, open a Power BI project (`.pbip`), save it, and press **External Tools > pbt**. A console
window shows which file it found and writes the queries to a `queries` folder next to the `.pbip`, as
`pbt import --update` would; press Enter to close it.

Edit the files, then press **External Tools > pbt build**. It shows what `pbt build` would change, asks,
builds the `queries` folder into the model, and asks Desktop to reload the project from disk (Desktop
Bridge `file.reload/v1`), so the new queries show in Desktop without closing it.

- **Save first:** if Desktop has unsaved changes, the build button stops. Reloading would drop them, and
  saving them afterwards would overwrite the build. It also won't reload if changes appear while it builds.
- **Changes made in Desktop:** if a query was changed in the model since pbt last built or imported it
  (edited in Desktop's Power Query editor, say), building would replace that change. The button lists those
  queries and asks first (`--force` skips the question). To keep the Desktop change, press **pbt** first.
- **No Desktop Bridge** (an older Desktop, or turned off): pbt can't check for unsaved changes or reload,
  so it asks whether everything is saved, builds, and tells you to close Desktop without saving and open
  the project again.

Two more buttons read the open model and change nothing in it:

- **External Tools > pbt lint** prints the [folding report](#query-folding-pbt-lint) for every query in
  the model: which step stops query folding, and why.
- **External Tools > pbt lineage** prints [where each column comes from](#column-lineage-pbt-lineage) and
  saves the same as JSON (what `pbt lineage --json` prints) next to the `.pbip`, as `Sales.lineage.json`
  for `Sales.SemanticModel`. Pressing it again replaces that file. `--out` saves it elsewhere;
  `--queries queries` traces the query files instead of the model's M, as `pbt build` would write them.

- **Which file:** Desktop only tells an external tool the port of its local model, not the file. pbt asks
  Desktop through the Desktop Bridge (Options > Security > Desktop Bridge, on by default), then falls back
  to the command line Desktop was started with (a double-clicked `.pbip`), then asks you to drag the
  `.pbip` into the window. With several Desktop windows open and no way to tell, it lists them.
- **Saved files only:** pbt reads the project on disk. If Desktop says there are unsaved changes, the
  import, lint and lineage buttons ask before reading the saved version.
- **Pressing it again** never loses work: a file is replaced only when it is still as pbt last wrote it
  (pbt keeps a hash of each file it writes in `queries/.pbt-imported.json`), or when it is what pbt last
  built into the model and only the model's query changed since. Edited files are left alone, with the
  reason and what to run.
- `.pbix` files and reports connected to a published model have no Power Query in the project; the button
  says so. A model saved as `model.bim` needs Desktop's *Store semantic model using TMDL format* preview
  feature.
- `pbt desktop install` writes `pbt.pbitool.json`, `pbt-build.pbitool.json`, `pbt-lint.pbitool.json` and
  `pbt-lineage.pbitool.json` into
  `C:\Program Files (x86)\Common Files\Microsoft Shared\Power BI Desktop\External Tools`, pointing at the
  Python pbt is installed in (a virtual environment works). Without administrator rights it saves the files
  in the current folder and prints the `copy` commands. `--button` picks some: `import`, `build`, `lint`,
  `lineage`, a comma list (`--button lint,lineage`), or `both` for import and build only. `--dir` writes
  elsewhere; `--print` only prints one.
- From a terminal, `pbt desktop run --project Sales.pbip` does what the import button does,
  `pbt desktop build --project Sales.pbip --no-reload` what the build button does without the reload, and
  `pbt desktop lint` / `pbt desktop lineage` with `--project` what those buttons do.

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
  m/connection.py  split a connection into its navigation steps
  sql/to_ir.py     Spark SQL -> plan (via sqlglot)
  sql/resolve.py   which joined table each column without an alias belongs to
  ir.py            the shared plan: named steps, expressions, flags
  columns.py       which columns each step of a plan returns
  schema.py        column names and types from TMDL, and lookup by query name
  emit/sql.py      plan -> Spark SQL (one CTE per step)
  emit/m.py        plan -> M
  emit/pyspark.py  plan -> PySpark
  pyspark/to_ir.py PySpark DataFrame code -> plan (each method call becomes one SQL CTE, then sql/to_ir.py)
  tmdl.py          find/replace M in TMDL partitions and expressions, read column definitions
  lint.py          which steps stop query folding, and why
  lineage.py       where each output column comes from
  desktop.py       the External Tools buttons: find the file open in Desktop, reload it, the .pbitool.json files
  project.py       import / build / check / lint / lineage
```

## Development

```bash
pip install -e ".[dev]"
pytest
```

The key test property: **M → SQL → M → SQL is a fixpoint**. Converting back and forth never drifts.

Use only synthetic examples in tests, fixtures and issues. Never commit real client queries, table names or data.

## Roadmap

The detailed, ordered list is in [BACKLOG.md](BACKLOG.md).
