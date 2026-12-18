let
    Source = Databricks.Catalogs("adb-1111111111111111.1.azuredatabricks.net", "/sql/1.0/warehouses/0000000000000000", [Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null]),
    main_Database = Source{[Name="main",Kind="Database"]}[Data],
    sales_Schema = main_Database{[Name="sales",Kind="Schema"]}[Data],
    orders_Table = sales_Schema{[Name="orders",Kind="Table"]}[Data],
    v_customers_View = sales_Schema{[Name="v_customers",Kind="View"]}[Data],
    #"Filtered Rows" = Table.SelectRows(orders_Table, each [order_year] = 2026),
    #"Merged Queries" = Table.NestedJoin(#"Filtered Rows", {"customer_id"}, v_customers_View, {"customer_id"}, "v_customers", JoinKind.LeftOuter),
    #"Expanded v_customers" = Table.ExpandTableColumn(#"Merged Queries", "v_customers", {"segment"}, {"segment"})
in
    #"Expanded v_customers"
