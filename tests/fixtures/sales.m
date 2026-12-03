let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    #"Filtered Rows" = Table.SelectRows(dbo_Orders, each [Year] = 2026 and [Order Date] >= #date(2026,1,1) and [Region] <> null),
    #"Added Custom" = Table.AddColumn(#"Filtered Rows", "Net", each [Sales] - [Discount]),
    #"Uppercased" = Table.TransformColumns(#"Added Custom", {{"Region", Text.Upper, type text}}),
    #"Merged Queries" = Table.NestedJoin(#"Uppercased", {"CustomerID"}, Customers, {"CustomerID"}, "Customers", JoinKind.LeftOuter),
    #"Expanded Customers" = Table.ExpandTableColumn(#"Merged Queries", "Customers", {"Tier"}, {"Tier"}),
    #"Grouped Rows" = Table.Group(#"Expanded Customers", {"Region", "Tier"}, {{"Sales", each List.Sum([Net]), type nullable number}, {"Orders", each Table.RowCount(_), Int64.Type}}),
    #"Changed Type" = Table.TransformColumnTypes(#"Grouped Rows",{{"Sales", Currency.Type}}),
    #"Sorted Rows" = Table.Sort(#"Changed Type",{{"Sales", Order.Descending}})
in
    #"Sorted Rows"
