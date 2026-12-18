let
    Source = Sql.Database("srv", "db"),
    dbo_Sales = Source{[Schema="dbo",Item="Sales"]}[Data],
    #"Filtered Rows" = Table.SelectRows(dbo_Sales, each [Year] = 2026),
    #"Appended Query" = Table.Combine({#"Filtered Rows", #"Sales 2025", #"Sales Archive"}),
    #"Grouped Rows" = Table.Group(#"Appended Query", {"Region"}, {{"Sales", each List.Sum([Sales]), type nullable number}})
in
    #"Grouped Rows"
