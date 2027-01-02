let
    Source = Lakehouse.Contents([]),
    #"Navigation 1" = Source{[workspaceId = "00000000-0000-0000-0000-000000000001"]}[Data],
    #"Navigation 2" = #"Navigation 1"{[lakehouseId = "00000000-0000-0000-0000-000000000002"]}[Data],
    #"Navigation 3" = #"Navigation 2"{[Id = "orders", ItemKind = "Table"]}[Data],
    #"Navigation 4" = #"Navigation 2"{[Id = "customers", ItemKind = "Table"]}[Data],
    #"Filtered rows" = Table.SelectRows(#"Navigation 3", each [order_year] = 2026),
    #"Merged queries" = Table.NestedJoin(#"Filtered rows", {"customer_id"}, #"Navigation 4", {"customer_id"}, "customers", JoinKind.LeftOuter),
    #"Expanded customers" = Table.ExpandTableColumn(#"Merged queries", "customers", {"segment"}, {"segment"})
in
    #"Expanded customers"
