# Backlog

Built from the README roadmap. Each item should fit in one nightly session.
Ordered by how much it helps a consultant using pbt on real Power BI projects.
Lewis: reorder freely, and add notes under any item; the nightly session takes
the top unchecked item and follows your notes.

## Sources

- [x] **Databricks Unity Catalog sources.** `Databricks.Catalogs(...)` with
      `Name/Kind` navigation (Database → Schema → Table/View) becomes
      `catalog.schema.table` in SQL, and three-part names compile back to the
      same navigation steps (`main_Database`, `sales_Schema`, `orders_Table`).
      Views keep `Kind="View"` via a `-- pbt:view` comment. Also covers
      `DatabricksMultiCloud.Catalogs`.
      *To check (Lewis):* the view step shape (`x_View = …{[Name="x",Kind="View"]}`)
      is written from memory of the connector; worth confirming against a real
      Desktop query that reads a UC view.
- [x] **`UNION ALL` ⇄ `Table.Combine`** for two or more inputs. M → SQL writes
      positional `UNION ALL` plus a `pbt:warning` (M matches columns by name).
      SQL → M accepts `UNION ALL`, `UNION ALL BY NAME`, and plain `UNION`
      (as append + `Table.Distinct`, which is the same thing, rather than a flag);
      positional branches with explicit but differently named columns are
      refused. `EXCEPT` / `INTERSECT` are refused with a hint. PySpark view uses
      `unionByName(allowMissingColumns=True)`.
      *To decide (Lewis):* Databricks' docs don't list `UNION ALL BY NAME`, so pbt
      emits positional `UNION ALL`. If your warehouses support `BY NAME`, emitting
      it would remove the column-order caveat.
- [x] **Fabric Lakehouse / Warehouse sources** as `schema.table`:
      `Lakehouse.Contents` (with and without schemas), `Fabric.Warehouse`,
      `Sql.Database` against a Fabric SQL endpoint, and `Sql.Databases` with a
      database step. The workspace/lakehouse steps live in `-- pbt:connection`.
      Navigation shapes were checked against Microsoft's Dataflow Gen2 docs.
      *To check (Lewis):* those docs show Dataflow Gen2 M; worth comparing with
      one import query made by the Lakehouse connector in Power BI Desktop.

## Schema awareness

- [x] **Read column lists and types from TMDL `column` definitions** into a
      per-table schema object (`pbt.schema.read_schema`). Uses the Power Query
      name (`sourceColumn`), and leaves out DAX columns and calculated tables.
- [x] **Expand `SELECT *` across joins** using the schema, so `l.*, r.*` and
      `SELECT *` joins compile to an expand of the right-hand columns. Columns
      come from the joined query's steps, then from TMDL. Same-named join keys
      are returned once; other same-named columns are refused with the `EXCEPT`
      to write. `pbt check` reports a query as stale when those columns change.
- [x] **Unqualified columns from a joined table.** `SELECT Region, Tier FROM Orders o
      JOIN Customers c …` finds `Tier` in Customers using the schema, in every clause
      and in `ON` / `USING`. Names in two tables or in none are refused; pbt warns
      when it can't see enough tables to tell.
- [x] **Name clashes pbt can't see.** `SELECT o.Region, c.Name FROM dbo.Orders o JOIN …`
      failed to refresh if `dbo.Orders` also has a `Name`. With no note here, this uses
      the temporary name: when pbt can't see every column to the left of a join, the
      joined columns are expanded as `c.Name` and renamed after the `SELECT` list (or
      the grouping). Next to `o.*` the name stays as written, so imported M round-trips
      unchanged. Unaliased aggregates are named after the column as written
      (`SUM(c.Amount)` → `sum_Amount`), and two aggregates with one name are refused.
      *To check (Lewis):* this adds a `Renamed Columns` step to most hand-written joins
      on a database table. If you'd rather have a warning and shorter M, say so here.
- [x] **A computed column named like one pbt can't see.** `SELECT UPPER(City) AS Region
      FROM dbo.Orders` added a column `Region`, which fails to refresh if `dbo.Orders`
      already has one (with or without a join). With no note here, this uses the temporary
      name: the column is added as `__pbt_Region` (step `Added Region`) and renamed after the
      `SELECT` list, only when pbt can't show the table lacks that name. A query in the model,
      a CTE that lists its columns, or a column already removed gets the plain add. Next to a
      `*` nothing changes, and imported queries round-trip unchanged.
      *To check (Lewis):* this adds a `Renamed Columns` step to most hand-written queries on a
      database table. If you'd rather have a warning and shorter M for both this and the join
      case, say so here and the next session will switch both.
- [x] **Reusing a `SELECT` alias without a join.** `SELECT OrderID AS ID, ID * 2 AS Twice
      FROM Orders` built M that asked for a column `ID`. Now uses what the alias stands
      for, in the SELECT list and `GROUP BY`. The table's own column wins, as in Spark;
      names in an `EXCEPT` list, `WHERE` or earlier in the list count as the table's.
      When pbt can't see the table's columns it keeps today's reading (the table's
      column) and warns, rather than refusing: a refusal would have broken swaps like
      `OrderID AS CustomerID, CustomerID AS OrderID` on a database table.
- [x] **`Table.ReorderColumns` ⇄ explicit column list.** A reorder step used to stop
      translation there, so everything after it stayed raw M. When pbt can see every column
      going in, the SQL lists them in Power Query's final order, plus a `-- pbt:reorder <step>`
      line so `pbt build` writes `Table.ReorderColumns` again. Otherwise the SQL is
      `SELECT a, b, * EXCEPT (a, b)`, which keeps the columns pbt can't see. Hand-written
      `SELECT a, b, * EXCEPT (a, b)` becomes `Table.ReorderColumns`. Before, it silently left
      the columns where they were. Power Query keeps unlisted columns in place (checked against
      Microsoft's example and a second write-up); the PySpark view gets a helper that matches.
      A partial list on known columns comes back as the full list, which gives the same order.
      `MissingField` options are still flagged.
      *To check (Lewis):* when a Desktop reorder lists every column of a database table, the
      SQL reads `SELECT a, b, c, * EXCEPT (a, b, c)`, so the `*` keeps nothing. Databricks'
      docs don't say whether an empty `* EXCEPT` is allowed. If it errors on your warehouse,
      say so here and the next session will list the columns without the `*` when the
      model's TMDL shows they're all there.
- [x] **`Table.Unpivot` (explicit columns) ⇄ Spark `UNPIVOT`.** `UNPIVOT (Value FOR Attribute
      IN (a, b))`, on a table, CTE, subquery or joined table. Both drop nulls (Spark's default
      `EXCLUDE NULLS`). `INCLUDE NULLS`, several value columns and `IN (a AS x)` are refused with
      a hint. Hand-written `UNPIVOT` and `PIVOT` used to be **silently dropped** (the M returned the
      table un-unpivoted); `PIVOT` is now refused. PySpark view: `DataFrame.unpivot` plus a null
      filter.
      *To check (Lewis):* Microsoft's docs only show unpivoting the last columns. pbt assumes
      Attribute/Value go after all kept columns when the unpivoted ones sit mid-table (as Spark
      does). Column order doesn't affect the model, but if Desktop puts them where the unpivoted
      columns were, say so and the next session will match it.
- [x] **`Table.UnpivotOtherColumns` ⇄ `UNPIVOT`** when pbt can see every column going in: earlier
      steps, or another query in the model (its steps, then its TMDL columns; `pbt import` now
      passes the model to the M reader). A `-- pbt:unpivot-others <step> keep {…}` line makes
      `pbt build` write `UnpivotOtherColumns` again, but only while the input still has exactly
      those columns plus the listed ones; if it gains one, `pbt check` says stale and the build
      writes `Table.Unpivot` (what the SQL says) with a warning, rather than silently keeping it.
      Straight from a database table it stays raw M: pbt can't see the table, and TMDL only has
      the query's final columns.
      *To decide (Lewis):* that database-table case is probably the most common one in practice
      (unpivoting a budget sheet or wide fact table). Options: (a) leave it as raw M; (b) let you
      write the column list into a `-- pbt:columns dbo.Budget Dept, Jan, Feb` line once, which
      pbt then uses for unpivots, reorders and joins; (c) read column lists from the warehouse
      (needs credentials, so probably not). (b) is one session's work if you want it.

## Window functions (given an ordering column)

- [x] **Index column after a sort ⇄ `ROW_NUMBER() OVER (ORDER BY …)`**
      (`Table.AddIndexColumn` straight after `Table.Sort`, or after a dropped `Table.Buffer` of one).
      Start and increment become arithmetic (`ROW_NUMBER() OVER (…) - 1`, `(… - 1) * 10 + 100`), and
      hand-written forms like those come back as the start and increment. `Int64.Type` is plain
      `ROW_NUMBER()`; other number types are a `CAST`; an index with no type gets a
      `-- pbt:untyped-index <step>` line so the build doesn't add one. Hand-written `ROW_NUMBER()` in a
      `SELECT` list becomes Sort + Add Index (on a table pbt can't see, under a temporary name, as for
      computed columns); `ORDER BY` an unselected column sorts after the index. Refused with a hint:
      `PARTITION BY`, `RANK()` and other window functions, windows in `WHERE`/`QUALIFY`/grouped SELECTs,
      non-default `NULLS FIRST/LAST`, `ORDER BY` an expression, and arithmetic other than `+ - *` by
      whole numbers. Before, *every* `OVER (…)` was refused, and every Desktop index column stopped
      translation there.
      *To check (Lewis):* the `Int64.Type` shape (`Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1,
      Int64.Type)`) is what current Desktop writes, from memory. Also unchecked: that Table.Sort puts
      nulls first going up, as Spark does; pbt assumes so. If a Desktop query shows otherwise, say so here.
- [x] **Fill down / up ⇄ `LAST_VALUE` / `FIRST_VALUE(col) IGNORE NULLS OVER (ORDER BY … ROWS …)`**
      when the step before is a sort (or an index or fill step straight after one, or a dropped
      `Table.Buffer` of one). Fill down's frame is `ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW`,
      fill up's `ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING`; the explicit `ROWS` frame matters,
      because the default `RANGE` frame lets rows that tie on the sort columns see each other.
      Hand-written SQL also accepts `LAST_VALUE(c, true)` and `LAST(c) IGNORE NULLS`; fills with the same
      order and direction become one step, as Desktop writes them. Refused with a hint: no `IGNORE NULLS`,
      any other frame, `PARTITION BY`, a fill under a new name or inside an expression, a `SELECT` that also
      reads the column before it's filled, and two fills where one orders by what the other filled.
      A fill after a fill of a sort column stays raw M (SQL would order by the filled values).
      `GROUP BY` detection no longer mistakes `LAST_VALUE … OVER` for an aggregate. PySpark view:
      `F.last(c, ignorenulls=True)` over a `Window` with the same frame, via `withColumns`.
      Checked tonight (not in the test suite) by running pbt's SQL in DuckDB through sqlglot and comparing
      with the M results.
      *To check (Lewis):* the step names `Filled Down` / `Filled Up` and the shape
      `Table.FillDown(#"Sorted Rows",{"Dept"})` are what Desktop writes, from memory.
      *To decide (Lewis):* a step between the sort and the fill (say *Changed Type*, often added
      automatically) makes the fill stay raw M. Steps that keep row order and don't touch a sort column
      (filters, type changes, added columns) could be allowed in between; say so here if your queries
      look like that and the next session will add it.
- [x] **Remove duplicates on selected columns ⇄ `QUALIFY ROW_NUMBER() OVER (PARTITION BY … ORDER BY …) = 1`**
      when the step before is a sort (or an index, fill or remove-duplicates step straight after one, or a
      dropped `Table.Buffer` of one). `Table.Distinct(#"Sorted Rows", {"CustomerID"})` after a sort by
      OrderDate descending becomes `SELECT * FROM … QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY
      OrderDate DESC) = 1`. Accepts `"a"` or `{"a", "b"}` as the columns, and `Table.Buffer` inline or as its own
      step. Hand-written `QUALIFY … = 1` (also `1 = …` and `<= 1`) becomes Sort + `Table.Distinct`, placed after
      `WHERE` and before the `SELECT` list as in Spark, on joined columns too. Refused with a hint: other
      `QUALIFY` filters, no `PARTITION BY` or `ORDER BY`, expressions, `QUALIFY` with `GROUP BY` or next to
      window functions in the `SELECT` list, and a `QUALIFY` name that the `SELECT` list also computes.
      Comparers (`Comparer.OrdinalIgnoreCase`) stay raw M. `ROW_NUMBER() OVER (PARTITION BY …)` in a `SELECT`
      list is still refused, now with a hint pointing to `QUALIFY`. PySpark view: `F.row_number()` over
      `Window.partitionBy(…).orderBy(…)`, keep row 1. Checked tonight (not in the test suite) by running pbt's SQL
      in DuckDB through sqlglot and comparing with the M results.
      *To decide (Lewis):* Power Query can skip a sort before `Table.Distinct` and keep any row of a group
      (a known community issue; the fix is `Table.Buffer`). So `pbt build` **always** writes
      `Table.Distinct(Table.Buffer(#"Sorted Rows"), {…})`, and `pbt import` warns when the M had no buffer.
      That makes the M do what the SQL says, but it changes Desktop's M on the first build and stops query
      folding from that step on (the buffered rows are loaded into memory). Alternatives: (a) keep it;
      (b) only write `Table.Buffer` where the imported M had one (a `-- pbt:unbuffered <step>` line would
      remember), so Desktop queries come back exactly as they were; (c) never write it. Say which here.
      *To decide (Lewis):* Remove Duplicates with **no** sort before it (deduplicating a dimension key, say)
      is still flagged, because which row survives is up to the engine. If your queries do this where the rows
      of a key are identical anyway, pbt could convert it to `QUALIFY ROW_NUMBER() OVER (PARTITION BY a
      ORDER BY a) = 1` with a warning; say so here.
      *To check (Lewis):* the step name `Removed Duplicates` and the shape
      `Table.Distinct(#"Sorted Rows", {"CustomerID"})` are what Desktop writes, from memory.

## Quality and linting

- [x] **Fold linter (`pbt lint`):** for every query in a model (or one `.m`/`.sql` file), the step where
      folding stops, the reason, and how many later steps run in Power Query because of it; later steps
      that would also stop it are listed as `also:`. Flags `Table.Buffer` (also nested), index columns,
      fill down/up, bottom rows, reverse, transpose, promote/demote headers, inserted rows, split column,
      custom functions per row or per column, per-row lookups into another table, "All Rows" groupings,
      joins/appends across two sources (two databases, two lakehouses, or a non-folding query; with the
      `EnableCrossDatabaseFolding` hint), and steps after a native query (`Value.NativeQuery` without
      `[EnableFolding=true]`, or `Sql.Database(…, [Query=…])`). Excel/CSV/web/typed-in sources get a note,
      not a warning. Unknown steps and connectors get a note and stop the check there rather than guess.
      References between queries are followed, parameters resolve to their value, unused steps are
      skipped. `--json` for other tools; exits 1 when a query stops folding. Native-query folding and
      bottom rows were checked against Microsoft's docs; the rest is the usual community guidance.
      *To decide (Lewis):* it flags the `Table.Buffer` that `pbt build` writes for `QUALIFY … = 1`
      (the open question under *Remove duplicates* above). Options (b) or (c) there would silence it.
      *To decide (Lewis):* exit code 1 on any stop makes it usable in CI, but most real models have a
      few steps that can't fold on purpose. If you want it in CI, a `-- pbt:lint-ok <step>` line or a
      `--max-breaks N` option is one short session; say which.
      *To check (Lewis):* `Table.SplitColumn` is flagged as "usually doesn't fold", and `Table.Pivot`,
      `Table.Skip` and `Table.AddRankColumn` are left as "pbt can't tell". If you see a Desktop folding
      indicator that says otherwise on SQL Server or Databricks, note it here.
- [x] **Column-level lineage (`pbt lineage`):** for each output column, the source table and column(s)
      it comes from and the steps that change it (renames, type changes, computed/transformed columns as
      SQL, aggregates, fills, index columns, unpivots, appends), as text or `--json` with a kind per column
      (`direct` / `derived` / `aggregated` / `generated` / `unknown`). References to other queries are
      followed to their tables (`dbo.Customers.Tier via Customers`); loops stop. `SELECT *` on a table pbt
      can't see uses the model's TMDL columns, otherwise lists `*`. Raw M sources show their connector
      (`Excel.Workbook`); columns passing through a raw M tail are marked, and ones only it makes are `unknown`.
      pbt's temporary names (`__pbt_X`, `c.Name`) are hidden. Works on a model, one `.m`/`.sql` file
      (`--model`), or a model with edited SQL (`--queries`); `--query` picks queries.
      *To decide (Lewis):* filters, join keys, sorts and dedups aren't shown, since they change rows, not
      column values. A `--rows` option could list, per query, the columns that decide which rows survive
      (e.g. `WHERE Year = 2026`, join on `CustomerID`), which is often what an audit asks. Say if you want it.
      *To decide (Lewis):* names are Power Query names (`sourceColumn`). When the model renames a column
      (TMDL `column "Sales Amount"` with `sourceColumn: Amount`), the report could show the model's name too.
      Say if that would help, e.g. for documenting a model for a client.

## PySpark → M

- [x] **Parse simple DataFrame chains:** `spark.table` / `spark.read.table`, `filter/where` (Column or SQL
      string), `select` (with `.alias`), `withColumn`, `withColumns`, `withColumnRenamed`, `drop`, and the
      usual Column expressions (`F.col`, `F.lit`, `df["c"]`, operators, `F.when`, `.isin`, `.cast`, `.between`,
      text/number/date functions, `F.expr("…")`). New `pbt/pyspark/to_ir.py` turns each method call into one Spark
      SQL CTE and hands it to the SQL compiler, so PySpark gets exactly the steps and checks SQL gets (a
      DataFrame method and its SQL run the same in Spark). Errors name the line. `pbt convert q.py`, `pbt build
      --queries pyspark/`, `pbt check`, `pbt lint q.py` and `pbt lineage q.py` all read `.py` files; `build` refuses
      a folder with both `X.sql` and `X.py`. The PySpark view now writes `# pbt:connection` / `view` /
      `lakehouse` lines and `# pbt:name var = Step name` where the variable can't spell the step, and is a
      fixpoint (M → PySpark → M → PySpark) for queries using these steps. Files with a raw-M tail are refused
      with a hint to edit the SQL view. `display(df)` / `df.show()` lines are skipped.
      *To decide (Lewis):* a variable assigned once names its step (`filtered_rows` → *Filtered Rows*);
      hand-written `df = df.filter(…)` gets Desktop's names (*Filtered Rows*, *Renamed Columns*…). If you'd
      rather hand-written code always got Desktop's names, say so.
      *To decide (Lewis):* on a database table pbt can't see, `withColumn("Region", F.upper("City"))` is read as
      an add (Spark would replace an existing `Region`; the M then fails at refresh, loudly). A warning on each
      such step is possible but would fire on most Desktop "Added Custom" steps on a database table.
- [x] **PySpark `groupBy().agg()`, `join`, `orderBy`, `limit`, `distinct`** (and `unionByName` / `union`).
      Each becomes one Spark SQL CTE, as before, so it gets the SQL compiler's steps and checks. `groupBy(keys)`
      (or `groupby`, or none: `df.agg(…)`) with `.agg(F.sum / avg / mean / min / max / count / countDistinct(…)
      .alias(…))` or `.count()`; `F.count("*")` and `F.count(F.lit(1))` count rows. `join` on a key, a list of keys,
      or `left["a"] == right["b"]` conditions joined with `&` (`F.col` too, when pbt can see which side has it),
      with `how` inner / left / right / full / outer / left_anti in Spark's spellings; a `.drop` of the right-hand key
      straight after is folded into the merge. The right-hand side may be a chain (its steps come first) or
      `F.broadcast(…)`. `orderBy` / `sort` with names, `.asc()` / `.desc()`, `F.asc` / `F.desc` or `ascending=`;
      `limit(n)`; `distinct()` / `dropDuplicates()`. The PySpark view's merges
      (`join(right.select(F.col("k").alias("__r_k"), …), …).drop("__r_k")`) read back as one merge and expand,
      with no extra steps, so for queries using these steps M → PySpark → M builds exactly what M → SQL → M builds
      (tested on three shapes and the sample model's Sales query). Refused with a hint: aggregates without `.alias`,
      `.agg({…})`, `.groupBy().sum(…)`, aggregates outside `.agg`, computed group keys, `asc_nulls_last` /
      `desc_nulls_first`, `dropDuplicates(subset)`, semi and cross joins, non-equality join conditions, `F.col`
      pbt can't place on one side, and right / full joins on a condition whose two keys share a name (Spark returns
      both). The PySpark view no longer carries the SQL view's positional `UNION ALL` warning, which doesn't apply to
      `unionByName`.
      *To decide (Lewis):* a join step hand-written in PySpark is named after Desktop's expand step
      (`orders.join(customers, …)` on its own line → *Expanded dbo_Customers*, an anti join → *Removed Columns*);
      the merge before it is *Merged Queries*. Say if you'd rather have different defaults.
      Note: `union` / `unionAll` (by position) are read as positional `UNION ALL`, which pbt only
      accepts when it can't see a column-order mismatch; `unionByName` is the safe one.
- [x] **PySpark window functions:** `F.row_number()`, `F.last(…, ignorenulls=True)` / `F.first` (also `F.last_value` /
      `F.first_value(…, ignoreNulls=True)`) over `Window.orderBy(…)` / `.partitionBy(…)` / `.rowsBetween(…)`, inline or
      as a variable (`w = Window…`, also built up from another window). Each becomes the SQL window the SQL view uses,
      so it gets the same steps and checks. `.withColumn(rn, F.row_number().over(w)).where(F.col(rn) == 1).drop(rn)`
      (also `<= 1`, `1 == …` and `"rn = 1"`) is one *Removed Duplicates* step (`QUALIFY … = 1`). Hand-written steps get
      Desktop's names (*Added Index*, *Filled Down*, *Filled Up*, *Removed Duplicates*). The PySpark view now writes
      `# pbt:untyped-index <step>` as the SQL view does. For index columns (five start/increment/type shapes), fills
      (down + up, after an index, after a buffer) and remove duplicates (plain, buffered, after a fill),
      M → PySpark → M builds exactly what M → SQL → M builds, and the view is a fixpoint. Refused with a PySpark-worded
      fix: no `ignorenulls=True`, a fill window without `rowsBetween`, `row_number` over `partitionBy` outside the
      keep-row-1 pattern (including split over two variables), `F.rank()` and other window or aggregate functions
      over a window, a frame on `row_number`, and bounds other than `Window.*` or small whole numbers.
      *To decide (Lewis):* the keep-row-1 pattern is only recognised when the three calls are in one chain. Writing the
      numbering into a variable and filtering it on the next line is refused (the numbered step on its own has no Power
      Query equivalent). Accepting that would mean looking ahead across assignments; say if your notebooks do it.

## Fixed along the way

- [x] A query pbt can't translate at all (status "failed") now builds back
      unchanged. Before, `pbt build` stopped on `SELECT NULL AS pbt_untranslated`,
      and M that failed to parse came back wrapped in a broken `let`.

- [x] Partly converted queries could build M that referred to steps that no
      longer existed: a source step not named `dbo_X`, a table only the raw M
      reads, or a dropped `Table.Buffer`. `pbt import` now records those names in
      `-- pbt:step` lines. Queries imported before this fix need a re-import
      (`pbt import --force`) to pick them up.
- [x] Connections written over several lines, `{…}?[Data]?` navigation, and
      navigation by `Item` without a `Schema` now survive the round trip.

- [x] Hand-written SQL that built M which failed to refresh: `TRIM(Name) AS Name`
      added a second `Name`; `ORDER BY` used a column that had been renamed or not
      selected; a column selected twice; `SELECT o.*` returned joined columns that
      only `WHERE` needed. Two output columns with the same name are now refused.
- [x] `RIGHT`/`FULL JOIN … USING` silently lost the key of unmatched right-hand
      rows. Now refused, with the `COALESCE` form to write instead.
- [x] The lowest supported `sqlglot` is 26.33 (`>=25` was declared but never worked).
- *To decide (Lewis):* in `SELECT * EXCEPT (Amount), CAST(Amount AS BIGINT) AS Amount,
  Amount * 2 AS Doubled`, pbt converts `Amount` first, so `Doubled` uses the
  converted value; SQL uses the original. `test_select_star_except_and_casts`
  expects today's behaviour, so it was left alone and listed under Known
  differences. Matching SQL means changing that test.

- [x] More hand-written SQL that built M which failed to refresh: `HAVING` on a renamed
      key (`SELECT Region AS R … HAVING R = 'x'`); an alias in a different case or one
      that isn't in the query (`C.Tier`, `x.Tier`); `USING` on a key from an earlier join.
- [x] `WITH` inside a subquery was silently dropped. Now refused, with a hint to move it.

- [x] The PySpark view put brackets in the wrong place around methods: `-([Sales] + 1)` came out as
      `-F.col('Sales') + 1`, and a typed added column as `F.col('Sales') - F.col('Discount').cast('double')`
      (the cast applied to `Discount` only). Now `-(…)`, `(…).cast(…)`, `(…).isNull()` and so on.
- [x] The PySpark view wrote `spark.table('dbo.Order Lines')` and `spark.table('Sales Targets')`, which Spark
      can't read; names that aren't plain words now go in backticks.

- [x] Hand-written SQL `ORDER BY Amount DESC NULLS FIRST` (or `ASC NULLS LAST`) silently lost the `NULLS` part,
      so the M sorted the nulls to the other end. Now refused, as it already was inside `OVER (…)`.
- Found, not fixed: the PySpark view writes a Power Query *right anti* merge as `.join(…, 'right_anti')`, which
  Spark doesn't have (its anti join is left only). Rare in Desktop queries; one short fix when it matters.

## Desktop integration

- [x] **External Tools button** (`.pbitool.json`) that runs `pbt import` on the open model.
      `pbt desktop install` writes `pbt.pbitool.json` (runs `python -m pbt desktop run --server "%server%"
      --database "%database%"` with the Python pbt is installed in, plus an icon) into Desktop's External Tools
      folder; without admin rights it saves a copy and prints the `copy` command. `--lang pyspark`, `--name`,
      `--dir`, `--print`. Desktop only passes the port of its Analysis Services instance, so `pbt desktop run`
      finds the open file: the `PBIDesktop.exe` that started the `msmdsrv.exe` listening on that port (from
      `Get-NetTCPConnection`, or the workspace's `msmdsrv.port.txt`), then the **Desktop Bridge**
      (`application.state.get/v1` over the pipe `pbi-desktop-bridge-<pid>`: `currentFilePath`,
      `hasUnsavedChanges`), then that process's command line, then asks in the console (a numbered list when
      several windows are open). The `.pbip` leads to the model through the report's `definition.pbir`
      (`byPath`). Refused with what to do: `.pbix` / `.pbit`, a report connected to a published model,
      a model saved as `model.bim`. Unsaved changes: asks before importing the saved version. Queries go to
      `queries/` next to the `.pbip`, whatever folder Desktop starts the tool in.
      New **`pbt import --update`** (what the button uses), so pressing it again is safe: a file is replaced
      only when it is still as pbt last wrote it (hashes in `queries/.pbt-imported.json`), or it is what pbt
      last built and only the model's query changed since; files equal to the model are "unchanged"; every
      other file is left alone with the reason (unbuilt edits; both changed, and what `build` / `--force`
      would overwrite; built by an older pbt). Plain `pbt import` still never touches existing files.
      `--lang` other than `sql` / `pyspark` is now refused (it silently wrote PySpark before).
      *To check (Lewis):* none of the Windows side could be run here (no Windows, no Desktop). Tested with
      fakes: the bridge's framing (`Content-Length` header + JSON-RPC body, from Microsoft's Desktop Bridge
      page), the PowerShell output, process trees and pipe names. Worth one real press on a `.pbip`: if the
      console says "Desktop Bridge" it found the file the intended way; "Desktop's command line" or a prompt
      means the bridge part needs a look (the `·` lines say why).
      *To check (Lewis):* Microsoft's page says to put the file in `Program Files (x86)\Common Files\…` on 64-bit
      Windows; pbt uses `%CommonProgramFiles(x86)%`. If the button doesn't appear (Store version of Desktop?),
      try `--dir "%CommonProgramFiles%\Microsoft Shared\Power BI Desktop\External Tools"`.
      *To decide (Lewis):* `queries/.pbt-imported.json` is a new file next to the queries. It only holds a hash
      per file and is worth committing (so a teammate's button press knows the files too). Say if you'd rather
      it lived elsewhere or was gitignored.
- [x] **Build button:** a second External Tools entry that runs `pbt build` on the open project, then asks
      Desktop to reload it from disk (Desktop Bridge `file.reload/v1` with `reloadModelDefinition: true`).
      Done as **`pbt desktop build`**; `pbt desktop install` now writes both buttons (`pbt` and `pbt build`,
      in `pbt-build.pbitool.json`; `--button import|build` for one). It finds the open file as the import
      button does, then: refuses when Desktop has unsaved changes; shows what would change (a dry run of
      `pbt build`, which also catches first builds that `pbt check` doesn't list) and asks; builds the
      `queries` folder next to the `.pbip`, run from the project folder so the header says
      `queries/X.sql` wherever Desktop starts the tool; asks the bridge again (no reload if changes appeared
      meanwhile), checks `bridge.manifest` lists `file.reload/v1`, and reloads. Any failure says "the build is
      on disk: close Desktop without saving, then open X again". New in the dry run: a query whose M was
      changed in the model since pbt last built it (`m:` hash) or imported it (`.pbt-imported.json`) is
      `overwrites`; the button asks before replacing those, `--force` doesn't. Without a bridge it asks
      "is everything saved?", builds, and says to reopen (no console: refused; `--no-reload` builds anyway).
      Fixed on the way: picking one of several Desktop windows now takes that window's unsaved state, so the
      import button warns about it too.
      *To check (Lewis):* the whole reload is tested against a fake bridge only (method names and
      `reloadModelDefinition` from Microsoft's Desktop Bridge page). Worth one real press: does the reload
      show the new M in Power Query editor, does Desktop then think the file has unsaved changes, and does it
      want a data refresh? The reload can take a while on a big model; pbt waits up to 5 minutes.
      *To decide (Lewis):* a query changed in Desktop and also in its file is only caught when the folder's
      `.pbt-imported.json` or the build header knows the old M. pbt asks; it never merges. And a newer pbt
      converting the same M differently also looks like "changed since import" (an extra question, no loss).
- [x] **`pbt desktop run --lint` / `--lineage`:** the same button flow for `pbt lint` (folding report in the
      console) and `pbt lineage --json` written next to the `.pbip`. Small once the build button exists.
      Done as **`pbt desktop lint`** and **`pbt desktop lineage`** (separate commands, like `pbt desktop build`),
      with two more buttons, **pbt lint** (`pbt-lint.pbitool.json`) and **pbt lineage**
      (`pbt-lineage.pbitool.json`). Both find the open file as the other buttons do, warn about unsaved
      changes and ask before reading the saved version, and change nothing in the model. Lint prints the
      same report as `pbt lint` (exit 1 when a step stops folding, as `pbt lint`). Lineage prints the
      `pbt lineage` report and saves exactly what `pbt lineage --json` prints as `<Model>.lineage.json` next
      to the `.pbip` (replaced on each press; `--out` for elsewhere; `--queries` traces the query files
      instead of the model's M). `pbt desktop install` now writes all four buttons; `--button` takes one
      name, a comma list (`lint,lineage`), `both` (import and build, the old default) or `all`.
      *To decide (Lewis):* four buttons under External Tools may be more than you want on the ribbon;
      `pbt desktop install --button both` gives the old two. If you'd rather the default stayed at two, say so.
      *To decide (Lewis):* `Sample.lineage.json` lands next to the `.pbip`, so it shows up in git. Commit it
      (a lineage record that diffs with each change) or gitignore it; pbt doesn't choose.

## Proposed next (added by the nightly session on 2 Jan 2027: the roadmap is done)

Lewis: these are suggestions, not from your roadmap. Delete, reorder or add notes; the nightly session takes
the top unchecked item as before.

- [ ] **Bug: a Transform's declared type is dropped.** `Table.TransformColumns(t, {{"Amount", each _ * 1.2,
      type number}})` imports as `Amount * 1.2 AS Amount` with no CAST, and `pbt build` writes it back without
      `type number`, so the column turns untyped in the model. (`Text.Upper, type text` survives only because
      pbt adds `type text` back for text functions.) Keep the type on `ReplaceColumns` items: `CAST(… AS DOUBLE)`
      in SQL, `.cast('double')` in PySpark, and the type back in M. Found on 3 Jan; put first as it changes
      what a plain import-then-build writes.
- [x] **Parameters inside expressions.** `each [OrderDate] >= RangeStart and [OrderDate] < RangeEnd` (incremental
      refresh's filter, or any parameter in a filter, custom column or transform) becomes `:RangeStart` in SQL and
      `F.lit(params['RangeStart'])` in PySpark, and builds back to the same M. `pbt import` writes a
      `-- pbt:parameter :RangeStart TIMESTAMP = TIMESTAMP '2024-01-01 00:00:00'` line per parameter (type and value
      from `expressions.tmdl`); the PySpark view starts with a `params = {...}` dict at the model's values.
      `pbt build` refuses a `:name` the model has no parameter for. Without a model (`pbt convert` on a lone `.m`),
      any bare name that isn't a step is taken for a parameter; with one, only its parameters are.
      *Changed test:* `test_roundtrip.py::test_flags_explain_why` checked that `each [A] > Threshold` was flagged;
      that is now the feature, so the case reads `each [A] > Source` (a step, still flagged, "only parameters").
      *To check (Lewis):* names that aren't plain words are written `` :`Sales Region` ``. Databricks documents a
      parameter name as an unqualified identifier, which should allow backticks; worth one try in the SQL editor.
      *Not yet:* a parameter where pbt needs a written-out number (Keep top rows count, `Text.Start` length in the
      PySpark view) is still flagged.
- [ ] **Pivot** (`Table.Pivot`) ⇄ Spark `PIVOT (agg(Value) FOR Attribute IN (…))`, with the value list
      from the M step. Flagged today; common in finance models.
- [ ] **`pbt lint --queries`** (and on the lint button): lint the edited query files as `pbt build` would
      write them, so folding is checked before building.
- [ ] **Rank within a group:** `Table.Group(… "All Rows" …)` + `Table.AddIndexColumn` inside it + expand ⇄
      `ROW_NUMBER() OVER (PARTITION BY … ORDER BY …)`. Desktop's usual "rank per customer" recipe;
      `PARTITION BY` is refused today.
- [ ] **`pbt lineage --md`:** the lineage as a Markdown table per query, for handover documents.
