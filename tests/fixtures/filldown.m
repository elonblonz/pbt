let
    Source = Excel.Workbook(File.Contents("C:\data\targets.xlsx"), null, true),
    Targets_Sheet = Source{[Item="Targets",Kind="Sheet"]}[Data],
    #"Promoted Headers" = Table.PromoteHeaders(Targets_Sheet, [PromoteAllScalars=true]),
    #"Changed Type" = Table.TransformColumnTypes(#"Promoted Headers",{{"Target", type number}, {"Region", type text}}),
    #"Filled Down" = Table.FillDown(#"Changed Type",{"Region"}),
    #"Removed Columns" = Table.RemoveColumns(#"Filled Down",{"Notes"})
in
    #"Removed Columns"
