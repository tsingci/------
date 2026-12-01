param([string]$OutDir = (Join-Path (Get-Location) 'test2'))
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$env:HTTP_PROXY = 'http://127.0.0.1:20808'
$env:HTTPS_PROXY = 'http://127.0.0.1:20808'
$ua = 'ChartAuditResearch/1.0 (educational chart-image feasibility sample)'
$cats = @(
    @{ Folder = '柱状图'; Slug = 'bar'; Terms = @('bar chart', 'bar graph', 'grouped bar chart', 'stacked bar chart') },
    @{ Folder = '折线图'; Slug = 'line'; Terms = @('line chart', 'line graph', 'multiple line chart', 'time series graph') },
    @{ Folder = '复合图_柱状图加折线图'; Slug = 'combo'; Terms = @('bar line chart', 'bar and line graph', 'combination chart', 'combo chart') },
    @{ Folder = '饼状图'; Slug = 'pie'; Terms = @('pie chart', 'pie graph', 'donut chart') }
)
$manifest = [System.Collections.Generic.List[object]]::new()
foreach ($cat in $cats) {
    $folder = Join-Path $OutDir $cat.Folder
    New-Item -ItemType Directory -Path $folder -Force | Out-Null
    $seen = @{}
    $count = 0
    foreach ($term in $cat.Terms) {
        if ($count -ge 15) { break }
        $q = [uri]::EscapeDataString($term)
        $api = "https://commons.wikimedia.org/w/api.php?action=query&generator=search&gsrsearch=$q&gsrnamespace=6&gsrlimit=50&prop=imageinfo&iiprop=url%7Cextmetadata%7Cmime&iiurlwidth=1600&format=json"
        try { $data = Invoke-RestMethod -Uri $api -Headers @{ 'User-Agent' = $ua } -TimeoutSec 40 }
        catch { Write-Warning "Search failed [$($cat.Folder)/$term]: $($_.Exception.Message)"; continue }
        if (-not $data.query.pages) { continue }
        foreach ($pageProp in $data.query.pages.PSObject.Properties) {
            if ($count -ge 15) { break }
            $page = $pageProp.Value
            $title = [string]$page.title
            if ($seen.ContainsKey($title)) { continue }
            $ii = @($page.imageinfo | Select-Object -First 1)[0]
            if (-not $ii -or -not $ii.thumburl) { continue }
            $license = [string]$ii.extmetadata.LicenseShortName.value
            $licenseUrl = [string]$ii.extmetadata.LicenseUrl.value
            $allowed = ($license -match '^CC BY([ -]|$)' -or $license -match '^CC0' -or $license -match 'Public domain')
            if (-not $allowed -or $ii.mime -notmatch '^image/') { continue }
            $thumb = ([string]$ii.thumburl) -replace '\?.*$', ''
            $ext = [IO.Path]::GetExtension(([uri]$thumb).AbsolutePath).ToLowerInvariant()
            if ($ext -notin @('.png', '.jpg', '.jpeg', '.webp', '.gif')) { continue }
            $filename = '{0}_{1:D2}{2}' -f $cat.Slug, ($count + 1), $ext
            $dest = Join-Path $folder $filename
            $downloaded = $false
            for ($attempt = 1; $attempt -le 3 -and -not $downloaded; $attempt++) {
                Start-Sleep -Milliseconds 1200
                try {
                    Invoke-WebRequest -Uri $thumb -OutFile $dest -Headers @{ 'User-Agent' = $ua } -TimeoutSec 50
                    $downloaded = (Test-Path -LiteralPath $dest) -and (Get-Item -LiteralPath $dest).Length -ge 1000
                } catch {
                    Remove-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue
                    if ($attempt -lt 3) { Start-Sleep -Seconds (5 * $attempt) }
                }
            }
            if (-not $downloaded) {
                Remove-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue
                Write-Warning "Download failed [$title] after retries."
                continue
            }
            $seen[$title] = $true
            $count++
            $artist = [string]$ii.extmetadata.Artist.value
            $artist = ($artist -replace '<[^>]+>', '' -replace '&nbsp;', ' ' -replace '&amp;', '&').Trim()
            $manifest.Add([pscustomobject]@{
                Category = $cat.Folder
                File = $filename
                WikimediaTitle = $title
                SourcePage = [string]$ii.descriptionurl
                License = $license
                LicenseUrl = $licenseUrl
                Author = $artist
                SearchKeyword = $term
            })
            Write-Host "[$($cat.Folder)] $count/15 $filename :: $title :: $license"
        }
    }
    Write-Host "CATEGORY_COUNT|$($cat.Folder)|$count"
}
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
$manifest | Export-Csv -LiteralPath (Join-Path $OutDir '来源与许可.csv') -NoTypeInformation -Encoding UTF8
$readmeLines = @(
    '# 图表候选图片',
    '',
    '每个类型文件夹最多 15 张图，供人工筛选。图片来自 Wikimedia Commons 搜索结果，下载时只保留有 CC BY、CC BY-SA、CC0 或 Public Domain 标记的图片；具体作者和许可请看 `来源与许可.csv`。',
    '',
    '- `柱状图`：搜索关键词 bar chart / bar graph / grouped bar chart / stacked bar chart',
    '- `折线图`：搜索关键词 line chart / line graph / multiple line chart / time series graph',
    '- `复合图_柱状图加折线图`：搜索关键词 bar line chart / combination chart 等；请人工确认是否确实在同一绘图区同时有柱和线',
    '- `饼状图`：搜索关键词 pie chart / pie graph / donut chart',
    '',
    '下载的是候选素材，不保证每一张都完全符合类别；请人工筛除误分类、文字过小或不适合读数的图。'
)
Set-Content -LiteralPath (Join-Path $OutDir 'README.md') -Value ($readmeLines -join [Environment]::NewLine) -Encoding UTF8
