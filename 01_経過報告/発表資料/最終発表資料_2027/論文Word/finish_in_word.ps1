# build_thesis_docx.py で作ったdocxを Word で仕上げる。
# 目次とページ番号を更新して保存する。PDFも書き出す。
# 使い方: pwsh -File finish_in_word.ps1 -Docx <docx> -Pdf <書き出すpdf>
param([Parameter(Mandatory)][string]$Docx, [string]$Pdf)
$w = New-Object -ComObject Word.Application
$w.Visible = $false
try {
    $doc = $w.Documents.Open((Resolve-Path $Docx).Path)
    # 表の列幅は build_thesis_docx.py が中身の長さで決めている（ここでは変えない）
    $doc.TablesOfContents(1).Update() | Out-Null
    $doc.Fields.Update() | Out-Null
    $doc.Repaginate()
    "pages: " + $doc.ComputeStatistics(2)
    $ps = $doc.Sections($doc.Sections.Count).PageSetup
    "chars/line=$($ps.CharsLine) lines/page=$($ps.LinesPage)  tables=$($doc.Tables.Count) figures=$($doc.InlineShapes.Count)"
    $doc.Save()
    if ($Pdf) { $doc.ExportAsFixedFormat($Pdf, 17) }
    $doc.Close()
} finally { $w.Quit() }
