let
    Source = Lakehouse.Contents([HierarchicalNavigation = true]),
    Navigation = Source{[workspaceId = "."]}[Data],
    #"Navigation 1" = Navigation{[lakehouseName = "SalesLakehouse"]}[Data],
    #"Navigation 2" = #"Navigation 1"{[Id = "gold", ItemKind = "Schema"]}[Data],
    #"Navigation 3" = #"Navigation 2"{[Id = "orders", ItemKind = "Table"]}[Data],
    #"Filtered rows" = Table.SelectRows(#"Navigation 3", each [order_year] = 2026)
in
    #"Filtered rows"
