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
- [ ] **Expand `SELECT *` across joins** using the schema, so `l.*, r.*` and
      `SELECT *` joins compile to an expand of the right-hand columns.
- [ ] **`Table.ReorderColumns` ⇄ explicit column list** using the schema.
- [ ] **`Table.Unpivot` (explicit columns) ⇄ Spark `UNPIVOT`.**
- [ ] **`Table.UnpivotOtherColumns` ⇄ `UNPIVOT`** using the schema to work out
      the "other" columns.

## Window functions (given an ordering column)

- [ ] **Index column after a sort ⇄ `ROW_NUMBER() OVER (ORDER BY …)`**
      (`Table.AddIndexColumn` straight after `Table.Sort`).
- [ ] **Fill down ⇄ `LAST_VALUE(col, true) OVER (ORDER BY …)`** when the
      preceding step sorts by a column; fill up via `FIRST_VALUE … FOLLOWING`.
- [ ] **Remove duplicates on selected columns ⇄ `ROW_NUMBER() … QUALIFY = 1`**
      after an explicit sort.

## Quality and linting

- [ ] **Fold linter (`pbt lint`):** flag steps that typically break query
      folding (Table.Buffer, index columns, custom functions, steps after a
      native query) with the step name and a reason.
- [ ] **Column-level lineage (`pbt lineage`):** for each output column, the
      source table/column it comes from, as text or JSON.

## PySpark → M

- [ ] **Parse simple DataFrame chains:** `spark.table`, `filter/where`,
      `select`, `withColumn`, `withColumnRenamed`, `drop`.
- [ ] **PySpark `groupBy().agg()`, `join`, `orderBy`, `limit`, `distinct`.**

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

## Desktop integration

- [ ] **External Tools button** (`.pbitool.json`) that runs `pbt import` on the
      open model.
