let
    Source = Fabric.Warehouse([]),
    #"Navigation 1" = Source{[workspaceId = WorkspaceId]}[Data],
    #"Navigation 2" = #"Navigation 1"{[warehouseId = WarehouseId]}[Data],
    #"Navigation 3" = #"Navigation 2"{[Item = "orders", Schema = "sales"]}[Data],
    #"Filtered rows" = Table.SelectRows(#"Navigation 3", each [order_year] = 2026)
in
    #"Filtered rows"
